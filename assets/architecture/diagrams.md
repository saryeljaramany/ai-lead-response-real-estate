# Architecture and Request Lifecycle Diagrams

## Diagram 1 - System topology and trust boundaries

```mermaid
flowchart LR
  subgraph Internet ["Internet"]
    Browser["Visitor Browser"]
    Turnstile["Cloudflare Turnstile (widget and siteverify)"]
    Sender["Mail Sender"]
    Gmail["Gmail API over OAuth2 (n8n Gmail Trigger polls, Backend send API)"]
  end

  subgraph AzureVM ["Azure VM (Docker network: lead_net)"]
    Caddy["Caddy (ports 80, 443, 443/udp, static ./site at /srv/site:ro)"]

    subgraph n8nNode ["n8n 2.47.7 (editor 127.0.0.1:5678, SSH tunnel only)"]
      WorkflowB["Workflow B: Email Intake (Phase 15)"]
      WorkflowA["Workflow A: Lead Pipeline (Phase 10)"]
    end

    Backend["Backend (FastAPI, expose 8000 only, read_only, /tmp tmpfs)"]
    TokenVol["Host volume ../data/backend (/data/token.json)"]
  end

  subgraph External ["External Services (Internet)"]
    OpenRouter["OpenRouter API"]
    Twilio["Twilio API"]
    Supabase["Supabase (public.leads via secret key)"]
    HubSpot["HubSpot CRM API"]
    Slack["Slack Webhooks (leads and alerts)"]
  end

  Browser -->|"GET or HEAD /, /lead-form, /lead-form.js and POST /webhook/lead-intake"| Caddy
  Browser -->|"Widget load and token"| Turnstile
  Browser -.->|"GET /health, /email/auth, /email/auth/callback (bad method 405, other paths 404)"| Caddy

  Caddy -->|"POST /webhook/lead-intake (32KB cap, rate limited)"| WorkflowA
  Caddy -->|"GET /health, GET /email/auth, GET /email/auth/callback"| Backend

  Sender -->|"Inbound email"| Gmail
  Gmail -->|"Poll INBOX everyMinute (simple=false)"| WorkflowB

  WorkflowB -->|"POST /intake/email/evaluate (X-API-Key)"| Backend
  WorkflowB -->|"POST http://n8n:5678/webhook/email-intake (X-Internal-Secret)"| WorkflowA
  WorkflowA -->|"POST /captcha/verify, POST /leads/process, PATCH /leads/{id}/flags (X-API-Key)"| Backend

  WorkflowA -->|"POST lead summary and error alerts"| Slack
  WorkflowB -->|"POST error alert (no mail data)"| Slack

  Backend <-->|"Read/write token.json"| TokenVol
  Backend -->|"POST siteverify (TURNSTILE_SECRET_KEY)"| Turnstile
  Backend -->|"POST scoring and email/sms generation"| OpenRouter
  Backend -->|"Send follow-up email (GMAIL_DRY_RUN)"| Gmail
  Backend -->|"Send follow-up SMS (TWILIO_DRY_RUN)"| Twilio
  Backend -->|"Insert, merge flags, dedup, sender cap"| Supabase
  Backend -->|"Upsert contact (HUBSPOT_DRY_RUN)"| HubSpot
```

Caption: Only Caddy publishes ports (`80`, `443`, `443/udp`) to the internet, while `/` and `/lead-form.js` are served as static `file_server` assets. `/lead-form` is rendered through Caddy `templates` (`TURNSTILE_SITEKEY` injected) with `Cache-Control: no-store`, and a disallowed method on a routed path returns `405` while unrouted paths return `404`. The n8n editor binds to `127.0.0.1:5678` for SSH-tunnel access only, Backend exposes port `8000` solely on `lead_net`, Workflow B hands off accepted email leads to Workflow A over internal Docker DNS (`/webhook/email-intake` with `X-Internal-Secret`), and Calendly booking URLs are built deterministically in `services/calendly_service.py` with zero network calls.

Source of truth: `deploy/Caddyfile`, `deploy/docker-compose.yml`, `main.py`, `routers/leads.py`, `routers/captcha.py`, `routers/email.py`, `routers/intake.py`, `routers/ai.py`, `routers/sms.py`, `routers/crm.py`, `services/security.py`, `services/captcha_service.py`, `services/calendly_service.py`, `services/gmail_service.py`, `services/twilio_service.py`, `services/hubspot_service.py`, `n8n-workflows/lead_pipeline.json`, `n8n-workflows/email_intake.json`.

