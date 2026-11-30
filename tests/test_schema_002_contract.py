"""
tests/test_schema_002_contract.py

Offline schema-contract tests for db/migrations/002_leads_phone_optional.sql
and its compatibility invariants with db/migrations/001_create_leads.sql.

Rules enforced:
- Standard library only; no network access; .env is never read.
- main.py is never imported.
"""

from pathlib import Path
import re
import unittest

_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "db" / "migrations"
_SQL_001_PATH = _MIGRATIONS_DIR / "001_create_leads.sql"
_SQL_002_PATH = _MIGRATIONS_DIR / "002_leads_phone_optional.sql"

_NON_PHONE_COLUMNS = (
    "id",
    "created_at",
    "name",
    "email",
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
)


def _strip_comments_lower(text: str) -> str:
    """Return lower-cased SQL with '--' comment lines removed."""
    lines = [
        line for line in text.splitlines()
        if not line.lstrip().startswith("--")
    ]
    return "\n".join(lines).lower()


class TestSchema002Contract(unittest.TestCase):
    """Verify migration 002 file hygiene, SQL contract, and 001 invariants."""

    @classmethod
    def setUpClass(cls):
        for label, path in (
            ("001_create_leads.sql", _SQL_001_PATH),
            ("002_leads_phone_optional.sql", _SQL_002_PATH),
        ):
            if not path.is_file():
                raise FileNotFoundError(
                    f"Migration file missing ({label}): {path}"
                )

        cls.raw_002_bytes = _SQL_002_PATH.read_bytes()
        cls.sql_001_text = _SQL_001_PATH.read_text(encoding="utf-8")
        cls.sql_002_text = _SQL_002_PATH.read_text(encoding="utf-8")
        cls.norm_001 = _strip_comments_lower(cls.sql_001_text)
        cls.norm_002 = _strip_comments_lower(cls.sql_002_text)

    def test_1_migration_002_file_hygiene(self):
        """002_leads_phone_optional.sql is pure ASCII, no BOM, no CR, single LF."""
        raw = self.raw_002_bytes
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM found")
        raw.decode("ascii")
        self.assertNotIn(b"\r", raw, "CR found in migration 002")
        self.assertTrue(raw.endswith(b"\n"), "Migration 002 must end with LF")
        self.assertFalse(
            raw.endswith(b"\n\n"),
            "Migration 002 must end with a single LF",
        )

    def test_2_migrations_directory_filenames(self):
        """db/migrations contains exactly migrations 001 and 002."""
        actual = sorted(
            p.name for p in _MIGRATIONS_DIR.iterdir() if p.is_file()
        )
        self.assertEqual(
            actual,
            ["001_create_leads.sql", "002_leads_phone_optional.sql"],
        )

    def test_3_exact_alter_table_statement_once(self):
        """002 runs alter table public.leads alter column phone drop not null once."""
        target = "alter table public.leads alter column phone drop not null;"
        self.assertEqual(self.norm_002.count(target), 1)
        alter_table_hits = re.findall(r"\balter\s+table\b", self.norm_002)
        self.assertEqual(len(alter_table_hits), 1)

    def test_4_notify_pgrst_reload_schema_once(self):
        """002 reloads the PostgREST schema cache exactly once."""
        target = "notify pgrst, 'reload schema';"
        self.assertEqual(self.norm_002.count(target), 1)

    def test_5_forbidden_statements_and_other_alter_columns_absent(self):
        """002 contains no privilege, policy, drop, delete, or RLS-disable SQL."""
        forbidden_patterns = (
            ("grant", r"\bgrant\b"),
            ("revoke", r"\brevoke\b"),
            ("create policy", r"\bcreate\s+policy\b"),
            ("drop table", r"\bdrop\s+table\b"),
            ("drop constraint", r"\bdrop\s+constraint\b"),
            ("delete", r"\bdelete\b"),
            ("disable row level security", r"\bdisable\s+row\s+level\s+security\b"),
            ("truncate", r"\btruncate\b"),
        )
        for label, pattern in forbidden_patterns:
            with self.subTest(forbidden=label):
                self.assertIsNone(
                    re.search(pattern, self.norm_002),
                    f"Forbidden SQL '{label}' found in migration 002",
                )

        alter_cols = re.findall(
            r"\balter\s+column\s+([a-z0-9_\"\.]+)",
            self.norm_002,
        )
        self.assertEqual(alter_cols, ["phone"])

    def test_6_migration_001_preserves_phone_check_and_rls(self):
        """001 still defines leads_phone_min_length (>= 7) and enables RLS."""
        self.assertRegex(
            self.norm_001,
            r"constraint\s+leads_phone_min_length\b[^\n]*>=\s*7",
        )
        self.assertIn("enable row level security", self.norm_001)

    def test_7_alter_statements_touch_only_phone(self):
        """No column other than phone is referenced in any alter statement."""
        alter_stmts = [
            stmt.strip()
            for stmt in self.norm_002.split(";")
            if re.search(r"\balter\b", stmt)
        ]
        self.assertEqual(len(alter_stmts), 1)
        stmt = alter_stmts[0]

        targeted = re.findall(
            r"\b(?:alter|add|drop|rename)\s+column\s+([a-z0-9_\"\.]+)",
            stmt,
        )
        self.assertEqual(targeted, ["phone"])

        for col in _NON_PHONE_COLUMNS:
            with self.subTest(column=col):
                self.assertIsNone(
                    re.search(rf"\b{re.escape(col)}\b", stmt),
                    f"Unexpected non-phone column {col!r} in alter statement",
                )


if __name__ == "__main__":
    unittest.main()
