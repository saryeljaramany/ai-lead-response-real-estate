"""
tests/test_email_intake_service.py

Offline unit tests for services/email_intake_service.py.

Rules enforced:
- Standard library unittest + unittest.mock only; no network calls.
- Pure ASCII, UTF-8 without BOM, LF only.
- Table-driven tests with subTest.
- main.py is never imported.
"""

from __future__ import annotations

import importlib
import inspect
import os
from pathlib import Path
import unittest
from unittest.mock import patch
import uuid

import services.email_intake_service as eis


def make_mail(**overrides) -> dict:
    """Return a valid inbound email kwargs dict that passes all intake guards."""
    mail = {
        "from_address": "alex.mercer@example.com",
        "from_name": "Alex Mercer",
        "subject": "Looking for a flat",
        "text": "Hi, I want a 2-bedroom near the station. Call +14155550192.",
        "message_id": "<abc123@mail.example.com>",
        "headers": {
            "authentication-results": (
                "mx.google.com; dkim=pass header.i=@example.com; "
                "spf=pass; dmarc=pass (p=NONE) header.from=example.com"
            ),
            "return-path": "<alex.mercer@example.com>",
        },
    }
    mail.update(overrides)
    return mail


_DEMO_ENV = {"GMAIL_SENDER_EMAIL": "demo.box@example.com"}


