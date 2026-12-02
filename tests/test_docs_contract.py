"""
tests/test_docs_contract.py

Offline documentation-contract tests for README.md and
assets/architecture/diagrams.md.

Rules enforced:
- Pure ASCII, UTF-8 without BOM, LF line endings.
- Standard library only: pathlib, re, subprocess, unittest.
- Skips git-ls-files checks cleanly when git or .git is unavailable
  (for example inside the runtime/test Docker image).
"""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import unittest


_REPO_ROOT = Path(__file__).resolve().parent.parent
_README_PATH = _REPO_ROOT / "README.md"
_DIAGRAMS_PATH = _REPO_ROOT / "assets" / "architecture" / "diagrams.md"

_ENV_SOURCES = (
    "deploy/backend.env.example",
    "deploy/caddy.env.example",
    "deploy/n8n.env.example",
    "n8n-workflows/.env.n8n.example",
)
_COMPOSE_SOURCES = (
    "deploy/docker-compose.yml",
    "n8n-workflows/docker-compose.yml",
)

_TOP_LEVEL_DIRS = frozenset(
    {
        "assets",
        "db",
        "deploy",
        "models",
        "n8n-workflows",
        "routers",
        "services",
        "tests",
        "tools",
    }
)
_PATH_EXTENSIONS = (".py", ".json", ".yml", ".sql", ".md", ".html", ".js")
_RUNTIME_FILE_EXEMPTIONS = frozenset({"token.json", "credentials.json", ".env"})
_ENV_EXEMPTIONS = frozenset({"HOME"})

_BANNED_PLACEHOLDERS = (
    "oracle",
    "railway",
    "TODO",
    "FIXME",
    "your-name",
    "<PASTE",
    "demo.mp4",
)
_BANNED_HYPE = (
    "enterprise",
    "production-ready",
    "robust",
    "zero downtime",
    "zero-downtime",
    "bulletproof",
    "AI-powered",
)
_HONEST_LIMIT_KEYWORDS = (
    "dry-run",
    "CAPTCHA",
    "rate limit",
    "SQLite",
    "CORS",
    "retention",
    "CI",
    "DMARC",
    "no_phone",
)

