"""
tests/test_supabase_lookups.py

Offline unit tests for lead_exists and count_recent_leads_by_email in
services/supabase_service.py.

Rules enforced:
- Standard library unittest + unittest.mock + httpx only; no network calls.
- Pure ASCII, UTF-8 without BOM, LF only.
- Table-driven tests with subTest.
- main.py is never imported.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

import services.supabase_service as svc


class FakeQueryBuilder:
    """In-memory PostgREST query builder supporting select/eq/gte/limit/execute."""

    def __init__(self, client: "FakeLookupClient") -> None:
        self.client = client
        self.eq_filters: list[tuple[str, object]] = []
        self.gte_filters: list[tuple[str, str]] = []
        self.limit_val: int | None = None

    def select(self, cols: str = "*") -> "FakeQueryBuilder":
        return self

    def eq(self, col: str, val: object) -> "FakeQueryBuilder":
        self.eq_filters.append((col, val))
        return self

    def gte(self, col: str, val: str) -> "FakeQueryBuilder":
        self.gte_filters.append((col, val))
        return self

    def limit(self, n: int) -> "FakeQueryBuilder":
        self.limit_val = n
        return self

    def execute(self) -> SimpleNamespace:
        if self.client._next_exc is not None:
            exc = self.client._next_exc
            self.client._next_exc = None
            raise exc

        results = []
        for row in self.client.rows:
            matched = True
            for col, val in self.eq_filters:
                if row.get(col) != val:
                    matched = False
                    break
            if not matched:
                continue
            for col, since_iso in self.gte_filters:
                raw_ts = row.get(col)
                if not isinstance(raw_ts, str):
                    matched = False
                    break
                if datetime.fromisoformat(raw_ts) < datetime.fromisoformat(since_iso):
                    matched = False
                    break
            if matched:
                results.append({"id": row["id"]})

        if self.limit_val is not None:
            results = results[: self.limit_val]
        return SimpleNamespace(data=results)


class FakeLookupClient:
    """Fresh in-memory Supabase client double for lookup tests."""

    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows = list(rows) if rows else []
        self._next_exc: Exception | None = None

    def fail_next(self, exc: Exception) -> None:
        self._next_exc = exc

    def table(self, name: str) -> FakeQueryBuilder:
        assert name == "leads", f"Expected table 'leads', got {name!r}"
        return FakeQueryBuilder(self)


class TestSupabaseLookups(unittest.TestCase):
    """Tests for lead_exists and count_recent_leads_by_email."""

    def test_supabase_service_source_is_ascii(self) -> None:
        src = Path(svc.__file__).read_bytes()
        src.decode("ascii")

    def test_lead_exists_true_false_and_invalid_uuid(self) -> None:
        known_id = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
        other_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        client = FakeLookupClient(rows=[{"id": known_id}])

        with patch("services.supabase_service._get_client", return_value=client):
            self.assertTrue(svc.lead_exists(known_id))
            self.assertTrue(svc.lead_exists(known_id.upper()))
            self.assertFalse(svc.lead_exists(other_id))

            for bad_id in ("not-a-uuid", "", "12345"):
                with self.subTest(bad_id=bad_id):
                    with self.assertRaises(ValueError):
                        svc.lead_exists(bad_id)

    def test_count_recent_leads_by_email_counts_and_caps(self) -> None:
        now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        since = now - timedelta(hours=24)

        for total_matching, expected in ((0, 0), (1, 1), (3, 3), (5, 3)):
            with self.subTest(matching=total_matching, expected=expected):
                rows = [
                    {
                        "id": f"00000000-0000-4000-8000-00000000000{i}",
                        "email": "a@example.com",
                        "created_at": (now - timedelta(hours=i)).isoformat(),
                    }
                    for i in range(total_matching)
                ]
                client = FakeLookupClient(rows=rows)
                with patch("services.supabase_service._get_client", return_value=client):
                    actual = svc.count_recent_leads_by_email("a@example.com", since, 3)
                self.assertEqual(actual, expected)

    def test_count_recent_leads_filtering_and_normalisation(self) -> None:
        now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        since = now - timedelta(hours=24)
        rows = [
            {
                "id": "00000000-0000-4000-8000-000000000001",
                "email": "a@example.com",
                "created_at": (now - timedelta(hours=1)).isoformat(),
            },
            {
                "id": "00000000-0000-4000-8000-000000000002",
                "email": "a@example.com",
                "created_at": (now - timedelta(hours=25)).isoformat(),
            },
            {
                "id": "00000000-0000-4000-8000-000000000003",
                "email": "other@example.com",
                "created_at": (now - timedelta(hours=2)).isoformat(),
            },
        ]
        client = FakeLookupClient(rows=rows)
        with patch("services.supabase_service._get_client", return_value=client):
            self.assertEqual(
                svc.count_recent_leads_by_email("  A@Example.COM ", since, 5),
                1,
            )

    def test_count_recent_leads_invalid_args_raise_value_error(self) -> None:
        valid_since = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        naive_since = datetime(2026, 11, 29, 12, 0, 0)
        invalid_cases = [
            ("naive_datetime", "a@example.com", naive_since, 3),
            ("limit_zero", "a@example.com", valid_since, 0),
            ("limit_negative", "a@example.com", valid_since, -2),
            ("limit_bool", "a@example.com", valid_since, True),
            ("blank_email", "   ", valid_since, 3),
            ("non_str_email", None, valid_since, 3),
        ]
        for label, email_arg, since_arg, limit_arg in invalid_cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    svc.count_recent_leads_by_email(email_arg, since_arg, limit_arg)

    def test_transient_httpx_error_and_email_canary_privacy(self) -> None:
        canary_email = "canary-secret-addr@example.com"
        valid_id = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
        since = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

        client = FakeLookupClient()
        with patch("services.supabase_service._get_client", return_value=client):
            client.fail_next(httpx.ConnectError("down"))
            with self.assertRaises(svc.LeadStoreError) as ctx_exists:
                svc.lead_exists(valid_id)
            self.assertEqual(ctx_exists.exception.category, "transient")

            client.fail_next(httpx.ReadTimeout("slow"))
            with self.assertRaises(svc.LeadStoreError) as ctx_count:
                svc.count_recent_leads_by_email(canary_email, since, 3)
            self.assertEqual(ctx_count.exception.category, "transient")
            self.assertNotIn(canary_email, str(ctx_count.exception))


if __name__ == "__main__":
    unittest.main()