class TestEmailIntakeService(unittest.TestCase):
    """Comprehensive tests for ordered inbound-email gatekeeper rules."""

    def test_01_accept_valid_email_and_deterministic_lead_id(self) -> None:
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            result = eis.evaluate_email(**make_mail(from_address="Alex.Mercer@EXAMPLE.COM"))
            other = eis.evaluate_email(
                **make_mail(message_id="<def456@mail.example.com>")
            )

        self.assertEqual(result.decision, "accept")
        self.assertEqual(result.reason, "accepted")
        self.assertIsNotNone(result.lead)
        self.assertEqual(result.lead.name, "Alex Mercer")
        self.assertEqual(result.lead.email, "alex.mercer@example.com")
        self.assertEqual(result.lead.phone, "+14155550192")
        self.assertTrue(result.lead.message.startswith("Subject: Looking for a flat\n\n"))

        expected_ns = uuid.uuid5(uuid.NAMESPACE_URL, "urn:lead-response:email-intake")
        expected_id = str(uuid.uuid5(expected_ns, "abc123@mail.example.com"))
        self.assertEqual(result.lead_id, expected_id)
        self.assertNotEqual(other.lead_id, result.lead_id)

    def test_02_ordered_rules_1_to_11_and_variants(self) -> None:
        base_headers = make_mail()["headers"]

        with patch.dict(os.environ, {}, clear=True):
            res_unset = eis.evaluate_email(**make_mail())
        self.assertEqual((res_unset.decision, res_unset.reason), ("ignore", "mailbox_not_configured"))

        with patch.dict(os.environ, {"GMAIL_SENDER_EMAIL": "   "}, clear=True):
            res_blank = eis.evaluate_email(**make_mail())
        self.assertEqual((res_blank.decision, res_blank.reason), ("ignore", "mailbox_not_configured"))

        ignore_cases = [
            ("invalid_sender_not_email", make_mail(from_address="not-an-email"), "invalid_sender"),
            ("invalid_sender_none", make_mail(from_address=None), "invalid_sender"),
            ("self_sent_mixed_case", make_mail(from_address="DEMO.BOX@Example.Com"), "self_sent"),
            (
                "auto_submitted_replied",
                make_mail(headers={**base_headers, "auto-submitted": "auto-replied"}),
                "auto_submitted",
            ),
            (
                "precedence_bulk",
                make_mail(headers={**base_headers, "precedence": "bulk"}),
                "auto_submitted",
            ),
            (
                "precedence_junk",
                make_mail(headers={**base_headers, "precedence": "junk"}),
                "auto_submitted",
            ),
            (
                "x_autoreply",
                make_mail(headers={**base_headers, "x-autoreply": "yes"}),
                "auto_submitted",
            ),
            (
                "x_autorespond_prefix",
                make_mail(headers={**base_headers, "x-autorespond-foo": "1"}),
                "auto_submitted",
            ),
            (
                "list_id",
                make_mail(headers={**base_headers, "list-id": "<news.example.com>"}),
                "bulk_or_list",
            ),
            (
                "list_unsubscribe",
                make_mail(headers={**base_headers, "list-unsubscribe": "<https://example.com/u>"}),
                "bulk_or_list",
            ),
            (
                "list_post",
                make_mail(headers={**base_headers, "list-post": "<mailto:list@example.com>"}),
                "bulk_or_list",
            ),
            (
                "bounce_empty_return_path",
                make_mail(headers={**base_headers, "return-path": "<>"}),
                "bounce",
            ),
            (
                "bounce_multipart_report",
                make_mail(
                    headers={
                        **base_headers,
                        "content-type": "multipart/report; report-type=delivery-status",
                    }
                ),
                "bounce",
            ),
            ("no_reply_noreply", make_mail(from_address="noreply@example.com"), "no_reply_sender"),
            ("no_reply_hyphen", make_mail(from_address="no-reply@example.com"), "no_reply_sender"),
            ("no_reply_mailer_daemon", make_mail(from_address="mailer-daemon@example.com"), "no_reply_sender"),
            ("no_reply_postmaster", make_mail(from_address="postmaster@example.com"), "no_reply_sender"),
            ("no_reply_bounce_plus", make_mail(from_address="bounce+abc@example.com"), "no_reply_sender"),
            ("no_reply_bounces", make_mail(from_address="bounces@example.com"), "no_reply_sender"),
            (
                "reply_thread_in_reply_to",
                make_mail(headers={**base_headers, "in-reply-to": "<prev@mail.example.com>"}),
                "reply_thread",
            ),
            (
                "reply_thread_references",
                make_mail(headers={**base_headers, "references": "<r1@mail.example.com>"}),
                "reply_thread",
            ),
            ("auth_missing", make_mail(headers={"return-path": "<a@example.com>"}), "auth_failed"),
            (
                "auth_dmarc_fail",
                make_mail(headers={"authentication-results": "mx.google.com; dmarc=fail"}),
                "auth_failed",
            ),
            (
                "auth_wrong_host",
                make_mail(headers={"authentication-results": "example.org; dmarc=pass"}),
                "auth_failed",
            ),
            (
                "auth_duplicate_mx_google",
                make_mail(
                    headers={
                        "authentication-results": (
                            "mx.google.com; dkim=pass; mx.google.com; dmarc=pass"
                        )
                    }
                ),
                "auth_failed",
            ),
            (
                "auth_list_of_two",
                make_mail(
                    headers={
                        "authentication-results": [
                            "mx.google.com; dmarc=pass",
                            "mx.google.com; dmarc=pass",
                        ]
                    }
                ),
                "auth_failed",
            ),
            ("no_message_id_none", make_mail(message_id=None), "no_message_id"),
            ("no_message_id_empty_brackets", make_mail(message_id=" <> "), "no_message_id"),
            ("empty_body_none", make_mail(text=None), "empty_body"),
            ("empty_body_whitespace", make_mail(text="   \n  "), "empty_body"),
            ("empty_body_quoted_only", make_mail(text="> hello\n  > quoted"), "empty_body"),
        ]

        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            for label, mail_kwargs, expected_reason in ignore_cases:
                with self.subTest(case=label):
                    res = eis.evaluate_email(**mail_kwargs)
                    self.assertEqual(res.decision, "ignore")
                    self.assertEqual(res.reason, expected_reason)
                    self.assertIsNone(res.lead_id)
                    self.assertIsNone(res.lead)

            # Auto-Submitted: no AND list-of-1 authentication-results MUST accept
            accept_variants = [
                (
                    "auto_submitted_no",
                    make_mail(headers={**base_headers, "auto-submitted": "no"}),
                ),
                (
                    "auth_list_of_one",
                    make_mail(
                        headers={
                            "authentication-results": ["mx.google.com; dmarc=pass"]
                        }
                    ),
                ),
            ]
            for label, mail_kwargs in accept_variants:
                with self.subTest(accept_case=label):
                    res = eis.evaluate_email(**mail_kwargs)
                    self.assertEqual(res.decision, "accept")
                    self.assertEqual(res.reason, "accepted")

    def test_03_mixed_case_header_keys(self) -> None:
        valid_auth = "mx.google.com; dkim=pass; dmarc=pass"
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            res_ok = eis.evaluate_email(
                **make_mail(
                    headers={
                        "Auto-Submitted": "No",
                        "AUTHENTICATION-RESULTS": valid_auth,
                    }
                )
            )
            self.assertEqual(res_ok.decision, "accept")

            res_auto = eis.evaluate_email(
                **make_mail(
                    headers={
                        "Auto-Submitted": "auto-generated",
                        "AUTHENTICATION-RESULTS": valid_auth,
                    }
                )
            )
            self.assertEqual((res_auto.decision, res_auto.reason), ("ignore", "auto_submitted"))

    def test_04_name_normalisation_and_fallbacks(self) -> None:
        name_cases = [
            ("local_part_tidied", None, "jane_doe42@example.com", "Jane Doe"),
            ("control_chars_and_spaces", "Alice\x00  Bob\x7f  ", "a@example.com", "Alice Bob"),
            ("capped_at_200", "A" * 300, "a@example.com", "A" * 200),
            ("digits_only_local", "   ", "1234@example.com", "Email Sender"),
        ]
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            for label, from_name, from_addr, expected in name_cases:
                with self.subTest(case=label):
                    res = eis.evaluate_email(
                        **make_mail(from_name=from_name, from_address=from_addr)
                    )
                    self.assertEqual(res.decision, "accept")
                    self.assertEqual(res.lead.name, expected)

    def test_05_phone_extraction_rules(self) -> None:
        with patch.dict(os.environ, {**_DEMO_ENV, "DEFAULT_COUNTRY_CODE": "US"}, clear=True):
            res_nat = eis.evaluate_email(
                **make_mail(text="Call me on (415) 555-0192 please.")
            )
            self.assertEqual(res_nat.lead.phone, "+14155550192")

        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            res_no_cc = eis.evaluate_email(
                **make_mail(text="Call me on (415) 555-0192 please.")
            )
            self.assertIsNone(res_no_cc.lead.phone)

            res_none = eis.evaluate_email(
                **make_mail(text="Please email me back tomorrow.")
            )
            self.assertIsNone(res_none.lead.phone)

            res_first = eis.evaluate_email(
                **make_mail(text="Office +14155550192 or mobile +14155550199.")
            )
            self.assertEqual(res_first.lead.phone, "+14155550192")

            res_quoted = eis.evaluate_email(
                **make_mail(text="Please email me.\n\n> Previous message: +14155550192")
            )
            self.assertIsNone(res_quoted.lead.phone)

    def test_06_message_and_subject_capping(self) -> None:
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            res_long = eis.evaluate_email(
                **make_mail(subject="Hello", text="x" * 9000)
            )
            self.assertEqual(len(res_long.lead.message), 5000)

            res_subj = eis.evaluate_email(
                **make_mail(subject="S" * 400, text="Body here.")
            )
            first_line = res_subj.lead.message.splitlines()[0]
            self.assertEqual(first_line, "Subject: " + ("S" * 300))

            for label, subj in [("none", None), ("blank", "   ")]:
                with self.subTest(subject=label):
                    res_nosubj = eis.evaluate_email(
                        **make_mail(subject=subj, text="Plain body text.")
                    )
                    self.assertFalse(res_nosubj.lead.message.startswith("Subject:"))
                    self.assertEqual(res_nosubj.lead.message, "Plain body text.")

    def test_07_never_raises_for_weird_input_types(self) -> None:
        weird_payloads = [
            ("all_none", {}),
            (
                "ints_and_lists",
                {
                    "message_id": 123,
                    "from_address": [],
                    "from_name": {},
                    "subject": 99,
                    "text": ["hi"],
                    "headers": None,
                },
            ),
            ("non_str_header_val", make_mail(headers={"a": 5})),
            ("list_of_ints_header", make_mail(headers={"authentication-results": [1, 2]})),
        ]
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            for label, kwargs in weird_payloads:
                with self.subTest(case=label):
                    res = eis.evaluate_email(**kwargs)
                    self.assertIsInstance(res, eis.EvaluationResult)
                    self.assertEqual(res.decision, "ignore")

    def test_08_source_hygiene_and_import_safety(self) -> None:
        src_path = (
            Path(__file__).resolve().parent.parent
            / "services"
            / "email_intake_service.py"
        )
        raw_bytes = src_path.read_bytes()
        raw_bytes.decode("ascii")
        src_text = raw_bytes.decode("ascii")

        for forbidden in ("os.environ", "print(", "import logging"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, src_text)

        with patch.dict(os.environ, {}, clear=True):
            importlib.reload(eis)
        self.assertTrue(inspect.isfunction(eis.evaluate_email))

    def test_09_privacy_on_ignore_no_canary_leak(self) -> None:
        canary_addr = "canary-sender@example.com"
        canary_name = "CanaryZebraSender"
        canary_body = "CanaryPrivateBodyText99"
        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            res = eis.evaluate_email(
                **make_mail(
                    from_address=canary_addr,
                    from_name=canary_name,
                    text=canary_body,
                    headers={"return-path": "<>"},
                )
            )
        self.assertEqual(res.decision, "ignore")
        dumped = repr(res) + " " + res.reason
        for canary in (canary_addr, canary_name, canary_body):
            with self.subTest(canary=canary):
                self.assertNotIn(canary, dumped)

    def test_10_raw_line_headers_from_n8n_gmail_trigger(self) -> None:
        base_headers = make_mail()["headers"]
        raw_auth = (
            "Authentication-Results: mx.google.com; \n"
            " dkim=pass header.i=@example.com; \n"
            " dmarc=pass (p=NONE) header.from=example.com"
        )
        raw_accept_headers = {
            "authentication-results": raw_auth,
            "return-path": "Return-Path: <sender@example.com>",
            "content-type": 'Content-Type: multipart/alternative; boundary="x"',
        }

        with patch.dict(os.environ, _DEMO_ENV, clear=True):
            # 1. Accept with all headers in raw-line form (including folded multi-line auth)
            with self.subTest(case="all_raw_line_accept"):
                res = eis.evaluate_email(**make_mail(headers=raw_accept_headers))
                self.assertEqual(res.decision, "accept")
                self.assertEqual(res.reason, "accepted")

            # 2. Raw-line accept/ignore variants
            raw_accept_variants = [
                (
                    "raw_auto_submitted_no",
                    {**raw_accept_headers, "auto-submitted": "Auto-Submitted: no"},
                ),
                (
                    "leading_ws_and_mixed_case_prefix",
                    {
                        "authentication-results": (
                            "  authentication-RESULTS : mx.google.com; dmarc=pass"
                        )
                    },
                ),
            ]
            for label, hdrs in raw_accept_variants:
                with self.subTest(case=label):
                    res = eis.evaluate_email(**make_mail(headers=hdrs))
                    self.assertEqual(res.decision, "accept")
                    self.assertEqual(res.reason, "accepted")

            raw_ignore_variants = [
                (
                    "raw_auto_submitted_replied",
                    {**raw_accept_headers, "auto-submitted": "Auto-Submitted: auto-replied"},
                    "auto_submitted",
                ),
                (
                    "raw_precedence_bulk",
                    {**raw_accept_headers, "precedence": "Precedence: bulk"},
                    "auto_submitted",
                ),
                (
                    "raw_return_path_empty",
                    {**raw_accept_headers, "return-path": "Return-Path: <>"},
                    "bounce",
                ),
                (
                    "raw_list_id",
                    {**raw_accept_headers, "list-id": "List-Id: <x.example.com>"},
                    "bulk_or_list",
                ),
                (
                    "raw_in_reply_to",
                    {**raw_accept_headers, "in-reply-to": "In-Reply-To: <a@b>"},
                    "reply_thread",
                ),
                (
                    "raw_auth_wrong_host",
                    {"authentication-results": "Authentication-Results: example.org; dmarc=pass"},
                    "auth_failed",
                ),
                (
                    "raw_auth_dmarc_fail",
                    {"authentication-results": "Authentication-Results: mx.google.com; dmarc=fail"},
                    "auth_failed",
                ),
            ]
            for label, hdrs, expected_reason in raw_ignore_variants:
                with self.subTest(case=label):
                    res = eis.evaluate_email(**make_mail(headers=hdrs))
                    self.assertEqual((res.decision, res.reason), ("ignore", expected_reason))

            # 3. Different header name is NOT stripped
            with self.subTest(case="mismatched_prefix_precedence_accepts"):
                res = eis.evaluate_email(
                    **make_mail(headers={**raw_accept_headers, "precedence": "List-Id: bulk"})
                )
                self.assertEqual(res.decision, "accept")

            with self.subTest(case="mismatched_prefix_auto_submitted_ignores"):
                res = eis.evaluate_email(
                    **make_mail(
                        headers={**raw_accept_headers, "auto-submitted": "Precedence: no"}
                    )
                )
                self.assertEqual((res.decision, res.reason), ("ignore", "auto_submitted"))

            # 4. Bare values regression
            with self.subTest(case="bare_accept_regression"):
                res = eis.evaluate_email(**make_mail(headers=base_headers))
                self.assertEqual(res.decision, "accept")

            with self.subTest(case="bare_ignore_regression"):
                res = eis.evaluate_email(
                    **make_mail(headers={**base_headers, "auto-submitted": "auto-replied"})
                )
                self.assertEqual((res.decision, res.reason), ("ignore", "auto_submitted"))

            # 5. List values normalised element-wise; list of 2 auth results still fails
            with self.subTest(case="list_single_raw_auth_accepts"):
                res = eis.evaluate_email(
                    **make_mail(
                        headers={
                            "authentication-results": [
                                "Authentication-Results: mx.google.com; dmarc=pass"
                            ],
                            "auto-submitted": ["Auto-Submitted: no"],
                        }
                    )
                )
                self.assertEqual(res.decision, "accept")

            with self.subTest(case="list_raw_auto_submitted_ignores"):
                res = eis.evaluate_email(
                    **make_mail(
                        headers={
                            **raw_accept_headers,
                            "auto-submitted": [
                                "Auto-Submitted: no",
                                "Auto-Submitted: auto-replied",
                            ],
                        }
                    )
                )
                self.assertEqual((res.decision, res.reason), ("ignore", "auto_submitted"))

            with self.subTest(case="list_two_raw_auth_fails"):
                res = eis.evaluate_email(
                    **make_mail(
                        headers={
                            "authentication-results": [
                                "Authentication-Results: mx.google.com; dmarc=pass",
                                "Authentication-Results: mx.google.com; dmarc=pass",
                            ]
                        }
                    )
                )
                self.assertEqual((res.decision, res.reason), ("ignore", "auth_failed"))

            # 6. Empty remainder after prefix never raises
            with self.subTest(case="empty_remainder_after_prefix"):
                res = eis.evaluate_email(
                    **make_mail(
                        headers={**raw_accept_headers, "auto-submitted": "Auto-Submitted:"}
                    )
                )
                self.assertIsInstance(res, eis.EvaluationResult)
                self.assertEqual((res.decision, res.reason), ("ignore", "auto_submitted"))


if __name__ == "__main__":
    unittest.main()