## Diagram 2 - Web-form request lifecycle

```mermaid
sequenceDiagram
  participant Browser as Visitor Browser
  participant Turnstile as Cloudflare Turnstile
  participant Caddy as Caddy
  participant n8n as n8n (Workflow A)
  participant Backend as Backend
  participant OpenRouter as OpenRouter
  participant Supabase as Supabase
  participant Outbound as Gmail / Twilio / HubSpot
  participant Slack as Slack

  Browser->>Caddy: GET /lead-form and GET /lead-form.js
  Caddy-->>Browser: 200 HTML (sitekey via templates) + JS client
  Browser->>Turnstile: Load widget and obtain captcha_token
  Turnstile-->>Browser: captcha_token
  Browser->>Caddy: POST /webhook/lead-intake (lead JSON + captcha_token)
  Note over Caddy: Enforce POST (else 405), max 32KB (413), IP/hour/day rate limits (429)
  Caddy->>n8n: Proxy to Lead Webhook
  Note over n8n: Validate Lead checks required fields and optional WEBHOOK_SHARED_SECRET

  alt Invalid fields or bad WEBHOOK_SHARED_SECRET
    n8n-->>Caddy: 400 invalid_lead or 401 unauthorized
    Caddy-->>Browser: Error status
  else Valid payload (captchaRequired when WEBHOOK_SHARED_SECRET is unset)
    n8n->>Backend: POST /captcha/verify (X-API-Key, token, remote_ip)
    Backend->>Turnstile: POST siteverify (TURNSTILE_SECRET_KEY)
    Turnstile-->>Backend: verification JSON
    Backend-->>n8n: 200 {verified} or 500/502 CaptchaError
    alt Evaluate Captcha sees verified = false
      n8n-->>Caddy: 403 captcha_failed
      Caddy-->>Browser: 403 captcha_failed
    else Evaluate Captcha sees non-200 or invalid body
      n8n-->>Caddy: 503 captcha_unavailable
      Caddy-->>Browser: 503 captcha_unavailable
    else Evaluate Captcha passes (ok = true)
      Note over n8n: Init State generates UUID v4 and sets attempt = 1 of 3
      n8n-->>Caddy: Respond 202 {accepted: true, id} BEFORE pipeline work
      Caddy-->>Browser: 202 {accepted: true, id}
      n8n->>Backend: POST /leads/process (X-API-Key, id, lead, allow_fallback_score)
      Note over Backend: Step 1 intake: normalize_phone
      Backend->>OpenRouter: Step 2 score: score_lead (or fallback_score on final attempt)
      OpenRouter-->>Backend: LeadScore (hot / warm / cold)
      Backend->>Supabase: Step 3 store: insert public.leads (first-write-wins by id)
      Supabase-->>Backend: stored LeadRecord + created
      alt category is hot or warm
        Backend->>OpenRouter: Generate email and SMS copy (with local Calendly URL)
        OpenRouter-->>Backend: EmailPayload and SMSPayload
        Backend->>Outbound: Step 4 email (GMAIL_DRY_RUN), Step 5 sms (TWILIO_DRY_RUN), Step 6 crm (HUBSPOT_DRY_RUN)
        Outbound-->>Backend: dry_run or external_id
        Backend->>Supabase: update_flags (false to true after live send)
      else category is cold
        Note over Backend: Stored in Supabase (skips email, sms, and crm with reason cold_lead)
      end
      Backend-->>n8n: PipelineResult report (6 steps, retry, repair)
      alt completed and hot or warm
        n8n->>Slack: Build Slack Success then Slack: Lead Summary
      else completed and cold
        Note over n8n: quiet_success (Cold Lead: No Alert)
      else terminal_failure after repair/retries
        n8n->>Slack: Build Slack Alert then Slack: Error Alert
        Note over n8n: Fail Execution (Stop and Error, data kept 7 days / 168h)
      end
    end
  end
```

Caption: Caddy validates the HTTP method, `32KB` body cap, and rate limits before proxying `POST /webhook/lead-intake` to Workflow A. After `Validate Lead` and Cloudflare Turnstile verification via Backend, the n8n node `Evaluate Captcha` (not Backend) produces `403 captcha_failed` (when `verified` is `false`) or `503 captcha_unavailable` (on a non-200 or malformed `/captcha/verify` reply). `Init State` then assigns an idempotency UUID (`attempt = 1`, `maxAttempts = 3`) and `Respond 202` replies to the browser immediately before calling `/leads/process`, where cold leads are persisted but skip `email`, `sms`, and `crm`.

