"""
tests/test_email_intake_workflow_contract.py

Contract and Node-runtime behavioural tests for n8n-workflows/email_intake.json.

Rules enforced:
- Standard library only: unittest, json, re, pathlib, shutil, subprocess, tempfile.
- Pure ASCII, UTF-8 without BOM, LF only.
"""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


_REPO = Path(__file__).resolve().parent.parent
_WF_PATH = _REPO / "n8n-workflows" / "email_intake.json"
_CADDYFILE_PATH = _REPO / "deploy" / "Caddyfile"

_RAW_WF_BYTES = _WF_PATH.read_bytes()
_RAW_WF = _RAW_WF_BYTES.decode("ascii")
_WF = json.loads(_RAW_WF)
_NODES: list[dict] = _WF["nodes"]
_CONNS: dict = _WF["connections"]
_BY_NAME: dict[str, dict] = {n["name"]: n for n in _NODES}

_HAS_NODE = shutil.which("node") is not None

_ALLOWED_ENV_NAMES = {
    "BACKEND_BASE_URL",
    "BACKEND_API_KEY",
    "INTERNAL_WEBHOOK_BASE_URL",
    "EMAIL_INTAKE_SECRET",
    "SLACK_ALERTS_WEBHOOK_URL",
    "N8N_EDITOR_BASE_URL",
}

_REQUIRED_SETTINGS = {
    "executionOrder": "v1",
    "executionTimeout": 300,
    "saveDataSuccessExecution": "none",
    "saveDataErrorExecution": "all",
    "saveManualExecutions": True,
    "timezone": "UTC",
}

_EXPECTED_NAMES = [
    "Gmail Trigger",
    "Shape Mail",
    "Evaluate Mail",
    "Classify Result",
    "Route Mail Decision",
    "Forward To Pipeline",
    "Classify Forward",
    "Route Forward Result",
    "No Action",
    "Build Mail Alert",
    "Slack: Error Alert",
    "Stop and Error",
]

_EXPECTED_TYPE_COUNTS = {
    "n8n-nodes-base.gmailTrigger": 1,
    "n8n-nodes-base.httpRequest": 3,
    "n8n-nodes-base.code": 4,
    "n8n-nodes-base.switch": 2,
    "n8n-nodes-base.noOp": 1,
    "n8n-nodes-base.stopAndError": 1,
}


def _run_node_js(script: str) -> str:
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".js", delete=False, encoding="utf-8"
    ) as f:
        f.write(script)
        tmp_path = f.name
    try:
        res = subprocess.run(
            ["node", tmp_path],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return res.stdout.strip()
    finally:
        Path(tmp_path).unlink(missing_ok=True)


def _eval_item_code(node_name: str, setup_js: str) -> dict:
    js_code = _BY_NAME[node_name]["parameters"]["jsCode"]
    script = (
        f"{setup_js}\n"
        f"const res = (function() {{\n{js_code}\n}})();\n"
        "console.log(JSON.stringify(res));\n"
    )
    return json.loads(_run_node_js(script))


def _walk_keys(obj: object):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, v
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_keys(item)


def _walk_strings(obj: object):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _walk_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_strings(item)


class TestGroup01Structure(unittest.TestCase):
    """Group 1: Top-level layout, node inventory, IDs, and settings."""

    def test_top_level_keys_and_name(self) -> None:
        self.assertEqual(
            set(_WF.keys()),
            {"name", "nodes", "connections", "settings", "active"},
        )
        self.assertEqual(_WF["name"], "Email Intake (Phase 15)")
        self.assertIs(_WF["active"], False)
        for banned in ("pinData", "staticData", "id", "versionId", "meta"):
            self.assertNotIn(banned, _WF)

    def test_exact_12_unique_nodes_and_ids(self) -> None:
        self.assertEqual(len(_NODES), 12)
        names = [n["name"] for n in _NODES]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), set(_EXPECTED_NAMES))

        ids = [n["id"] for n in _NODES]
        self.assertEqual(len(ids), len(set(ids)))
        for idx, node_id in enumerate(ids, start=1):
            self.assertEqual(node_id, f"a2000001-{idx:04d}-4001-8001-{idx:012d}")

    def test_exact_node_type_counts(self) -> None:
        counts = Counter(n["type"] for n in _NODES)
        self.assertEqual(dict(counts), _EXPECTED_TYPE_COUNTS)

    def test_no_credentials_or_webhook_id_anywhere(self) -> None:
        all_keys = {k for k, _ in _walk_keys(_WF)}
        self.assertNotIn("credentials", all_keys)
        self.assertNotIn("webhookId", all_keys)

    def test_settings_exact(self) -> None:
        self.assertEqual(_WF["settings"], _REQUIRED_SETTINGS)

    def test_node_shapes(self) -> None:
        for node in _NODES:
            with self.subTest(node=node["name"]):
                tv = node.get("typeVersion")
                self.assertIsInstance(tv, (int, float))
                self.assertNotIsInstance(tv, bool)
                pos = node.get("position")
                self.assertIsInstance(pos, list)
                self.assertEqual(len(pos), 2)
                for coord in pos:
                    self.assertIsInstance(coord, (int, float))
                    self.assertNotIsInstance(coord, bool)
                self.assertIsInstance(node.get("parameters"), dict)


