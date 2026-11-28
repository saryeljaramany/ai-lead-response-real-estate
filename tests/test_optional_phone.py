"""
tests/test_optional_phone.py

Offline tests verifying optional LeadInput.phone across models, HubSpot,
Supabase, LLM SMS generation, pipeline orchestration, HTTP routers, and
privacy guarantees.

Rules enforced:
- Standard library unittest + FastAPI TestClient only; no network calls.
- Pure ASCII, UTF-8 without BOM, LF only.
- main.py is never imported.
"""

from __future__ import annotations

import json
import logging
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from models import LeadInput, LeadRecord, LeadScore
import routers.ai as ai_router
import routers.leads as leads_router
import services.hubspot_service as hubspot_service
import services.llm_service as llm_service
import services.pipeline_service as pipeline_service
from services.pipeline_service import PipelineResult, StepResult, run_pipeline
import services.supabase_service as supabase_service
from tests.test_pipeline_service import FakeStore, make_deps, make_sample_lead


class _ListLogHandler(logging.Handler):
    """Collect formatted log messages emitted by pipeline_service."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


def _make_score(score: int = 87, priority_level: str = "urgent") -> LeadScore:
    return LeadScore(
        score=score,
        reasoning="Clear buyer intent in Austin.",
        suggested_action="Reach out via email.",
        priority_level=priority_level,
    )


class TestOptionalPhone(unittest.TestCase):
    """Verify None / omitted phone behaviour across the entire stack."""

    def test_01_lead_input_without_phone_builds_and_roundtrips(self) -> None:
        lead = LeadInput(
            name="Jordan Lee",
            email="jordan@example.com",
            message="Interested in two-bedroom apartments.",
        )
        self.assertIsNone(lead.phone)
        dumped = lead.model_dump(mode="json")
        self.assertIsNone(dumped["phone"])
        rebuilt = LeadInput(**dumped)
        self.assertIsNone(rebuilt.phone)

    def test_02_pipeline_no_phone_warm_or_hot_skips_sms_only(self) -> None:
        def fail_if_called(raw: object) -> object:
            raise AssertionError(f"normalize_phone should not be called, got {raw!r}")

        for label, score_val, prio in (
            ("warm", 55, "normal"),
            ("hot", 87, "urgent"),
        ):
            with self.subTest(tier=label):
                call_log: list[str] = []
                store = FakeStore(call_log=call_log)
                deps = make_deps(
                    call_log=call_log,
                    store=store,
                    normalize_phone=fail_if_called,
                    score_lead=lambda lead, s=score_val, p=prio: (
                        call_log.append("score") or _make_score(s, p)
                    ),
                )
                lead = make_sample_lead(phone=None)
                result = run_pipeline(lead, deps=deps)

                self.assertEqual(result.status, "completed")
                by_name = {s.name: s for s in result.steps}
                self.assertEqual(by_name["intake"].status, "succeeded")
                self.assertEqual(by_name["intake"].reason, "no_phone")
                self.assertEqual(by_name["email"].status, "succeeded")
                self.assertEqual(by_name["sms"].status, "skipped")
                self.assertEqual(by_name["sms"].reason, "no_phone")
                self.assertEqual(by_name["crm"].status, "succeeded")

                self.assertNotIn("generate_sms", call_log)
                self.assertNotIn("send_sms", call_log)

                stored = store.records[result.lead_id]
                self.assertIsNone(stored.lead.phone)
                self.assertFalse(stored.sms_sent)
                self.assertTrue(stored.email_sent)
                self.assertTrue(stored.hubspot_created)
                self.assertTrue(json.dumps(result.to_dict()))

    def test_03_pipeline_no_phone_cold_skips_with_cold_lead(self) -> None:
        call_log: list[str] = []
        deps = make_deps(
            call_log=call_log,
            score_lead=lambda lead: call_log.append("score") or _make_score(20, "low"),
        )
        lead = make_sample_lead(phone=None)
        result = run_pipeline(lead, deps=deps)

        self.assertEqual(result.status, "completed")
        by_name = {s.name: s for s in result.steps}
        self.assertEqual(by_name["intake"].reason, "no_phone")
        for step_name in ("email", "sms", "crm"):
            with self.subTest(step=step_name):
                self.assertEqual(by_name[step_name].status, "skipped")
                self.assertEqual(by_name[step_name].reason, "cold_lead")

    def test_04_pipeline_happy_path_with_phone_unchanged(self) -> None:
        call_log: list[str] = []
        deps = make_deps(call_log=call_log)
        lead = make_sample_lead(phone="+14155550192")
        result = run_pipeline(lead, deps=deps)

        self.assertEqual(result.status, "completed")
        self.assertEqual(
            [s.name for s in result.steps],
            ["intake", "score", "store", "email", "sms", "crm"],
        )
        expected_reasons = {
            "intake": "unchanged",
            "score": "scored",
            "store": "created",
            "email": "sent",
            "sms": "sent",
            "crm": "synced",
        }
        for step in result.steps:
            with self.subTest(step=step.name):
                self.assertEqual(step.status, "succeeded")
                self.assertEqual(step.reason, expected_reasons[step.name])

    def test_05_hubspot_omits_none_phone(self) -> None:
        record = LeadRecord(lead=make_sample_lead(phone=None), score=_make_score())
        contact = hubspot_service.contact_from_record(record)
        self.assertIsNone(contact.phone)

        props, summary = hubspot_service._build_properties(contact)
        self.assertNotIn("phone", props)
        self.assertEqual(summary["standard"], ["firstname", "lastname"])

    def test_06_supabase_row_roundtrip_with_none_phone(self) -> None:
        record = LeadRecord(lead=make_sample_lead(phone=None), score=_make_score())
        row = supabase_service._record_to_row(record)
        expected_keys = {
            "id",
            "created_at",
            "name",
            "email",
            "phone",
            "message",
            "property_type",
            "preferred_location",
            "budget",
            "timeline",
            "score",
            "category",
            "reasoning",
            "suggested_action",
            "priority_level",
            "email_sent",
            "sms_sent",
            "hubspot_created",
        }
        self.assertEqual(set(row.keys()), expected_keys)
        self.assertEqual(len(row), 18)
        self.assertIsNone(row["phone"])

        restored = supabase_service._row_to_record(row)
        self.assertIsNone(restored.lead.phone)
        self.assertEqual(restored.lead.email, record.lead.email)
        self.assertEqual(restored.score.score, record.score.score)

    def test_07_llm_generate_sms_rejects_none_phone_before_client(self) -> None:
        lead = make_sample_lead(phone=None)
        score = _make_score()
        with patch("services.llm_service._get_client") as mock_get_client:
            with self.assertRaises(ValueError) as ctx:
                llm_service.generate_sms(lead, score)
            self.assertIn("no phone number", str(ctx.exception))
            mock_get_client.assert_not_called()

    def test_08_http_routers_optional_phone(self) -> None:
        ai_app = FastAPI()
        ai_app.include_router(ai_router.router)
        ai_client = TestClient(ai_app)

        base_lead = {
            "name": "Jordan Lee",
            "email": "jordan@example.com",
            "message": "Looking for a condo downtown.",
        }
        sample_score = _make_score()

        with self.subTest(endpoint="POST /ai/score-lead"):
            with patch("routers.ai.score_lead", return_value=sample_score) as mock_score:
                resp = ai_client.post("/ai/score-lead", json=base_lead)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["score"], 87)
            mock_score.assert_called_once()

        with self.subTest(endpoint="POST /ai/generate-sms"):
            resp = ai_client.post(
                "/ai/generate-sms",
                json={"lead": base_lead, "score": sample_score.model_dump(mode="json")},
            )
            self.assertEqual(resp.status_code, 422)
            self.assertIn("no phone number", resp.json()["detail"])

        leads_app = FastAPI()
        leads_app.include_router(leads_router.router)
        leads_client = TestClient(leads_app)
        fake_result = PipelineResult(
            lead_id="3fa85f64-5717-4562-b3fc-2c963f66afa6",
            status="completed",
            persisted=True,
            created=True,
            idempotency_key_generated=True,
            category="hot",
            score=87,
            steps=[
                StepResult(name="intake", status="succeeded", reason="no_phone"),
                StepResult(name="score", status="succeeded", reason="scored"),
                StepResult(name="store", status="succeeded", reason="created"),
                StepResult(name="email", status="succeeded", reason="sent"),
                StepResult(name="sms", status="skipped", reason="no_phone"),
                StepResult(name="crm", status="succeeded", reason="synced"),
            ],
            retry_steps=[],
            repair=[],
            failed_step=None,
        )

        with self.subTest(endpoint="POST /leads/process"):
            with patch("routers.leads.process_lead", return_value=fake_result) as mock_proc:
                resp = leads_client.post("/leads/process", json={"lead": base_lead})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["status"], "completed")
            mock_proc.assert_called_once()

    def test_09_privacy_canary_absent_from_result_and_logs(self) -> None:
        canaries = (
            "CanaryZebraName",
            "canary-zebra@example.com",
            "CanaryPrivateMessage99",
        )
        lead = make_sample_lead(
            name=canaries[0],
            email=canaries[1],
            message=canaries[2],
            phone=None,
        )
        handler = _ListLogHandler()
        logger = pipeline_service.logger
        logger.addHandler(handler)
        try:
            # Run once cleanly and once with a failing email send so warning logs emit.
            res_ok = run_pipeline(lead, deps=make_deps())
            res_fail = run_pipeline(
                lead,
                deps=make_deps(
                    send_email=lambda payload: (_ for _ in ()).throw(RuntimeError("boom")),
                ),
            )
        finally:
            logger.removeHandler(handler)

        serialized = json.dumps(res_ok.to_dict()) + json.dumps(res_fail.to_dict())
        log_blob = "\n".join(handler.messages)
        for canary in canaries:
            with self.subTest(canary=canary):
                self.assertNotIn(canary, serialized)
                self.assertNotIn(canary, log_blob)


if __name__ == "__main__":
    unittest.main()