_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_CAPS_ENV_RE = re.compile(r"\b([A-Z][A-Z0-9]*_[A-Z0-9_]+)\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"\+\d{8,}")
_TEST_COUNT_RE = re.compile(r"\b\d{3}\s+tests\b")


def _strip_fenced_blocks(text: str) -> str:
    """Return text with fenced code blocks removed."""
    return _FENCE_RE.sub("", text)


def _extract_mermaid_blocks(text: str) -> tuple[bool, list[str]]:
    """Verify balanced fenced blocks and extract normalised Mermaid blocks."""
    in_fence = False
    in_mermaid = False
    current_lines: list[str] = []
    blocks: list[str] = []

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not in_fence and stripped.startswith("```"):
            in_fence = True
            if stripped == "```mermaid":
                in_mermaid = True
                current_lines = []
        elif in_fence and stripped == "```":
            if in_mermaid:
                normalized = "\n".join(line.rstrip() for line in current_lines).strip()
                blocks.append(normalized)
                in_mermaid = False
                current_lines = []
            in_fence = False
        elif in_mermaid:
            current_lines.append(raw_line)

    balanced = not in_fence and not in_mermaid
    return balanced, blocks


def _collect_defined_env_vars() -> set[str]:
    """Collect real environment variable names from env templates and compose files."""
    defined: set[str] = set()

    for rel in _ENV_SOURCES:
        content = (_REPO_ROOT / rel).read_text(encoding="utf-8")
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                comment_match = re.match(r"^#\s*([A-Z][A-Z0-9_]+)\s*=", stripped)
                if comment_match:
                    defined.add(comment_match.group(1))
                continue
            if "=" in stripped:
                defined.add(stripped.split("=", 1)[0].strip())

    for rel in _COMPOSE_SOURCES:
        content = (_REPO_ROOT / rel).read_text(encoding="utf-8")
        for match in re.finditer(r"(?:^|\s|-\s)([A-Z][A-Z0-9_]+)(?:=|:)", content, re.M):
            defined.add(match.group(1))
        for match in re.finditer(r"\$\{([A-Z][A-Z0-9_]+)", content):
            defined.add(match.group(1))

    return defined


def _collect_inline_path_candidates(text: str) -> list[str]:
    """Extract inline-backticked tokens outside code fences that look like repo paths."""
    prose = _strip_fenced_blocks(text)
    candidates: list[str] = []
    for span in _INLINE_BACKTICK_RE.findall(prose):
        for token in span.split():
            if token.startswith(("http://", "https://", "/")):
                continue
            starts_repo_dir = "/" in token and token.split("/", 1)[0] in _TOP_LEVEL_DIRS
            has_code_ext = token.endswith(_PATH_EXTENSIONS)
            if starts_repo_dir or has_code_ext:
                candidates.append(token)
    return candidates


def _git_ls_files() -> set[str] | None:
    """Return the set of git-tracked paths, or None if git/.git is unavailable."""
    if not (_REPO_ROOT / ".git").exists():
        return None
    try:
        res = subprocess.run(
            ["git", "ls-files"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return set(res.stdout.splitlines())


def _extract_honest_limits_section(readme_text: str) -> str:
    """Return text from the Honest limits heading up to the next section."""
    marker = "### Honest limits"
    start = readme_text.find(marker)
    if start == -1:
        return ""
    rest = readme_text[start + len(marker) :]
    next_heading = re.search(r"(?m)^#{2,3}\s+", rest)
    if next_heading:
        return rest[: next_heading.start()]
    return rest


class TestDocsContract(unittest.TestCase):
    """Contract checks for README.md and assets/architecture/diagrams.md."""

    @classmethod
    def setUpClass(cls) -> None:
        if not _README_PATH.is_file():
            raise FileNotFoundError(f"Missing required file: {_README_PATH}")
        if not _DIAGRAMS_PATH.is_file():
            raise FileNotFoundError(f"Missing required file: {_DIAGRAMS_PATH}")

        cls.readme = _README_PATH.read_text(encoding="utf-8")
        cls.diagrams = _DIAGRAMS_PATH.read_text(encoding="utf-8")

    def test_01_relative_markdown_links_exist(self) -> None:
        """All relative Markdown link targets in README and diagrams must exist on disk."""
        for label, content in (
            ("README.md", self.readme),
            ("assets/architecture/diagrams.md", self.diagrams),
        ):
            prose = _strip_fenced_blocks(content)
            for raw_target in _LINK_RE.findall(prose):
                target = raw_target.strip()
                if target.startswith(("http://", "https://", "#")):
                    continue
                rel_path = target.split("#", 1)[0]
                self.assertTrue(
                    bool(rel_path) and (_REPO_ROOT / rel_path).exists(),
                    f"Broken relative link in {label}: {raw_target!r}",
                )

    def test_02_inline_backticked_repo_paths_exist_on_disk(self) -> None:
        """Inline-backticked repo paths exist on disk (modulo documented runtime exemptions)."""
        for label, content in (
            ("README.md", self.readme),
            ("assets/architecture/diagrams.md", self.diagrams),
        ):
            for candidate in _collect_inline_path_candidates(content):
                if candidate in _RUNTIME_FILE_EXEMPTIONS:
                    continue
                self.assertTrue(
                    (_REPO_ROOT / candidate.rstrip("/")).exists(),
                    f"Missing repo path in {label}: {candidate!r}",
                )

    def test_03_inline_backticked_repo_paths_tracked_in_git(self) -> None:
        """Inline-backticked repo paths exist in git ls-files when git is available."""
        tracked = _git_ls_files()
        if tracked is None:
            self.skipTest("git or .git directory unavailable -- skipping git ls-files check")

        for label, content in (
            ("README.md", self.readme),
            ("assets/architecture/diagrams.md", self.diagrams),
        ):
            for candidate in _collect_inline_path_candidates(content):
                if candidate in _RUNTIME_FILE_EXEMPTIONS:
                    continue
                if candidate.endswith("/"):
                    self.assertTrue(
                        any(p.startswith(candidate) for p in tracked),
                        f"Directory {candidate!r} in {label} has no git-tracked files",
                    )
                else:
                    self.assertIn(
                        candidate,
                        tracked,
                        f"Untracked path {candidate!r} cited in {label}",
                    )

    def test_04_inline_backticked_env_vars_are_defined(self) -> None:
        """Inline-backticked ALL_CAPS env vars must exist in env templates or compose files."""
        defined = _collect_defined_env_vars() | _ENV_EXEMPTIONS
        for label, content in (
            ("README.md", self.readme),
            ("assets/architecture/diagrams.md", self.diagrams),
        ):
            prose = _strip_fenced_blocks(content)
            for span in _INLINE_BACKTICK_RE.findall(prose):
                for match in _CAPS_ENV_RE.findall(span):
                    self.assertIn(
                        match,
                        defined,
                        f"Undefined env var {match!r} in {label} span {span!r}",
                    )

    def test_05_mermaid_parity_and_balanced_fences(self) -> None:
        """Both files have balanced fences and README reproduces the 4 diagrams verbatim."""
        diag_balanced, diag_blocks = _extract_mermaid_blocks(self.diagrams)
        readme_balanced, readme_blocks = _extract_mermaid_blocks(self.readme)

        self.assertTrue(diag_balanced, "Unbalanced fenced block in assets/architecture/diagrams.md")
        self.assertTrue(readme_balanced, "Unbalanced fenced block in README.md")
        self.assertEqual(len(diag_blocks), 4, "Expected 4 Mermaid blocks in diagrams.md")
        self.assertEqual(len(readme_blocks), 4, "Expected 4 Mermaid blocks in README.md")
        self.assertEqual(readme_blocks, diag_blocks)

    def test_06_banned_terms_and_gmail_read_only_guard(self) -> None:
        """Neither doc contains banned placeholders/hype, and README never pairs Gmail + read-only."""
        for label, content in (
            ("README.md", self.readme),
            ("assets/architecture/diagrams.md", self.diagrams),
        ):
            for term in (*_BANNED_PLACEHOLDERS, *_BANNED_HYPE):
                self.assertIsNone(
                    re.search(re.escape(term), content, re.IGNORECASE),
                    f"Forbidden term {term!r} found in {label}",
                )

        for idx, line in enumerate(self.readme.splitlines(), 1):
            has_gmail = re.search(r"gmail", line, re.IGNORECASE) is not None
            has_read_only = re.search(r"read-only", line, re.IGNORECASE) is not None
            self.assertFalse(
                has_gmail and has_read_only,
                f"README.md line {idx} combines 'Gmail' and 'read-only': {line!r}",
            )

    def test_07_honest_limits_keywords_present(self) -> None:
        """README Honest limits section covers every required disclosure keyword."""
        honest = _extract_honest_limits_section(self.readme)
        self.assertTrue(honest, "README.md is missing '### Honest limits' section")

        for kw in _HONEST_LIMIT_KEYWORDS:
            if kw == "CI":
                self.assertIsNotNone(
                    re.search(r"\bCI\b", honest),
                    "Honest limits must mention whole-word case-sensitive 'CI'",
                )
            else:
                self.assertIn(
                    kw,
                    honest,
                    f"Honest limits is missing required keyword {kw!r}",
                )

    def test_08_no_email_or_phone_leak(self) -> None:
        """README.md must not leak real or literal email addresses or +phone numbers."""
        email_match = _EMAIL_RE.search(self.readme)
        self.assertIsNone(
            email_match,
            f"Unexpected email pattern in README.md: {email_match.group(0) if email_match else ''!r}",
        )
        phone_match = _PHONE_RE.search(self.readme)
        self.assertIsNone(
            phone_match,
            f"Unexpected phone pattern in README.md: {phone_match.group(0) if phone_match else ''!r}",
        )

    def test_09_no_unqualified_three_digit_test_totals(self) -> None:
        """Any 3-digit test count in README.md must appear on a line with 'as of' or 'tag'."""
        for idx, line in enumerate(self.readme.splitlines(), 1):
            if _TEST_COUNT_RE.search(line):
                lower = line.lower()
                self.assertTrue(
                    "as of" in lower or "tag" in lower,
                    f"Unqualified 3-digit test count at README.md line {idx}: {line!r}",
                )


if __name__ == "__main__":
    unittest.main()
