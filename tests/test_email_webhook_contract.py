"""
tests/test_email_webhook_contract.py

Contract and Node-runtime behavioural tests for the internal Email Webhook
entry point in n8n-workflows/lead_pipeline.json.

Rules enforced:
- Standard library only: unittest, json, re, pathlib, shutil, subprocess, tempfile.
- Pure ASCII, UTF-8 without BOM, LF only.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


_REPO = Path(__file__).resolve().parent.parent
_WORKFLOW_PATH = _REPO / "n8n-workflows" / "lead_pipeline.json"
_CADDYFILE_PATH = _REPO / "deploy" / "Caddyfile"
_DEPLOY_ENV_PATH = _REPO / "deploy" / "n8n.env.example"
_LOCAL_ENV_PATH = _REPO / "n8n-workflows" / ".env.n8n.example"
_LOCAL_COMPOSE_PATH = _REPO / "n8n-workflows" / "docker-compose.yml"
_DEPLOY_COMPOSE_PATH = _REPO / "deploy" / "docker-compose.yml"

_WF = json.loads(_WORKFLOW_PATH.read_text(encoding="utf-8"))
_NODES = _WF["nodes"]
_CONNECTIONS = _WF["connections"]
_HAS_NODE = shutil.which("node") is not None


def _nodes_by_name(name: str) -> list[dict]:
    return [n for n in _NODES if n.get("name") == name]


def _run_node_code(script: str) -> str:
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
        )
        return res.stdout.strip()
    finally:
        Path(tmp_path).unlink(missing_ok=True)


def _detect_back_edges() -> list[tuple[str, str]]:
    names = {n["name"] for n in _NODES}
    adj: dict[str, list[str]] = {n: [] for n in names}
    for src, conn in _CONNECTIONS.items():
        for slot in conn.get("main", []):
            for edge in slot:
                adj[src].append(edge["node"])
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n: WHITE for n in names}
    cycles: list[tuple[str, str]] = []

    def dfs(u: str) -> None:
        color[u] = GRAY
        for v in adj[u]:
            if color[v] == GRAY:
                cycles.append((u, v))
            elif color[v] == WHITE:
                dfs(v)
        color[u] = BLACK

    for n in names:
        if color[n] == WHITE:
            dfs(n)
    return cycles


class TestEmailWebhookStructure(unittest.TestCase):
    """Group 1: Node properties, edge wiring, and graph invariants."""

    def test_nodes_present_once_with_expected_settings(self) -> None:
        email_hooks = _nodes_by_name("Email Webhook")
        validators = _nodes_by_name("Validate Email Lead")
        self.assertEqual(len(email_hooks), 1)
        self.assertEqual(len(validators), 1)

        wh = email_hooks[0]
        params = wh["parameters"]
        self.assertEqual(params.get("path"), "email-intake")
        self.assertEqual(params.get("httpMethod"), "POST")
        self.assertEqual(params.get("responseMode"), "responseNode")
        self.assertNotIn("webhookId", wh)

    def test_exact_edges_and_cycles(self) -> None:
        email_targets = [c["node"] for c in _CONNECTIONS["Email Webhook"]["main"][0]]
        val_targets = [c["node"] for c in _CONNECTIONS["Validate Email Lead"]["main"][0]]
        self.assertEqual(email_targets, ["Validate Email Lead"])
        self.assertEqual(val_targets, ["Route: Valid?"])

        respond_invalid_in = []
        for src, conn in _CONNECTIONS.items():
            for slot_idx, slot in enumerate(conn.get("main", [])):
                for edge in slot:
                    if edge.get("node") == "Respond Invalid":
                        respond_invalid_in.append((src, slot_idx))
        self.assertEqual(
            sorted(respond_invalid_in),
            sorted([("Route: Valid?", 1), ("Route: Captcha OK?", 1)]),
        )
        self.assertEqual(len(_detect_back_edges()), 2)


class TestEmailWebhookCaddyAndEnv(unittest.TestCase):
    """Groups 2 & 3: Edge isolation and EMAIL_INTAKE_SECRET hygiene."""

    def test_caddyfile_never_exposes_email_intake(self) -> None:
        caddy = _CADDYFILE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("email-intake", caddy)
        self.assertNotIn("/webhook/email", caddy)

    def test_env_examples_and_compose_hygiene(self) -> None:
        for label, path in (
            ("deploy/n8n.env.example", _DEPLOY_ENV_PATH),
            ("n8n-workflows/.env.n8n.example", _LOCAL_ENV_PATH),
        ):
            with self.subTest(env_file=label):
                text = path.read_text(encoding="utf-8")
                lines = [
                    line.strip()
                    for line in text.splitlines()
                    if line.strip().startswith("EMAIL_INTAKE_SECRET=")
                ]
                self.assertEqual(lines, ["EMAIL_INTAKE_SECRET="])

        local_compose = _LOCAL_COMPOSE_PATH.read_text(encoding="utf-8")
        self.assertIn("EMAIL_INTAKE_SECRET=${EMAIL_INTAKE_SECRET:-}", local_compose)

        deploy_compose = _DEPLOY_COMPOSE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("EMAIL_INTAKE_SECRET", deploy_compose)


@unittest.skipUnless(_HAS_NODE, "node CLI not found")
class TestValidateEmailLeadBehaviour(unittest.TestCase):
    """Group 4: Execute Validate Email Lead jsCode in Node."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.js_code = _nodes_by_name("Validate Email Lead")[0]["parameters"]["jsCode"]

    def _eval(self, req_obj: dict, secret: str = "internal_secret_123") -> dict:
        script = (
            f"const $input = {{ first: () => ({{ json: {json.dumps(req_obj)} }}) }};\n"
            f"const $env = {{ EMAIL_INTAKE_SECRET: {json.dumps(secret)} }};\n"
            f"const res = (function() {{\n{self.js_code}\n}})();\n"
            f"console.log(JSON.stringify(res));\n"
        )
        out = json.loads(_run_node_code(script))
        return out[0]["json"]

    def _valid_body(self, **overrides) -> dict:
        lead = {
            "name": "  Jordan Lee  ",
            "email": "jordan@example.com",
            "message": "Interested in a flat.",
        }
        lead.update(overrides)
        return {
            "id": "3FA85F64-5717-4562-B3FC-2C963F66AFA6",
            "lead": lead,
        }

    def test_auth_fail_closed_cases(self) -> None:
        auth_cases = [
            ("secret_unset", "", {"x-internal-secret": ""}),
            ("secret_whitespace", "   ", {"x-internal-secret": ""}),
            ("missing_header", "my_secret", {}),
            ("wrong_header", "my_secret", {"x-internal-secret": "other"}),
        ]
        for label, secret, headers in auth_cases:
            with self.subTest(case=label):
                item = self._eval({"headers": headers, "body": self._valid_body()}, secret=secret)
                self.assertFalse(item["ok"])
                self.assertEqual(item["httpStatus"], 401)
                self.assertEqual(item["responseBody"], {"error": "unauthorized"})

    def test_valid_payloads_with_and_without_phone(self) -> None:
        headers = {"x-internal-secret": "internal_secret_123"}

        with self.subTest(case="phone_omitted"):
            item = self._eval({"headers": headers, "body": self._valid_body()})
            self.assertTrue(item["ok"])
            self.assertFalse(item["captchaRequired"])
            self.assertEqual(item["id"], "3fa85f64-5717-4562-b3fc-2c963f66afa6")
            self.assertNotIn("phone", item["lead"])
            self.assertEqual(item["lead"]["name"], "Jordan Lee")

        with self.subTest(case="phone_blank_omitted"):
            item = self._eval({"headers": headers, "body": self._valid_body(phone="   ")})
            self.assertTrue(item["ok"])
            self.assertNotIn("phone", item["lead"])

        with self.subTest(case="phone_present_kept"):
            item = self._eval(
                {"headers": headers, "body": self._valid_body(phone=" +14155550192 ")}
            )
            self.assertTrue(item["ok"])
            self.assertEqual(item["lead"]["phone"], "+14155550192")

    def test_invalid_id_and_missing_fields_return_400(self) -> None:
        headers = {"x-internal-secret": "internal_secret_123"}

        for label, bad_id in (("missing", None), ("bad_uuid", "not-a-uuid")):
            with self.subTest(id_case=label):
                body = self._valid_body()
                if bad_id is None:
                    body.pop("id")
                else:
                    body["id"] = bad_id
                item = self._eval({"headers": headers, "body": body})
                self.assertFalse(item["ok"])
                self.assertEqual(item["httpStatus"], 400)
                self.assertEqual(
                    item["responseBody"],
                    {"error": "invalid_lead", "missing": ["id"]},
                )

        with self.subTest(case="missing_message"):
            body = self._valid_body(message="   ")
            item = self._eval({"headers": headers, "body": body})
            self.assertFalse(item["ok"])
            self.assertEqual(item["httpStatus"], 400)
            self.assertIn("message", item["responseBody"]["missing"])

    def test_unknown_fields_dropped_message_capped_and_non_object_body(self) -> None:
        headers = {"x-internal-secret": "internal_secret_123"}

        body = self._valid_body(unknown_extra="drop_me", message="m" * 6000)
        item = self._eval({"headers": headers, "body": body})
        self.assertTrue(item["ok"])
        self.assertNotIn("unknown_extra", item["lead"])
        self.assertEqual(len(item["lead"]["message"]), 5000)

        for label, bad_body in (("array", ["x"]), ("string", "abc"), ("int", 42), ("null", None)):
            with self.subTest(non_object=label):
                item_bad = self._eval({"headers": headers, "body": bad_body})
                self.assertFalse(item_bad["ok"])
                self.assertEqual(item_bad["httpStatus"], 400)

    def test_throwing_input_returns_500_workflow_error(self) -> None:
        script = (
            "const req = { headers: { 'x-internal-secret': 's' } };\n"
            "Object.defineProperty(req, 'body', { get() { throw new Error('boom'); } });\n"
            "const $input = { first: () => ({ json: req }) };\n"
            "const $env = { EMAIL_INTAKE_SECRET: 's' };\n"
            f"const res = (function() {{\n{self.js_code}\n}})();\n"
            "console.log(JSON.stringify(res));\n"
        )
        out = json.loads(_run_node_code(script))
        item = out[0]["json"]
        self.assertFalse(item["ok"])
        self.assertEqual(item["httpStatus"], 500)
        self.assertEqual(item["responseBody"], {"error": "workflow_error"})


