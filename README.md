# Real Estate Lead Intake and Response System

End-to-end lead intake, LLM qualification, idempotent Supabase storage, and automated follow-up orchestration across a public web form and an inbound Gmail mailbox.

- **Live demo form:** [https://sary-leads.duckdns.org/lead-form](https://sary-leads.duckdns.org/lead-form) -- **Use fake data: submissions are stored.** (Runs on one small server and may be taken offline.)
- **Showcase page:** [https://sary-leads.duckdns.org/](https://sary-leads.duckdns.org/) (overview of the system).
- **Demo video:** coming soon.
- **Status:** Live on an Azure `B2als_v2` (`x86_64`) VM (`GMAIL_DRY_RUN`, `TWILIO_DRY_RUN`, and `HUBSPOT_DRY_RUN` are `true`; 830 tests pass locally as of tag `phase-15-email-intake`).
- **Stack:** Python 3.12 (Docker image), FastAPI, Pydantic, n8n 2.47.7, Docker Compose, Caddy, Supabase (Postgres), Cloudflare Turnstile, OpenRouter (LLM), Gmail API, Twilio, HubSpot, Slack webhooks.

| Capability | Web form path | Inbound email path | Delivery state on VM |
| :--- | :--- | :--- | :--- |
| Intake and edge guard | Caddy + Turnstile CAPTCHA | Gmail OAuth poll + 11 pure rules + caps | Live |
| Qualification | OpenRouter LLM + rule fallback | Same backend pipeline (`message` text only) | Live |
| Storage | Supabase `public.leads` (first write wins) | Deterministic UUID5 from message ID | Live |
| Agent alert | Slack `#leads` and `#lead-alerts` (no PII) | Slack error alert (no mail data) | Live |
| Follow-up and CRM | Gmail, Twilio SMS, HubSpot upsert | Same pipeline (`no_phone` skips SMS) | Dry-run |

## What it does

1. Serves a static overview page (`GET /`) under a script-free CSP and a lead capture page (`GET /lead-form`) templated with `TURNSTILE_SITEKEY` (`Cache-Control: no-store`).
2. Accepts web submissions via Caddy (`POST /webhook/lead-intake`, `32KB` body cap, IP/hour/day rate limits), validates required fields in n8n Workflow A, verifies Turnstile through the backend, assigns an idempotency UUID, and returns HTTP `202` before processing starts.
3. Polls an `INBOX` every minute in n8n Workflow B (`Gmail Trigger`), drops non-whitelisted headers (`Shape Mail`), and sends the shaped payload to `POST /intake/email/evaluate` (`X-API-Key`).
4. Strips raw header-name prefixes, evaluates 11 ordered pure loop/auth rules, extracts an optional E.164 phone number from unquoted body text, enforces duplicate and 3-per-24h sender caps in Supabase, and forwards accepted leads over internal Docker DNS (`/webhook/email-intake` with `X-Internal-Secret`).
5. Scores leads with OpenRouter (`0` to `100`: `hot` 70-100, `warm` 40-69, `cold` 0-39) without sending email addresses or phone numbers in the scoring prompt.
6. Retries transient failures up to 3 attempts (`60 s` or `120 s` exponential backoff) and uses a deterministic rule-based fallback scorer on the final attempt for transient or model-output scoring errors.
7. Persists leads once in Supabase `public.leads` (row-level security enabled with no policies; `service_role` only; no delete grant) and skips outbound email, SMS, and CRM sync for `cold` leads.
8. Dispatches follow-up email (with RFC 3834 `Auto-Submitted` header), 160-character SMS (sanitised for GSM-7), and HubSpot batch upsert when live switches are disabled (`false`, `0`, `no`, or `off`), repairs failed Supabase flag writes via `PATCH` without re-sending, and posts PII-free Slack notifications.

## Architecture

Full diagram sources and captions live in [assets/architecture/diagrams.md](assets/architecture/diagrams.md).

Diagram 1 maps the internet-to-VM trust boundary: Caddy is the only container publishing ports (`80`, `443`, `443/udp`), n8n's editor is bound to `127.0.0.1:5678` for SSH tunnels, and FastAPI is reachable only over `lead_net`.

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

Diagram 2 traces the public web form flow: n8n returns HTTP `202` as soon as validation and Turnstile checks pass, then runs the six-step pipeline asynchronously.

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

Diagram 3 traces inbound email gating: Workflow B polls `INBOX`, FastAPI enforces 11 ordered pure rules plus Supabase duplicate and sender-cap checks, and accepted leads enter Workflow A over internal Docker DNS.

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

Diagram 4 details the retry, flag-repair, and fallback decision tree across `Evaluate Response`, `Route Decision`, `After Repair`, and Backend `run_pipeline`.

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

## Key engineering decisions

| Decision | Why | Where |
| :--- | :--- | :--- |
| Idempotent pipeline with first-write-wins storage and delivery flags | Retries after partial failures cannot overwrite an existing score or duplicate sent emails, SMS, or CRM upserts (`23505` conflict merges `true` flags only) | [services/pipeline_service.py](services/pipeline_service.py), [services/supabase_service.py](services/supabase_service.py) |
| Dry-run by default outbound switches | Missing, empty, or mistyped flags never send real messages; only `false`, `0`, `no`, or `off` disable dry-run | [services/gmail_service.py](services/gmail_service.py), [services/twilio_service.py](services/twilio_service.py), [services/hubspot_service.py](services/hubspot_service.py) |
| Code owns URLs, recipients, and SMS opt-out | The LLM emits a placeholder token or closing phrase; deterministic code builds Calendly UTM URLs, strips invented links, and enforces a 160-character SMS cap and sanitises typographic punctuation toward GSM-7 | [services/calendly_service.py](services/calendly_service.py), [services/llm_service.py](services/llm_service.py), [services/twilio_service.py](services/twilio_service.py) |
| Contact details excluded from scoring prompt | `score_lead` sends property, budget, timeline, name, and message to OpenRouter without email or phone | [services/llm_service.py](services/llm_service.py) |
| Classified error categories drive retry vs stop | `transient` and `model_output` failures recommend retry; `config`, `recipient`, `invalid`, and `conflict` stop immediately | [services/pipeline_service.py](services/pipeline_service.py), [n8n-workflows/lead_pipeline.json](n8n-workflows/lead_pipeline.json) |
| Deterministic fallback scorer | Outage recovery on the final retry attempt still stores valid leads when OpenRouter fails transiently or returns bad JSON (`config` errors never fall back) | [services/fallback_scoring.py](services/fallback_scoring.py), [services/pipeline_service.py](services/pipeline_service.py) |
| Fail-closed edge and internal security | Unconfigured `API_SECRET_KEY` returns `503`; blank `TURNSTILE_SECRET_KEY` returns `500` (`503 captcha_unavailable` in n8n); empty `EMAIL_INTAKE_SECRET` rejects all internal calls | [services/security.py](services/security.py), [services/captcha_service.py](services/captcha_service.py), [n8n-workflows/lead_pipeline.json](n8n-workflows/lead_pipeline.json) |
| n8n routes while FastAPI owns loop rules | Header normalisation and all 11 inbound email guards run in pure Python and are offline `unittest`-verified rather than buried in JS expressions | [services/email_intake_service.py](services/email_intake_service.py), [routers/intake.py](routers/intake.py), [tests/test_email_intake_service.py](tests/test_email_intake_service.py) |
| Separate email intake workflow | An expired Gmail OAuth credential or trigger failure stops only Workflow B and cannot disrupt the public web form in Workflow A | [n8n-workflows/email_intake.json](n8n-workflows/email_intake.json), [n8n-workflows/lead_pipeline.json](n8n-workflows/lead_pipeline.json) |
| Deterministic UUID5 lead ID for email | Re-delivering the same `Message-ID` resolves to the exact same UUID for pre-check dedup and Postgres primary-key idempotency | [services/email_intake_service.py](services/email_intake_service.py), [routers/intake.py](routers/intake.py) |
| PII-free logs, 422 errors, and Slack alerts | Custom `422` handler keeps only `loc`, `msg`, `type`; pipeline warnings log IDs and error class names only; Slack alerts exclude names, emails, phones, and message text | [main.py](main.py), [services/pipeline_service.py](services/pipeline_service.py), [n8n-workflows/lead_pipeline.json](n8n-workflows/lead_pipeline.json), [n8n-workflows/email_intake.json](n8n-workflows/email_intake.json) |

## Security model

| Boundary | Exposure | Enforced controls |
| :--- | :--- | :--- |
| Internet and Caddy | Ports `80`, `443`, `443/udp` only | TLS (`HSTS` 1 year), `nosniff`, `no-referrer`; script-free CSP on `/`; Turnstile CSP on `/lead-form` and the client script at /lead-form.js ([deploy/site/lead-form.js](deploy/site/lead-form.js)); `/lead-form` rendered via Caddy `templates` (`TURNSTILE_SITEKEY` injected) with `Cache-Control: no-store`; matched paths reject wrong HTTP methods with `405`, unrouted paths return `404`; `POST /webhook/lead-intake` enforces `32KB` body cap and IP (`5/min`) + global (`30/hr`, `200/24h`) rate limits |
| n8n (`2.47.7`) | Editor on `127.0.0.1:5678` (SSH tunnel only); receives `/webhook/lead-intake` from Caddy and `/webhook/email-intake` over `lead_net` | Fails closed on `EMAIL_INTAKE_SECRET` (empty secret rejects everything with `401`); calls Backend with `X-API-Key`; `Evaluate Captcha` maps `verified: false` to `403 captcha_failed` and Backend errors to `503 captcha_unavailable`; workflow JSON holds zero embedded credentials |
| Backend (FastAPI) | `expose 8000` on `lead_net` only (not published to host); `read-only` rootfs with `/tmp` tmpfs, all Linux caps dropped, `uid 10001` | Constant-time SHA-256 `X-API-Key` guard (`API_SECRET_KEY` >= 24 chars, returns `503` when unset, `401` on mismatch; only `/`, `/health`, and `/email/auth/callback` are public); HMAC-signed OAuth `state` (`10 min` TTL); `422` sanitizer keeps `loc`, `msg`, `type`; Turnstile verifies `TURNSTILE_EXPECTED_HOSTNAME` |
| Third parties | Outbound HTTPS only (`10 s` DB/provider timeouts, `60 s` LLM timeout) | Backend OAuth token uses `gmail.send` scope only; stock n8n Gmail OAuth credential requests broad mailbox scopes including send and delete (credentials are separate). Supabase enables RLS with no policies (`service_role` secret key only, no `DELETE` grant). Outbound channels default to dry-run |

**What this does not protect against:**
- A distributed caller can exceed per-IP rate limits, and a flood of invalid or valid requests up to `30/hr` or `200/24h` can exhaust the global rate limits.
- Without dry-run mode enabled, automated form or email submissions within the edge caps could still trigger outbound sends (which is why `GMAIL_DRY_RUN`, `TWILIO_DRY_RUN`, and `HUBSPOT_DRY_RUN` remain `true` on the live demo).
- Server-side secret compromise (`API_SECRET_KEY`, `SUPABASE_KEY`, `OPENROUTER_API_KEY`, or the encrypted n8n volume credentials) is outside the perimeter boundary.

## Reliability

- **Retry schedule (`n8n-workflows/lead_pipeline.json`):** `Init State` sets `attempt = 1` and `maxAttempts = 3` (`executionTimeout = 1800 s`). Backoff is `base * 2^(attempt - 1)` where `base` is `120 s` when `statusCode` is `null` (`networkError`, giving `120 s` then `240 s`) and `60 s` otherwise (`60 s` then `120 s`). Workflow B has `executionTimeout = 300 s`.
- **Evaluate Response precedence (`n8n-workflows/lead_pipeline.json`):** Checks `networkError` (`statusCode === null`) and report-less HTTP responses first: without a pipeline report, only `[429, 502, 504]` retry while `401`, `422`, `503`, and other statuses go straight to `terminal_failure`. When a pipeline report is present (`200`, `500`, or `502` from `/leads/process`), priority is: `repair` (`repair.length > 0`) -> `retry` (`retry.recommended && attempt < 3`) -> `notify_success` (`completed` + `hot`/`warm`) or `quiet_success` (`completed` + `cold`) -> `terminal_failure`.
- **Fallback scoring (`services/pipeline_service.py`, `services/fallback_scoring.py`):** `Call Pipeline` passes `allow_fallback_score = true` only when `attempt >= maxAttempts`. `run_pipeline` calls deterministic `fallback_score` only for `transient` (e.g., `APIConnectionError`, `APITimeoutError`, `RateLimitError`, `InternalServerError`) or `model_output` (`ValueError`, `JSONDecodeError`, `ValidationError`) failures -- never `config` (`RuntimeError`, `APIStatusError`) or `unexpected` errors. On duplicate `lead_id` (`created = False`), the existing database score wins and the step reason becomes `scored_fallback_unused`.
- **Flag repair (`services/pipeline_service.py`, `n8n-workflows/lead_pipeline.json`):** When a live provider call succeeds (`dry_run` is `false` and `external_id` is returned), `update_flags` attempts persistence `2` times (`retryable=False`). If both fail (`reason = flag_update_failed`), the pipeline emits a `PATCH /leads/{id}/flags` action; Workflow A executes `Build Repairs` -> `Apply Repair` -> `After Repair` (re-entering `Route Decision`) instead of re-running outbound steps. If repair `PATCH` fails, `repair_failed` sends a manual-patch Slack alert and instructs operators not to re-run the pipeline.
- **Configured timeouts:** Workflow A HTTP nodes: `Call Pipeline` `300 s`, `Apply Repair` `30 s`, `Verify Captcha` `15 s`, Slack nodes `15 s`. Workflow B HTTP nodes: `Evaluate Mail` `60 s`, `Forward To Pipeline` `30 s`, Slack alert `15 s`. Backend clients: OpenRouter `60 s` with `max_retries=0`, Supabase/Turnstile/Gmail/Twilio/HubSpot `10 s` each. Form JS abort timer: `20 s`.

## Email intake

Workflow B (`n8n-workflows/email_intake.json`) polls Gmail `INBOX` once per minute (`simple: false`, attachments disabled), extracts header fields in `Shape Mail` (keeping only 10 RFC headers plus `x-autoreply*` / `x-autorespond*`), and calls `POST /intake/email/evaluate`. Because n8n's unsimplified Gmail trigger emits full header lines (`Header-Name: value`), `services/email_intake_service.py` strips each header's own leading `Name:` prefix once in `_strip_header_name` before evaluating 11 ordered pure rules:

1. `mailbox_not_configured` -- `GMAIL_SENDER_EMAIL` unset or blank.
2. `invalid_sender` -- `from_address` fails `EmailStr` validation.
3. `self_sent` -- normalised sender equals `GMAIL_SENDER_EMAIL`.
4. `auto_submitted` -- `Auto-Submitted` present and not `no`, `Precedence` in `{bulk, list, junk, auto_reply}`, or any `x-autoreply*` / `x-autorespond*` header.
5. `bulk_or_list` -- presence of `list-id`, `list-unsubscribe`, or `list-post`.
6. `bounce` -- `Return-Path` equals `<>` or `Content-Type` contains `multipart/report` or `delivery-status`.
7. `no_reply_sender` -- local-part base (before `+`) matches `{noreply, no-reply, no_reply, donotreply, do-not-reply, mailer-daemon, postmaster}` or starts with `bounce`.
8. `reply_thread` -- non-empty `In-Reply-To` or `References`.
9. `auth_failed` -- requires a single `Authentication-Results` string starting with `mx.google.com;`, matching DMARC pass, and matching the `mx.google.com;` host token once.
10. `no_message_id` -- missing or empty `message_id` after stripping outer angle brackets.
11. `empty_body` -- blank text after removing lines starting with `>`.

Passing emails get a deterministic `uuid5` derived from normalised `message_id` (`urn:lead-response:email-intake`) and an optional E.164 phone match scanned from the first `20000` characters of unquoted text. `routers/intake.py` then rejects existing IDs (`duplicate`) and senders with `3` or more rows in `public.leads` during the past `24` hours (`sender_cap`), mapping transient Supabase failures to HTTP `502`. Accepted items cross internally to `POST http://n8n:5678/webhook/email-intake` (`X-Internal-Secret`), enter Workflow A with `captchaRequired = false`, and skip `sms` with reason `no_phone` when no phone was found (`public.leads.phone` became nullable in `db/migrations/002_leads_phone_optional.sql`). Ignored mails hit `No Action`; evaluate or forward failures trigger a PII-free `Build Mail Alert` to Slack and halt in `Stop and Error`.

**Setup caveats:**
- Use a dedicated Gmail inbox without publishing its address publicly.
- Set Google Cloud's OAuth consent screen publishing status to `In production`, otherwise refresh tokens expire after `7` days.
- Committed workflow JSON contains no credentials; attach the Gmail OAuth credential inside the n8n UI after importing.

## Verified status and honest limits

### Verified status ledger

**Verified on live deployment:**
- Deployed with Docker Compose on an Azure `B2als_v2` (`x86_64`) VM with custom Caddy (`caddy-ratelimit`), FastAPI backend, and n8n `2.47.7` (editor over SSH tunnel only).
- Default-deny `X-API-Key` auth and signed OAuth `state` for `/email/auth` -> `/email/auth/callback`.
- Fail-closed Cloudflare Turnstile verification with hostname guard; same-origin `/lead-form` under Turnstile CSP and `/` under script-free CSP.
- `422` validation responses sanitised to `loc`, `msg`, and `type`.
- Rule-based fallback scorer verified live, including simulated OpenRouter outage and recovery.
- Live Slack notifications verified for a hot lead (`#leads`) and a `422` failure (`#lead-alerts`), with no personal data in either channel.
- Inbound email workflow verified live: Gmail OAuth polling, plain lead accepted with `no_phone` SMS skip, lead with phone accepted, vacation auto-reply ignored, in-thread reply ignored, newsletter ignored, and fourth email within 24 hours ignored (`sender_cap`).
- Internal email webhook blocked at the public edge (`404` at Caddy) and rejected internally without secret (`401`).
- Live Gmail send verified once on the backend, then returned to `GMAIL_DRY_RUN=true`; `GMAIL_DRY_RUN`, `TWILIO_DRY_RUN`, and `HUBSPOT_DRY_RUN` are all `true` on the VM.
- Over 800 `unittest` cases (`830 tests as of tag phase-15-email-intake`), with 55 tests skipped in the Node-free container test image.

**Author-attested:**
- HubSpot batch upsert was exercised live only against a developer test account during local development.
- Twilio SMS was never dispatched live because 10DLC registration was not completed; both Twilio and HubSpot stay dry-run on the VM.

**Unit-tested only:**
- OpenRouter client `60 s` per-request timeout with `max_retries=0`.
- Existing-row fallback preservation returning reason `scored_fallback_unused`.
- Remaining inbound email loop-guard branches beyond live test mails (bounce headers, no-reply local parts, malformed DMARC variations, duplicate `uuid5` submission).

### Honest limits

- Inbound email polls `INBOX` roughly once per minute (`everyMinute`), and no latency or uptime figures are claimed.
- During an AI outage, rule fallback stores a lead around `3` minutes plus call time after submission (`60 s` + `120 s` backoffs), while hot or warm follow-up email and SMS copy still require the LLM and end in a Slack alert rather than template messages.
- DMARC gating requires an `mx.google.com` DMARC pass header and rejects other mailers.
- Failed n8n executions keep lead details, email text, and `captcha_token` for 7 days (`retention` via `EXECUTIONS_DATA_MAX_AGE=168`); successful executions are not saved (`saveDataSuccessExecution=none`).
- A phone number parsed from an email body may belong to a third party rather than the sender; SMS stays dry-run, and a source check is needed before live SMS.
- Email-intake leads set structured attributes (`property_type`, `preferred_location`, `budget`, `timeline`) to `None`, so scoring relies on message text only (`no_phone` skips SMS when absent).
- Gmail Trigger does not re-offer a message whose processing errored; recovery requires re-sending or manual reprocessing.
- Single Gmail OAuth credential must be re-authorised if revoked, and n8n's `n8n_data` volume stores its encryption key (back up that Docker volume).
- The 3-leads-per-24-hours cap is enforced only on inbound email submissions (counting all matching lowercase rows in `public.leads`), not on web-form submissions.
- Per-IP rate limit does not prevent distributed abuse, an attacker can exhaust global rate limits, and CAPTCHA outages return 503 to callers with no operator alerting (`/health` checks backend process liveness only); leaving outbound integrations in dry-run prevents form-as-mailer abuse.
- n8n runs as a single instance backed by SQLite, Slack error execution links resolve only over an SSH tunnel, the repo has no CI pipeline and no CORS middleware, and the OpenRouter `60 s` HTTP timeout applies per request rather than as a wall-clock workflow cap.

## API surface

Caddy additionally serves static `/` (`GET`/`HEAD`) and /lead-form.js ([deploy/site/lead-form.js](deploy/site/lead-form.js), `GET`/`HEAD`), templates `/lead-form` (`GET`/`HEAD`, `TURNSTILE_SITEKEY` injected, `Cache-Control: no-store`), proxies `POST /webhook/lead-intake` to n8n (`405` on wrong methods, `404` for unrouted paths), and never exposes backend `/` JSON.

| Method | Path | Auth | Purpose | Exposed by Caddy |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/health` | Public | Liveness JSON | Yes (`GET`, 30/min/IP) |
| `GET` | `/` | Public | API root JSON | No (static showcase served at `/`) |
| `GET` | `/email/auth` | `X-API-Key` | Start Gmail OAuth (`gmail.send` scope) | Yes (`GET`, 10/min/IP) |
| `GET` | `/email/auth/callback` | Signed OAuth `state` | Exchange auth code for `token.json` | Yes (`GET`, 10/min/IP shared with `/email/auth`) |
| `POST` | `/captcha/verify` | `X-API-Key` | Server-side Turnstile `siteverify` | No |
| `POST` | `/intake/email/evaluate` | `X-API-Key` | Run 11 guards + dedup/cap on mail | No |
| `GET` | `/leads/test` | `X-API-Key` | Leads router connectivity check | No |
| `POST` | `/leads/process` | `X-API-Key` | Orchestrate 6-step lead pipeline | No |
| `POST` | `/leads/store` | `X-API-Key` | Direct idempotent `LeadRecord` store | No |
| `GET` | `/leads/{lead_id}` | `X-API-Key` | Retrieve `LeadRecord` by UUID | No |
| `PATCH` | `/leads/{lead_id}/flags` | `X-API-Key` | Set delivery flags (`true` only) | No |
| `POST` | `/ai/score-lead` | `X-API-Key` | Direct OpenRouter `LeadScore` call | No |
| `POST` | `/ai/generate-email` | `X-API-Key` | Direct follow-up email copy call | No |
| `POST` | `/ai/generate-sms` | `X-API-Key` | Direct 160-char SMS copy call | No |
| `POST` | `/email/send` | `X-API-Key` | Dispatch `EmailPayload` (`GMAIL_DRY_RUN`) | No |
| `POST` | `/sms/send` | `X-API-Key` | Dispatch `SMSPayload` (`TWILIO_DRY_RUN`) | No |
| `POST` | `/crm/contact` | `X-API-Key` | HubSpot batch upsert (`HUBSPOT_DRY_RUN`) | No |

## Quickstart

### a) Local backend

Tested on Python `3.12` in Docker and `3.14` locally.

1. Create a virtual environment and install dependencies:
   ```powershell
   python -m venv venv
   .\venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. Copy [deploy/backend.env.example](deploy/backend.env.example) to `.env` in the repository root and update values that differ locally:
   - Set `API_SECRET_KEY` to a random string of at least `24` characters (for example via `openssl rand -hex 32`).
   - Keep `GMAIL_DRY_RUN=true`, `TWILIO_DRY_RUN=true`, and `HUBSPOT_DRY_RUN=true`.
   - Adjust `GMAIL_REDIRECT_URI` to your local callback URL if testing OAuth, and leave `TURNSTILE_EXPECTED_HOSTNAME` blank or matched to your local test host if testing CAPTCHA.
   - Populate `OPENROUTER_API_KEY`, `SUPABASE_URL`, and `SUPABASE_KEY` only when calling live LLM/storage routes.
3. Run offline tests and start FastAPI:
   ```powershell
   .\venv\Scripts\python.exe -m unittest discover -s tests -t .
   .\venv\Scripts\uvicorn.exe main:app --host 127.0.0.1 --port 8000
   ```
4. Verify open and authenticated routes:
   ```powershell
   curl.exe -s http://127.0.0.1:8000/health
   curl.exe -s -H "X-API-Key: <API_SECRET_KEY>" http://127.0.0.1:8000/leads/test
   ```

### b) Docker test target

Build and execute the container test stage (runs `unittest` as UID `10001` without network access; skips `55` Node-dependent tests):

```bash
docker build --target test -t lead-backend:test .
docker run --rm --network none lead-backend:test
```

### c) Local n8n with the mock backend

Use [n8n-workflows/docker-compose.yml](n8n-workflows/docker-compose.yml) and [tools/n8n_mock_server.py](tools/n8n_mock_server.py) to exercise Workflow A's retry, repair, and Slack alert branches offline:

- Start `python tools/n8n_mock_server.py` (listens on port `8001` with no authentication).
- Copy [n8n-workflows/.env.n8n.example](n8n-workflows/.env.n8n.example) to n8n-workflows/.env.n8n, set `BACKEND_BASE_URL=http://host.docker.internal:8001`, point `SLACK_LEADS_WEBHOOK_URL` and `SLACK_ALERTS_WEBHOOK_URL` to `http://host.docker.internal:8001/slack/leads` and `http://host.docker.internal:8001/slack/alerts`, and set a non-empty `WEBHOOK_SHARED_SECRET`.
- Start local n8n from the `n8n-workflows` directory with `--env-file .env.n8n` (because [n8n-workflows/docker-compose.yml](n8n-workflows/docker-compose.yml) defines no `env_file:` key):
  ```bash
  cd n8n-workflows
  docker compose --env-file .env.n8n up -d
  ```
- Open the n8n UI at `http://localhost:5678`, import and publish [n8n-workflows/lead_pipeline.json](n8n-workflows/lead_pipeline.json), then trigger it over `POST http://localhost:5678/webhook/lead-intake` with the `x-webhook-secret` header so `Validate Lead` sets `captchaRequired` to `false` (the mock server implements `/leads/process`, `/leads/{id}/flags`, `/slack/*`, `/health`, `/_log`, and `/_reset`, not `/captcha/verify` or `/intake/email/evaluate`, and still requires `phone` in `/leads/process`):
  ```bash
  curl -s -X POST http://localhost:5678/webhook/lead-intake \
    -H "Content-Type: application/json" \
    -H "x-webhook-secret: <WEBHOOK_SHARED_SECRET>" \
    -d '{"name":"Demo Lead","email":"<sender-address>","phone":"<phone-number>","message":"Viewing request"}'
  ```
- Caddy's lead form (`/lead-form`) and Workflow B (`n8n-workflows/email_intake.json`) are outside this local n8n quickstart.

Note: this local n8n and mock walkthrough has not been re-run end-to-end since the last edit.

### d) Production deployment pointer

Production assets live under `deploy`: [deploy/docker-compose.yml](deploy/docker-compose.yml), [deploy/Caddyfile](deploy/Caddyfile), [deploy/caddy/Dockerfile](deploy/caddy/Dockerfile), and the three templates [deploy/backend.env.example](deploy/backend.env.example), [deploy/caddy.env.example](deploy/caddy.env.example), and [deploy/n8n.env.example](deploy/n8n.env.example). Run [db/migrations/001_create_leads.sql](db/migrations/001_create_leads.sql) and [db/migrations/002_leads_phone_optional.sql](db/migrations/002_leads_phone_optional.sql) in Supabase first. When updating n8n workflows, unpublish any prior workflow sharing `/webhook/lead-intake` before importing [n8n-workflows/lead_pipeline.json](n8n-workflows/lead_pipeline.json), then import [n8n-workflows/email_intake.json](n8n-workflows/email_intake.json) last, attach the Gmail OAuth credential in the n8n UI, and publish it last.

## Tests

Run all `830 tests as of tag phase-15-email-intake` offline (`0` skipped when `node` is on `PATH`; `55` Node-dependent tests skip cleanly in `python:3.12-slim` where `node` is absent):

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -t . -v
```

| Test area (as of tag `phase-15-email-intake`) | Focus | Cases | Skipped without `node` |
| :--- | :--- | :--- | :--- |
| n8n workflow & webhook contracts | Graph invariants, hygiene, Node-executed JS nodes | 228 | 54 |
| Deploy, site, & DB schema contracts | Compose, Caddyfile, CSP, form JS syntax, SQL DDL | 110 | 1 |
| Pipeline, fallback, & mock server | Step orchestration, repair flags, deterministic rules | 140 | 0 |
| LLM & Calendly composition | Client config, privacy, prompts, booking URLs | 62 | 0 |
| Email intake & phone normalisation | Raw header lines, 11 guards, dedup/cap, E.164 | 48 | 0 |
| Persistence, adapters, CAPTCHA, routers | Supabase, Gmail, Twilio, HubSpot, FastAPI HTTP | 207 | 0 |
| Security, app handlers, & models | `X-API-Key`, OAuth state, `422` sanitizer, Pydantic | 35 | 0 |

<details>
<summary>Per-file test breakdown (`830 tests as of tag phase-15-email-intake`)</summary>

| Test file | Cases | Area |
| :--- | :--- | :--- |
| [tests/test_calendly_service.py](tests/test_calendly_service.py) | 28 | LLM & Calendly |
| [tests/test_captcha_router.py](tests/test_captcha_router.py) | 10 | Persistence & routers |
| [tests/test_captcha_service.py](tests/test_captcha_service.py) | 22 | Persistence & routers |
| [tests/test_crm_router.py](tests/test_crm_router.py) | 6 | Persistence & routers |
| [tests/test_deploy_contract.py](tests/test_deploy_contract.py) | 42 | Deploy, site & schema |
| [tests/test_email_intake_router.py](tests/test_email_intake_router.py) | 14 | Email intake & phone |
| [tests/test_email_intake_service.py](tests/test_email_intake_service.py) | 10 | Email intake & phone |
| [tests/test_email_intake_workflow_contract.py](tests/test_email_intake_workflow_contract.py) | 28 | Workflow contracts (`12` Node) |
| [tests/test_email_router.py](tests/test_email_router.py) | 11 | Persistence & routers |
| [tests/test_email_webhook_contract.py](tests/test_email_webhook_contract.py) | 12 | Workflow contracts (`8` Node) |
| [tests/test_fallback_scoring.py](tests/test_fallback_scoring.py) | 81 | Pipeline & fallback |
| [tests/test_gmail_service.py](tests/test_gmail_service.py) | 14 | Persistence & routers |
| [tests/test_hubspot_service.py](tests/test_hubspot_service.py) | 13 | Persistence & routers |
| [tests/test_lead_form_site.py](tests/test_lead_form_site.py) | 29 | Deploy, site & schema (`1` Node) |
| [tests/test_leads_process_router.py](tests/test_leads_process_router.py) | 16 | Persistence & routers |
| [tests/test_leads_router.py](tests/test_leads_router.py) | 15 | Persistence & routers |
| [tests/test_llm_client_config.py](tests/test_llm_client_config.py) | 3 | LLM & Calendly |
| [tests/test_llm_model_selection.py](tests/test_llm_model_selection.py) | 6 | LLM & Calendly |
| [tests/test_llm_output_shapes.py](tests/test_llm_output_shapes.py) | 5 | LLM & Calendly |
| [tests/test_llm_prompt_guardrails.py](tests/test_llm_prompt_guardrails.py) | 6 | LLM & Calendly |
| [tests/test_llm_scoring_privacy.py](tests/test_llm_scoring_privacy.py) | 5 | LLM & Calendly |
| [tests/test_llm_service_links.py](tests/test_llm_service_links.py) | 9 | LLM & Calendly |
| [tests/test_main_auth.py](tests/test_main_auth.py) | 7 | Security & models |
| [tests/test_main_validation.py](tests/test_main_validation.py) | 2 | Security & models |
| [tests/test_model_validators.py](tests/test_model_validators.py) | 3 | Security & models |
| [tests/test_n8n_mock_server.py](tests/test_n8n_mock_server.py) | 11 | Pipeline & fallback |
| [tests/test_n8n_workflow_contract.py](tests/test_n8n_workflow_contract.py) | 188 | Workflow contracts (`34` Node) |
| [tests/test_optional_phone.py](tests/test_optional_phone.py) | 9 | Email intake & phone |
| [tests/test_phone_service.py](tests/test_phone_service.py) | 15 | Email intake & phone |
| [tests/test_pipeline_fallback.py](tests/test_pipeline_fallback.py) | 15 | Pipeline & fallback |
| [tests/test_pipeline_service.py](tests/test_pipeline_service.py) | 33 | Pipeline & fallback |
| [tests/test_schema_002_contract.py](tests/test_schema_002_contract.py) | 7 | Deploy, site & schema |
| [tests/test_schema_contract.py](tests/test_schema_contract.py) | 4 | Deploy, site & schema |
| [tests/test_security.py](tests/test_security.py) | 23 | Security & models |
| [tests/test_showcase_site.py](tests/test_showcase_site.py) | 28 | Deploy, site & schema |
| [tests/test_sms_router.py](tests/test_sms_router.py) | 9 | Persistence & routers |
| [tests/test_supabase_lookups.py](tests/test_supabase_lookups.py) | 6 | Persistence & routers |
| [tests/test_supabase_service.py](tests/test_supabase_service.py) | 39 | Persistence & routers |
| [tests/test_twilio_service.py](tests/test_twilio_service.py) | 46 | Persistence & routers |

</details>

## Repository map

- **models**: Pydantic domain contracts (`LeadInput`, `LeadScore`, `LeadRecord`, `EmailPayload`, `SMSPayload`, `HubSpotContact`).
- **routers**: FastAPI HTTP endpoints (`leads`, `ai`, `email`, `sms`, `crm`, `captcha`, `intake`).
- **services**: Business logic, API adapters, fallback scorer, phone normaliser, security helpers, and email loop guards.
- **db**: Postgres SQL migrations for `public.leads` and optional `phone` support.
- **deploy**: Production Compose stack, custom Caddy build, `Caddyfile`, static showcase/form assets, and env templates.
- **n8n-workflows**: Local Compose definition, `.env.n8n` template, Workflow A ([n8n-workflows/lead_pipeline.json](n8n-workflows/lead_pipeline.json)), and Workflow B ([n8n-workflows/email_intake.json](n8n-workflows/email_intake.json)).
- **tools**: Dev-only utilities; [tools/n8n_mock_server.py](tools/n8n_mock_server.py) simulates backend and Slack endpoints with **no authentication**.
- **tests**: Offline `unittest` unit and contract suites (requires only stdlib + app packages, plus optional `node` CLI for JS node checks).
- **assets**: Source architecture documentation in [assets/architecture/diagrams.md](assets/architecture/diagrams.md).
- Root files: [main.py](main.py), [Dockerfile](Dockerfile), [requirements.txt](requirements.txt), and [LICENSE](LICENSE).

## Not built

- Continuous integration (CI) workflows.
- Template-based fallback follow-up email or SMS copy when the LLM is down.
- Automated Turnstile CAPTCHA-outage alerting.
- Cross-origin resource sharing (CORS) middleware.

## License and contact

Released under the MIT License ([LICENSE](LICENSE)).

GitHub: [https://github.com/saryeljaramany](https://github.com/saryeljaramany)