class TestGroup02GmailTrigger(unittest.TestCase):
    """Group 2: Gmail Trigger exact parameters."""

    def test_gmail_trigger_parameters(self) -> None:
        node = _BY_NAME["Gmail Trigger"]
        self.assertEqual(node["typeVersion"], 1.4)
        self.assertEqual(
            node["parameters"],
            {
                "pollTimes": {"item": [{"mode": "everyMinute"}]},
                "simple": False,
                "filters": {"labelIds": ["INBOX"]},
                "options": {"downloadAttachments": False},
            },
        )


class TestGroup03GraphAndHttpContracts(unittest.TestCase):
    """Group 3: Directed edges, reachability, acyclicity, and HTTP/Switch configs."""

    def test_exact_edges(self) -> None:
        def targets(src: str, slot: int = 0) -> list[str]:
            return [e["node"] for e in _CONNS[src]["main"][slot]]

        self.assertEqual(targets("Gmail Trigger"), ["Shape Mail"])
        self.assertEqual(targets("Shape Mail"), ["Evaluate Mail"])
        self.assertEqual(targets("Evaluate Mail"), ["Classify Result"])
        self.assertEqual(targets("Classify Result"), ["Route Mail Decision"])

        self.assertEqual(len(_CONNS["Route Mail Decision"]["main"]), 3)
        self.assertEqual(targets("Route Mail Decision", 0), ["Forward To Pipeline"])
        self.assertEqual(targets("Route Mail Decision", 1), ["No Action"])
        self.assertEqual(targets("Route Mail Decision", 2), ["Build Mail Alert"])

        self.assertEqual(targets("Forward To Pipeline"), ["Classify Forward"])
        self.assertEqual(targets("Classify Forward"), ["Route Forward Result"])

        self.assertEqual(len(_CONNS["Route Forward Result"]["main"]), 2)
        self.assertEqual(targets("Route Forward Result", 0), [])
        self.assertEqual(targets("Route Forward Result", 1), ["Build Mail Alert"])

        self.assertEqual(targets("Build Mail Alert"), ["Slack: Error Alert"])
        self.assertEqual(targets("Slack: Error Alert"), ["Stop and Error"])

        self.assertNotIn("No Action", _CONNS)
        self.assertNotIn("Stop and Error", _CONNS)

    def test_all_12_nodes_reachable_and_zero_cycles(self) -> None:
        adj: dict[str, list[str]] = {n["name"]: [] for n in _NODES}
        for src, conn in _CONNS.items():
            for slot in conn.get("main", []):
                for edge in slot:
                    adj[src].append(edge["node"])

        seen = {"Gmail Trigger"}
        queue = ["Gmail Trigger"]
        while queue:
            cur = queue.pop(0)
            for nxt in adj[cur]:
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        self.assertEqual(seen, set(_EXPECTED_NAMES))

        WHITE, GRAY, BLACK = 0, 1, 2
        color = {name: WHITE for name in _EXPECTED_NAMES}
        cycles: list[tuple[str, str]] = []

        def dfs(u: str) -> None:
            color[u] = GRAY
            for v in adj[u]:
                if color[v] == GRAY:
                    cycles.append((u, v))
                elif color[v] == WHITE:
                    dfs(v)
            color[u] = BLACK

        for name in _EXPECTED_NAMES:
            if color[name] == WHITE:
                dfs(name)
        self.assertEqual(cycles, [])

    def test_http_node_options_and_headers(self) -> None:
        for name in ("Evaluate Mail", "Forward To Pipeline", "Slack: Error Alert"):
            with self.subTest(node=name):
                node = _BY_NAME[name]
                params = node["parameters"]
                self.assertEqual(node.get("onError"), "continueRegularOutput")
                self.assertNotIn("retryOnFail", node)
                self.assertNotIn("retryOnFail", params)
                resp = params.get("options", {}).get("response", {}).get("response", {})
                self.assertIs(resp.get("neverError"), True)

        for name in ("Evaluate Mail", "Forward To Pipeline"):
            resp = _BY_NAME[name]["parameters"]["options"]["response"]["response"]
            self.assertIs(resp.get("fullResponse"), True)

        eval_params = _BY_NAME["Evaluate Mail"]["parameters"]
        self.assertIs(eval_params.get("sendHeaders"), True)
        eval_headers = eval_params["headerParameters"]["parameters"]
        self.assertEqual([h["name"] for h in eval_headers], ["X-API-Key"])
        self.assertIn("BACKEND_API_KEY", eval_headers[0]["value"])

        fwd_params = _BY_NAME["Forward To Pipeline"]["parameters"]
        self.assertIs(fwd_params.get("sendHeaders"), True)
        fwd_headers = fwd_params["headerParameters"]["parameters"]
        self.assertEqual([h["name"] for h in fwd_headers], ["X-Internal-Secret"])
        self.assertIn("EMAIL_INTAKE_SECRET", fwd_headers[0]["value"])

        slack_params = _BY_NAME["Slack: Error Alert"]["parameters"]
        self.assertFalse(slack_params.get("sendHeaders", False))
        self.assertNotIn("headerParameters", slack_params)

    def test_switch_nodes_parameters(self) -> None:
        s1 = _BY_NAME["Route Mail Decision"]["parameters"]
        self.assertEqual(s1.get("mode"), "expression")
        self.assertEqual(s1.get("numberOutputs"), 3)

        s2 = _BY_NAME["Route Forward Result"]["parameters"]
        self.assertEqual(s2.get("mode"), "expression")
        self.assertEqual(s2.get("numberOutputs"), 2)