Source of truth: `deploy/Caddyfile`, `deploy/site/lead-form.html`, `deploy/site/lead-form.js`, `n8n-workflows/lead_pipeline.json`, `routers/captcha.py`, `services/captcha_service.py`, `routers/leads.py`, `services/pipeline_service.py`, `services/llm_service.py`, `services/supabase_service.py`, `services/calendly_service.py`, `db/migrations/001_create_leads.sql`.

## Diagram 3 - Inbound email lifecycle

```mermaid
sequenceDiagram
  participant Sender as Mail Sender
  participant Gmail as Gmail
  participant WfB as n8n (Workflow B)
  participant Backend as Backend
  participant Supabase as Supabase
  participant WfA as n8n (Workflow A)
  participant Slack as Slack

  Sender->>Gmail: Send email to GMAIL_SENDER_EMAIL inbox
  Gmail->>WfB: Gmail Trigger polls INBOX everyMinute (simple=false, no attachments)
  Note over WfB: Shape Mail extracts from, subject, text, message_id and header whitelist (incl. x-autoreply/x-autorespond)
  WfB->>Backend: POST /intake/email/evaluate (X-API-Key)
  Note over Backend: 1 mailbox_not_configured, 2 invalid_sender, 3 self_sent
  Note over Backend: 4 auto_submitted, 5 bulk_or_list, 6 bounce, 7 no_reply_sender
  Note over Backend: 8 reply_thread, 9 auth_failed, 10 no_message_id, 11 empty_body

  alt Pure rule rejects email
    Backend-->>WfB: 200 {decision: ignore, reason}
  else All 11 pure rules pass
    Note over Backend: Build deterministic uuid5(message_id) and extract optional E.164 phone from unquoted body
    Backend->>Supabase: lead_exists(lead_id)
    Backend->>Supabase: count_recent_leads_by_email(sender, 24h, cap=3)
    alt Duplicate lead_id or sender count at least 3 in 24h
      Backend-->>WfB: 200 {decision: ignore, reason: duplicate or sender_cap}
    else Supabase error
      Backend-->>WfB: 502 (transient) or 500 (config)
    else Accepted
      Backend-->>WfB: 200 {decision: accept, lead_id, lead}
    end
  end

  Note over WfB: Classify Result + Route Mail Decision
  alt decision = ignore
    Note over WfB: No Action (noOp) - nothing stored or forwarded
  else decision = accept
    WfB->>WfA: POST http://n8n:5678/webhook/email-intake (X-Internal-Secret, id, lead)
    Note over WfA: Validate Email Lead: non-empty EMAIL_INTAKE_SECRET must match, valid UUID id, name/email/message (phone optional)
    alt Bad secret or invalid payload
      WfA-->>WfB: 401 unauthorized or 400 invalid_lead
      WfB->>Slack: Build Mail Alert (stage + reason only) then Slack: Error Alert
      Note over WfB: Stop and Error
    else Accepted by Workflow A
      WfA-->>WfB: 202 {accepted: true, id} (Classify Forward = done)
      Note over WfA,Supabase: Init State keeps uuid5 id and runs Diagram 2 spine (when phone is absent, sms skips with reason no_phone)
    end
  else decision = error (non-200, network error, or malformed accept)
    WfB->>Slack: Build Mail Alert (no mail sender, subject, or body) then Slack: Error Alert
    Note over WfB: Stop and Error
  end
```

Caption: Workflow B polls `INBOX` every minute, strips non-whitelisted headers in `Shape Mail`, and delegates gating to `POST /intake/email/evaluate`, which normalises raw header prefixes and enforces 11 ordered pure rules before checking Supabase for duplicate `uuid5(message_id)` rows and the 3-leads-per-24h sender cap. Accepted emails cross internally over `lead_net` to `/webhook/email-intake` (`X-Internal-Secret`, empty secret rejects everything) and share Workflow A's retry/storage/outbound spine where `phone` is optional (nullable in `public.leads`) and missing phone numbers skip `sms` with reason `no_phone`; ignored emails take `No Action`, and failures send a PII-free Slack alert before `Stop and Error`.

Source of truth: `n8n-workflows/email_intake.json`, `n8n-workflows/lead_pipeline.json`, `routers/intake.py`, `services/email_intake_service.py`, `services/supabase_service.py`, `services/pipeline_service.py`, `db/migrations/002_leads_phone_optional.sql`.

## Diagram 4 - Retry, repair and fallback

