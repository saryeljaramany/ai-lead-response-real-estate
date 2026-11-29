"""
tests/test_email_intake_router.py

Integration and static tests for POST /intake/email/evaluate (routers/intake.py)
and its registration in main.py.

Rules enforced:
- Standard library unittest + unittest.mock + FastAPI TestClient only.
- No network access, no .env file read.
- Pure ASCII, UTF-8 without BOM, LF only.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.intake as intake
from services.supabase_service import LeadStoreError
from tests.test_email_intake_service import make_mail


_REPO = Path(__file__).resolve().parent.parent
_DEMO_ENV = {"GMAIL_SENDER_EMAIL": "demo.box@example.com"}
_SECRET_40 = "A" * 40
_ALLOWED_ERROR_KEYS = {"loc", "msg", "type"}


def _build_throwaway_client() -> TestClient:
    app = FastAPI()
    app.include_router(intake.router)
    return TestClient(app, raise_server_exceptions=False)


class TestIntakeRouterThrowaway(unittest.TestCase):
    """Router tests mounting only routers.intake.router on a throwaway app."""

    def setUp(self) -> None:
        self.client = _build_throwaway_client()

    def test_valid_body_returns_200_accept(self) -> None:
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            with patch("routers.intake.lead_exists", return_value=False), \
                 patch("routers.intake.count_recent_leads_by_email", return_value=0):
                resp = self.client.post("/intake/email/evaluate", json=make_mail())

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["decision"], "accept")
        self.assertEqual(body["reason"], "accepted")
        self.assertIsNotNone(body["lead"])
        self.assertIsInstance(body["lead_id"], str)
        self.assertEqual(len(body["lead_id"]), 36)

    def test_auto_submitted_returns_200_ignore_null_lead(self) -> None:
        mail = make_mail(
            headers={
                **make_mail()["headers"],
                "auto-submitted": "auto-replied",
            }
        )
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            resp = self.client.post("/intake/email/evaluate", json=mail)

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["decision"], "ignore")
        self.assertEqual(body["reason"], "auto_submitted")
        self.assertIsNone(body["lead"])
        self.assertIsNone(body["lead_id"])

    def test_empty_body_returns_200_ignore_fail_closed(self) -> None:
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            resp = self.client.post("/intake/email/evaluate", json={})

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["decision"], "ignore")
        self.assertIsNone(body["lead"])

    def test_oversized_text_returns_422(self) -> None:
        mail = make_mail(text="x" * 200001)
        resp = self.client.post("/intake/email/evaluate", json=mail)
        self.assertEqual(resp.status_code, 422)

    def test_runtime_error_returns_masked_500(self) -> None:
        with patch("routers.intake.evaluate_email", side_effect=RuntimeError("boom")):
            resp = self.client.post("/intake/email/evaluate", json=make_mail())

        self.assertEqual(resp.status_code, 500)
        detail = resp.json().get("detail", "")
        self.assertEqual(detail, "Unexpected error while evaluating the email.")
        self.assertNotIn("boom", detail)

    def test_value_error_returns_422(self) -> None:
        with patch("routers.intake.evaluate_email", side_effect=ValueError("bad input")):
            resp = self.client.post("/intake/email/evaluate", json=make_mail())

        self.assertEqual(resp.status_code, 422)
        self.assertIn("bad input", resp.json().get("detail", ""))


class TestIntakeStaticContracts(unittest.TestCase):
    """Static checks for main.py registration and Caddyfile exposure."""

    def test_main_py_registers_intake_router(self) -> None:
        content = (_REPO / "main.py").read_text(encoding="utf-8")
        import_lines = [
            line for line in content.splitlines()
            if line.strip().startswith("from routers import")
        ]
        self.assertEqual(len(import_lines), 1)
        imported = [
            name.strip()
            for name in import_lines[0].replace("from routers import", "").split(",")
        ]
        self.assertIn("intake", imported)
        self.assertIn("app.include_router(intake.router)", content)

    def test_caddyfile_never_exposes_intake(self) -> None:
        caddy = (_REPO / "deploy" / "Caddyfile").read_text(encoding="utf-8")
        self.assertNotIn("/intake", caddy)
        self.assertNotIn("email/evaluate", caddy)


class TestIntakeMainIsolation(unittest.TestCase):
    """Isolated main.app checks for auth precedence and sanitized 422 handler."""

    @classmethod
    def setUpClass(cls) -> None:
        sys.modules.pop("main", None)
        with patch("dotenv.load_dotenv"), patch.dict(
            os.environ, {"API_SECRET_KEY": _SECRET_40}, clear=True
        ):
            import main

        cls.main_mod = main
        cls.client = TestClient(main.app, raise_server_exceptions=False)
        cls.headers = {"X-API-Key": _SECRET_40}

    def test_auth_and_sanitized_422_on_main_app(self) -> None:
        with patch.dict(
            os.environ,
            {"API_SECRET_KEY": _SECRET_40, **_DEMO_ENV},
            clear=True,
        ):
            with self.subTest(case="missing_api_key_401"):
                resp = self.client.post("/intake/email/evaluate", json=make_mail())
                self.assertEqual(resp.status_code, 401)

            with self.subTest(case="valid_with_key_200"):
                with patch("routers.intake.lead_exists", return_value=False), \
                     patch("routers.intake.count_recent_leads_by_email", return_value=0):
                    resp = self.client.post(
                        "/intake/email/evaluate",
                        headers=self.headers,
                        json=make_mail(),
                    )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["decision"], "accept")

            oversized_cases = [
                ("oversized_text", make_mail(text="CanaryText" + ("z" * 200000)), "CanaryText"),
                (
                    "oversized_header_value",
                    make_mail(headers={"x-custom": "CanaryHeader" + ("z" * 20000)}),
                    "CanaryHeader",
                ),
            ]
            for label, payload, canary in oversized_cases:
                with self.subTest(case=label):
                    resp = self.client.post(
                        "/intake/email/evaluate",
                        headers=self.headers,
                        json=payload,
                    )
                    self.assertEqual(resp.status_code, 422)
                    body = resp.json()
                    self.assertEqual(set(body.keys()), {"detail"})
                    self.assertIsInstance(body["detail"], list)
                    self.assertGreater(len(body["detail"]), 0)
                    for item in body["detail"]:
                        self.assertTrue(set(item.keys()).issubset(_ALLOWED_ERROR_KEYS))
                    self.assertNotIn(canary, resp.text)


class TestIntakeRouterDedupAndCap(unittest.TestCase):
    """Tests for duplicate detection, sender rate cap, and DB error mapping."""

    def setUp(self) -> None:
        self.client = _build_throwaway_client()

    def test_unknown_id_and_count_thresholds(self) -> None:
        cases = [
            ("unknown_count_0", False, 0, "accept", "accepted"),
            ("unknown_count_2", False, 2, "accept", "accepted"),
            ("unknown_count_3_capped", False, 3, "ignore", "sender_cap"),
        ]
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            for label, exists, count, exp_decision, exp_reason in cases:
                with self.subTest(case=label):
                    with patch("routers.intake.lead_exists", return_value=exists), \
                         patch("routers.intake.count_recent_leads_by_email", return_value=count):
                        resp = self.client.post("/intake/email/evaluate", json=make_mail())
                    self.assertEqual(resp.status_code, 200)
                    data = resp.json()
                    self.assertEqual(data["decision"], exp_decision)
                    self.assertEqual(data["reason"], exp_reason)
                    if exp_decision == "accept":
                        self.assertIsNotNone(data["lead"])
                        self.assertIsNotNone(data["lead_id"])
                    else:
                        self.assertIsNone(data["lead"])
                        self.assertIsNone(data["lead_id"])

    def test_duplicate_lead_id_ignores_and_skips_count_lookup(self) -> None:
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            with patch("routers.intake.lead_exists", return_value=True) as mock_exists, \
                 patch("routers.intake.count_recent_leads_by_email") as mock_count:
                resp = self.client.post("/intake/email/evaluate", json=make_mail())

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["decision"], "ignore")
        self.assertEqual(data["reason"], "duplicate")
        self.assertIsNone(data["lead"])
        self.assertIsNone(data["lead_id"])
        mock_exists.assert_called_once()
        mock_count.assert_not_called()

    def test_db_errors_map_to_502_or_500_never_accept(self) -> None:
        error_cases = [
            ("transient_502", LeadStoreError("Supabase down.", category="transient"), 502),
            ("config_500", LeadStoreError("Schema mismatch.", category="config"), 500),
        ]
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            for label, exc, expected_status in error_cases:
                with self.subTest(case=label):
                    with patch("routers.intake.lead_exists", side_effect=exc):
                        resp = self.client.post("/intake/email/evaluate", json=make_mail())
                    self.assertEqual(resp.status_code, expected_status)
                    self.assertEqual(resp.json().get("detail"), str(exc))

    def test_rule_ignore_never_calls_supabase_lookups(self) -> None:
        ignore_payloads = [
            ("empty_body", {}),
            (
                "auto_submitted",
                make_mail(headers={**make_mail()["headers"], "auto-submitted": "auto-replied"}),
            ),
            ("auth_failed", make_mail(headers={})),
        ]
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            for label, payload in ignore_payloads:
                with self.subTest(case=label):
                    with patch("routers.intake.lead_exists") as mock_exists, \
                         patch("routers.intake.count_recent_leads_by_email") as mock_count:
                        resp = self.client.post("/intake/email/evaluate", json=payload)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.json()["decision"], "ignore")
                    mock_exists.assert_not_called()
                    mock_count.assert_not_called()

    def test_since_argument_and_limit_passed_to_sender_cap(self) -> None:
        before = datetime.now(timezone.utc) - timedelta(hours=24)
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            with patch("routers.intake.lead_exists", return_value=False), \
                 patch("routers.intake.count_recent_leads_by_email", return_value=0) as mock_count:
                resp = self.client.post("/intake/email/evaluate", json=make_mail())

        self.assertEqual(resp.status_code, 200)
        mock_count.assert_called_once()
        email_arg, since_arg, limit_arg = mock_count.call_args[0]
        self.assertEqual(email_arg, "alex.mercer@example.com")
        self.assertIsNotNone(since_arg.tzinfo)
        self.assertIsNotNone(since_arg.utcoffset())
        self.assertLessEqual(abs((since_arg - before).total_seconds()), 60)
        self.assertEqual(limit_arg, 3)


if __name__ == "__main__":
    unittest.main()