@unittest.skipUnless(_HAS_NODE, "node CLI not found")
class TestInitStateAndGuardsBehaviour(unittest.TestCase):
    """Groups 5, 6, & 7: Init State, public Validate Lead guard, and Slack formatting."""

    def test_init_state_supplied_and_generated_uuids(self) -> None:
        js_code = _nodes_by_name("Init State")[0]["parameters"]["jsCode"]

        def eval_init(payload: dict) -> dict:
            script = (
                f"const $input = {{ first: () => ({{ json: {json.dumps(payload)} }}) }};\n"
                f"const res = (function() {{\n{js_code}\n}})();\n"
                "console.log(JSON.stringify(res));\n"
            )
            return json.loads(_run_node_code(script))[0]["json"]

        lead = {"name": "Jordan Lee", "email": "jordan@example.com", "message": "Hi"}
        supplied = "3FA85F64-5717-4562-B3FC-2C963F66AFA6"
        res_supplied = eval_init({"id": supplied, "lead": lead})
        self.assertEqual(res_supplied["id"], supplied.lower())
        self.assertEqual(res_supplied["attempt"], 1)
        self.assertEqual(res_supplied["maxAttempts"], 3)

        for label, bad_id in (
            ("absent", None),
            ("invalid_string", "not-a-uuid"),
            ("int_id", 12345),
            ("array_id", [supplied]),
        ):
            with self.subTest(case=label):
                payload = {"lead": lead} if bad_id is None else {"id": bad_id, "lead": lead}
                res_gen = eval_init(payload)
                self.assertEqual(len(res_gen["id"]), 36)
                self.assertNotEqual(res_gen["id"], supplied.lower())
                self.assertEqual(res_gen["attempt"], 1)
                self.assertEqual(res_gen["maxAttempts"], 3)

    def test_public_validate_lead_never_emits_id_key(self) -> None:
        js_code = _nodes_by_name("Validate Lead")[0]["parameters"]["jsCode"]
        req = {
            "body": {
                "id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
                "name": "Jane Doe",
                "email": "jane@example.com",
                "phone": "+14155550192",
                "message": "Interested in a house.",
                "captcha_token": "tok_123",
            },
            "headers": {},
        }
        script = (
            f"const $input = {{ first: () => ({{ json: {json.dumps(req)} }}) }};\n"
            "const $env = { WEBHOOK_SHARED_SECRET: '' };\n"
            f"const res = (function() {{\n{js_code}\n}})();\n"
            "console.log(JSON.stringify(res));\n"
        )
        item = json.loads(_run_node_code(script))[0]["json"]
        self.assertTrue(item["ok"])
        self.assertNotIn("id", item)

    def test_slack_success_renders_sms_no_phone_without_pii(self) -> None:
        js_code = _nodes_by_name("Build Slack Success")[0]["parameters"]["jsCode"]
        canary_lead = {
            "name": "CANARY_NAME_XYZ",
            "email": "canary_email@example.com",
            "phone": "+19999999999",
            "message": "CANARY_SECRET_MESSAGE_XYZ",
            "property_type": "house",
            "preferred_location": "Austin",
        }
        state = {
            "id": "lead-no-phone-001",
            "category": "warm",
            "score": 60,
            "lead": canary_lead,
            "steps": [
                {"name": "score", "status": "succeeded", "reason": "scored"},
                {"name": "email", "status": "succeeded", "reason": "dry_run"},
                {"name": "sms", "status": "skipped", "reason": "no_phone"},
                {"name": "crm", "status": "succeeded", "reason": "dry_run"},
            ],
        }
        script = (
            f"const $input = {{ item: {{ json: {json.dumps(state)} }} }};\n"
            f"const res = (function() {{\n{js_code}\n}})();\n"
            "console.log(JSON.stringify(res));\n"
        )
        out = json.loads(_run_node_code(script))
        text = out["json"]["slackPayload"]["text"]
        self.assertIn("sms: no_phone", text)
        for canary in (
            "CANARY_NAME_XYZ",
            "canary_email@example.com",
            "+19999999999",
            "CANARY_SECRET_MESSAGE_XYZ",
        ):
            self.assertNotIn(canary, text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