```mermaid
flowchart TD
  Init["Init State and Respond 202"]
  Prep["Prepare Attempt (attempt = 1..3, maxAttempts = 3)"]
  Call["Call Pipeline: POST /leads/process (allow_fallback_score = attempt at maxAttempts)"]

  subgraph BackendPipe ["Inside Backend POST /leads/process"]
    ScoreAI["score: score_lead via OpenRouter"]
    Fallback["fallback_score (rule-based)"]
    Store["store: Supabase insert public.leads (first-write-wins on 23505)"]
    KeepStored["Keep stored score (reason: scored_fallback_unused)"]
    Outbound["email, sms, crm (skip cold/already_done/dry_run/no_phone, live send runs update_flags 2 tries)"]
    FlagFail["Mark failed (retryable=false, flag_update_failed) + emit repair PATCH /leads/{id}/flags"]
    Report["Return report (200 completed/partial, 502 retryable fail, 500 non-retryable fail)"]
  end

  Eval["n8n Evaluate Response"]
  Route["n8n Route Decision"]
  BuildRepair["Build Repairs + Apply Repair (PATCH /leads/{id}/flags)"]
  AfterRepair["n8n After Repair"]
  Backoff["Compute Backoff: 60s * 2^(attempt-1) (120s base if no HTTP response)"]
  Wait["Wait Before Retry (attempt = attempt + 1)"]
  SlackOk["Build Slack Success then Slack: Lead Summary"]
  ColdQuiet["Cold Lead: No Alert"]
  TermAlert["Build Slack Alert then Slack: Error Alert then Fail Execution (Stop and Error, error data kept 7 days / 168h)"]

  Init -->|"attempt 1 of 3"| Prep
  Prep --> Call
  Call --> ScoreAI
  ScoreAI -->|"scored"| Store
  ScoreAI -->|"transient or model_output AND attempt at maxAttempts"| Fallback
  ScoreAI -->|"config/unexpected error or attempt under maxAttempts"| Report
  Fallback --> Store
  Store -->|"created = false AND scored_fallback"| KeepStored
  Store -->|"created = true or AI score"| Outbound
  KeepStored --> Outbound
  Store -->|"store error"| Report
  Outbound -->|"both update_flags tries fail"| FlagFail
  Outbound -->|"all steps resolved"| Report
  FlagFail --> Report

  Report --> Eval
  Call -->|"networkError (statusCode null) or HTTP without report"| Eval

  Eval -->|"networkError AND attempt under 3 maps to retry"| Route
  Eval -->|"No report AND HTTP 429, 502, 504 AND attempt under 3 maps to retry"| Route
  Eval -->|"No report AND HTTP 401, 422, 503 or retries exhausted maps to terminal_failure"| Route
  Eval -->|"Has report: 1 repair, 2 retry (attempt under 3), 3 notify_success, 4 quiet_success, 5 terminal_failure"| Route

  Route -->|"0: repair"| BuildRepair
  BuildRepair --> AfterRepair
  AfterRepair -->|"Re-evaluates decision: notify_success, quiet_success, retry, or terminal_failure (repair_failed never re-runs pipeline)"| Route

  Route -->|"1: retry"| Backoff
  Backoff --> Wait
  Wait --> Prep

  Route -->|"2: notify_success (hot or warm)"| SlackOk
  Route -->|"3: quiet_success (cold)"| ColdQuiet
  Route -->|"4: terminal_failure"| TermAlert
```

Caption: Workflow A allows up to 3 attempts (`attempt = 1..3`) with exponential backoff (`60s * 2^(attempt-1)`, or `120s` base when there was no HTTP response). Without a pipeline report, only HTTP `429`/`502`/`504` (plus network errors) retry while `401`/`422`/`503` fail terminally at once; with a pipeline report, `Evaluate Response` checks `repair` first, then `retry`, then `notify_success`/`quiet_success`, else `terminal_failure`, sends `allow_fallback_score = true` only on attempt 3 for `transient`/`model_output` scoring failures (never `config`), preserves existing stored scores via first-write-wins (`scored_fallback_unused`), repairs failed flag writes with `PATCH /leads/{id}/flags` without re-running outbound steps, and retains error execution data for 7 days (`EXECUTIONS_DATA_MAX_AGE=168`).

Source of truth: `n8n-workflows/lead_pipeline.json`, `routers/leads.py`, `services/pipeline_service.py`, `services/fallback_scoring.py`, `services/supabase_service.py`, `services/security.py`, `deploy/docker-compose.yml`.