class TestGroup04EnvAndSecretHygiene(unittest.TestCase):
    """Group 4: $env whitelist, secret/PII sanitisation, and file bytes."""

    def test_env_names_whitelisted(self) -> None:
        found = set(re.findall(r"\$env\.([A-Z0-9_]+)", _RAW_WF))
        self.assertEqual(found - _ALLOWED_ENV_NAMES, set())
        self.assertTrue(_ALLOWED_ENV_NAMES.issubset(found))

    def test_sanitisation_patterns(self) -> None:
        patterns = [
            (r"hooks\.slack\.com", "Slack webhook URL"),
            (r"xox[abprs]-", "Slack token"),
            (r"Bearer ", "Bearer token"),
            (r"sk-or-", "OpenRouter key"),
            (r"hubapi", "HubSpot domain"),
            (r"\blocalhost\b", "localhost"),
            (r"\b127\.0\.0\.1\b", "127.0.0.1"),
            (r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "bare IPv4"),
            (r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "email address"),
            (r"\+\d{8,}", "phone literal"),
        ]
        for pat, desc in patterns:
            with self.subTest(pattern=desc):
                self.assertIsNone(re.search(pat, _RAW_WF))

    def test_byte_hygiene(self) -> None:
        self.assertFalse(_RAW_WF_BYTES.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r", _RAW_WF_BYTES)
        self.assertTrue(_RAW_WF_BYTES.endswith(b"\n"))
        self.assertFalse(_RAW_WF_BYTES.endswith(b"\n\n"))
        self.assertTrue(all(b < 128 for b in _RAW_WF_BYTES))


class TestGroup05Caddy(unittest.TestCase):
    """Group 5: Caddyfile must not expose email intake paths."""

    def test_caddyfile_excludes_email_intake_routes(self) -> None:
        caddy = _CADDYFILE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("email-intake", caddy)
        self.assertNotIn("intake/email", caddy)


@unittest.skipUnless(_HAS_NODE, "node CLI not found")
class TestGroup06ShapeMail(unittest.TestCase):
    """Group 6: Execute Shape Mail jsCode in Node."""

    def _run(self, item_json: object) -> dict:
        setup = f"const $input = {{ item: {{ json: {json.dumps(item_json)} }} }};"
        return _eval_item_code("Shape Mail", setup)["json"]["body"]

    def test_full_sample_whitelist_and_casing(self) -> None:
        sample = {
            "messageId": "<msg-123@mail.example>",
            "from": {
                "value": [{"address": "alice@example.org", "name": "Alice Buyer"}]
            },
            "subject": "Looking for a condo",
            "text": "Please contact me.",
            "headers": {
                "Authentication-Results": "mx.google.com; dmarc=pass",
                "Auto-Submitted": "no",
                "Precedence": "list",
                "List-Id": "<list.example>",
                "List-Unsubscribe": "<mailto:unsub@example>",
                "List-Post": "<mailto:post@example>",
                "Return-Path": "<alice@example.org>",
                "Content-Type": "text/plain; charset=utf-8",
                "In-Reply-To": "<prev@example>",
                "References": "<ref@example>",
                "X-Autoreply-Foo": "yes",
                "X-Autorespond-Bar": "1",
                "x-secret-thing": "should_drop",
                "Received": "from mx.example",
            },
        }
        body = self._run(sample)
        self.assertEqual(body["message_id"], "<msg-123@mail.example>")
        self.assertEqual(body["from_address"], "alice@example.org")
        self.assertEqual(body["from_name"], "Alice Buyer")
        self.assertEqual(body["subject"], "Looking for a condo")
        self.assertEqual(body["text"], "Please contact me.")

        headers = body["headers"]
        expected_keys = {
            "authentication-results",
            "auto-submitted",
            "precedence",
            "list-id",
            "list-unsubscribe",
            "list-post",
            "return-path",
            "content-type",
            "in-reply-to",
            "references",
            "x-autoreply-foo",
            "x-autorespond-bar",
        }
        self.assertEqual(set(headers.keys()), expected_keys)
        self.assertNotIn("x-secret-thing", headers)
        self.assertNotIn("received", headers)

    def test_text_capped_at_200000_and_fallbacks(self) -> None:
        sample = {
            "from": {"address": "fallback@example.org", "name": "Fallback Sender"},
            "subject": "s" * 2500,
            "text": "t" * 250000,
            "headers": {"Message-Id": "<hdr-mid@example>"},
        }
        body = self._run(sample)
        self.assertEqual(body["message_id"], "<hdr-mid@example>")
        self.assertEqual(body["from_address"], "fallback@example.org")
        self.assertEqual(body["from_name"], "Fallback Sender")
        self.assertEqual(len(body["subject"]), 2000)
        self.assertEqual(len(body["text"]), 200000)

    def test_missing_or_odd_inputs_never_throw(self) -> None:
        odd_cases = [
            {},
            {"from": 12345, "subject": 99, "text": None, "messageId": 42},
            {"from": {"value": []}, "headers": ["not", "an", "object"]},
        ]
        for idx, case in enumerate(odd_cases):
            with self.subTest(case=idx):
                body = self._run(case)
                self.assertEqual(body["message_id"], "")
                self.assertEqual(body["from_address"], "")
                self.assertEqual(body["from_name"], "")
                self.assertEqual(body["subject"], "")
                self.assertEqual(body["text"], "")
                self.assertEqual(body["headers"], {})

        # Undefined headers & throwing getter
        script_undef = _eval_item_code(
            "Shape Mail",
            "const $input = { item: { json: { headers: undefined } } };",
        )
        self.assertEqual(script_undef["json"]["body"]["headers"], {})

        script_throw = _eval_item_code(
            "Shape Mail",
            "const obj = {}; Object.defineProperty(obj, 'text', { get() { throw new Error('boom'); } }); "
            "const $input = { item: { json: obj } };",
        )
        self.assertEqual(
            script_throw["json"]["body"],
            {
                "message_id": "",
                "from_address": "",
                "from_name": "",
                "subject": "",
                "text": "",
                "headers": {},
            },
        )

    def test_header_array_filtering(self) -> None:
        sample = {
            "headers": {
                "Authentication-Results": ["mx.google.com; dmarc=pass", "extra"],
                "Auto-Submitted": ["no", 123],
                "Precedence": 99,
            }
        }
        headers = self._run(sample)["headers"]
        self.assertEqual(
            headers["authentication-results"],
            ["mx.google.com; dmarc=pass", "extra"],
        )
        self.assertNotIn("auto-submitted", headers)
        self.assertNotIn("precedence", headers)


@unittest.skipUnless(_HAS_NODE, "node CLI not found")
class TestGroup07ClassifyResult(unittest.TestCase):
    """Group 7: Execute Classify Result jsCode in Node."""

    def _run(self, response_obj: dict) -> dict:
        setup = f"const $input = {{ item: {{ json: {json.dumps(response_obj)} }} }};"
        return _eval_item_code("Classify Result", setup)["json"]

    def test_accept_and_string_body(self) -> None:
        lead = {"name": "Alice", "email": "alice@example.org", "message": "Hi"}
        lead_id = "11111111-2222-5333-8444-555555555555"
        payload = {"decision": "accept", "reason": "accepted", "lead_id": lead_id, "lead": lead}

        out_obj = self._run({"statusCode": 200, "body": payload})
        self.assertEqual(out_obj, {"decision": "accept", "id": lead_id, "lead": lead})

        out_str = self._run({"statusCode": 200, "body": json.dumps(payload)})
        self.assertEqual(out_str, {"decision": "accept", "id": lead_id, "lead": lead})

    def test_ignore(self) -> None:
        out = self._run(
            {
                "statusCode": 200,
                "body": {"decision": "ignore", "reason": "sender_cap", "lead_id": None, "lead": None},
            }
        )
        self.assertEqual(out, {"decision": "ignore", "reason": "sender_cap"})

    def test_invalid_accept_and_http_errors_and_canary_isolation(self) -> None:
        canary = "CANARY_SECRET_BODY_DATA_9876"
        cases = [
            (
                "missing_lead_id",
                {"statusCode": 200, "body": {"decision": "accept", "lead": {"name": canary}}},
                "backend_http_200",
            ),
            (
                "short_lead_id",
                {
                    "statusCode": 200,
                    "body": {"decision": "accept", "lead_id": "short", "lead": {"name": canary}},
                },
                "backend_http_200",
            ),
            (
                "http_502",
                {"statusCode": 502, "body": {"detail": canary}},
                "backend_http_502",
            ),
            (
                "http_401",
                {"statusCode": 401, "body": f"unauthorized {canary}"},
                "backend_http_401",
            ),
            (
                "no_status_code",
                {"error": {"message": canary}},
                "no_response",
            ),
            (
                "bad_json_string",
                {"statusCode": 200, "body": f"not-json {canary}"},
                "backend_http_200",
            ),
        ]
        for label, resp, expected_reason in cases:
            with self.subTest(case=label):
                out = self._run(resp)
                self.assertEqual(out["decision"], "error")
                self.assertEqual(out["reason"], expected_reason)
                self.assertEqual(out["stage"], "evaluate")
                self.assertNotIn(canary, json.dumps(out))


@unittest.skipUnless(_HAS_NODE, "node CLI not found")
class TestGroup08ClassifyForward(unittest.TestCase):
    """Group 8: Execute Classify Forward jsCode in Node."""

    def _run(self, response_obj: dict) -> dict:
        setup = f"const $input = {{ item: {{ json: {json.dumps(response_obj)} }} }};"
        return _eval_item_code("Classify Forward", setup)["json"]

    def test_202_done(self) -> None:
        self.assertEqual(self._run({"statusCode": 202, "body": {}}), {"decision": "done"})

    def test_error_codes_and_no_response(self) -> None:
        for status_code, expected_reason in (
            (200, "forward_http_200"),
            (401, "forward_http_401"),
            (404, "forward_http_404"),
            (500, "forward_http_500"),
            (None, "no_response"),
        ):
            with self.subTest(statusCode=status_code):
                inp = {} if status_code is None else {"statusCode": status_code}
                out = self._run(inp)
                self.assertEqual(
                    out,
                    {"decision": "error", "reason": expected_reason, "stage": "forward"},
                )


@unittest.skipUnless(_HAS_NODE, "node CLI not found")
class TestGroup09BuildMailAlert(unittest.TestCase):
    """Group 9: Execute Build Mail Alert jsCode in Node."""

    def _run(self, inp: dict, editor_base: str = "") -> dict:
        setup = (
            f"const $input = {{ item: {{ json: {json.dumps(inp)} }} }};\n"
            f"const $env = {{ N8N_EDITOR_BASE_URL: {json.dumps(editor_base)} }};\n"
            "const $workflow = { id: 'wf-123' };\n"
            "const $execution = { id: 'exec-456' };"
        )
        return _eval_item_code("Build Mail Alert", setup)["json"]

    def test_hint_table_and_required_warning(self) -> None:
        cases = [
            ("no_response", "backend or n8n unreachable"),
            ("backend_http_401", "check BACKEND_API_KEY equals API_SECRET_KEY"),
            (
                "forward_http_401",
                "check EMAIL_INTAKE_SECRET matches in n8n.env and the workflow env",
            ),
            ("forward_http_404", "workflow A is not published"),
            ("backend_http_502", "database unavailable"),
            ("backend_http_500", "check backend logs"),
        ]
        for reason, expected_hint in cases:
            with self.subTest(reason=reason):
                out = self._run({"stage": "evaluate", "reason": reason})
                self.assertEqual(out["reason"], reason)
                text = out["slackPayload"]["text"]
                self.assertIn("will not offer this message again", text)
                self.assertIn(f"Hint: {expected_hint}", text)

    def test_no_mail_pii_canary_and_html_escaping(self) -> None:
        canaries = [
            "CANARY_FROM_ADDRESS",
            "CANARY_FROM_NAME",
            "CANARY_SUBJECT_TEXT",
            "CANARY_BODY_TEXT",
            "CANARY_MSG_ID",
        ]
        out = self._run(
            {
                "stage": "a&b<c>d",
                "reason": "err&1<2>3",
                "from_address": canaries[0],
                "from_name": canaries[1],
                "subject": canaries[2],
                "text": canaries[3],
                "message_id": canaries[4],
                "from": canaries[0],
            },
            editor_base="https://n8n.example.test/?q=1&x=<y>/",
        )
        serialized = json.dumps(out)
        for canary in canaries:
            self.assertNotIn(canary, serialized)

        text = out["slackPayload"]["text"]
        self.assertIn("Stage: a&amp;b&lt;c&gt;d", text)
        self.assertIn("Reason: err&amp;1&lt;2&gt;3", text)
        self.assertIn("https://n8n.example.test/?q=1&amp;x=&lt;y&gt;/workflow/wf-123/executions/exec-456", text)

    def test_editor_url_unset_vs_set(self) -> None:
        for empty_url in ("", "   "):
            out = self._run({"stage": "forward", "reason": "no_response"}, editor_base=empty_url)
            self.assertNotIn("n8n execution", out["slackPayload"]["text"])

        out_set = self._run(
            {"stage": "forward", "reason": "no_response"},
            editor_base="https://n8n.example.test/",
        )
        self.assertIn(
            "n8n execution: https://n8n.example.test/workflow/wf-123/executions/exec-456",
            out_set["slackPayload"]["text"],
        )


class TestGroup10PrivacyIsolation(unittest.TestCase):
    """Group 10: Only Shape Mail reads mail content/sender properties."""

    def test_only_shape_mail_reads_text_subject_or_from(self) -> None:
        for node in _NODES:
            if node["name"] == "Shape Mail":
                continue
            for val in _walk_strings(node.get("parameters", {})):
                cleaned = val.replace("slackPayload: { text:", "slackPayload: { _msg:")
                with self.subTest(node=node["name"]):
                    self.assertIsNone(
                        re.search(r"\.(?:text|subject|from)\b", cleaned),
                        f"Node {node['name']!r} reads mail field in: {cleaned!r}",
                    )
                    self.assertNotIn("from_address", cleaned)
                    self.assertNotIn("from_name", cleaned)
                    self.assertNotIn("message_id", cleaned)


if __name__ == "__main__":
    unittest.main(verbosity=2)
