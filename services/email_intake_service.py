"""
services/email_intake_service.py

Pure, offline inbound-email gatekeeper and lead-extraction service.

Applies strict, fail-closed loop and authentication guards before turning
an inbound email into a LeadInput ready for POST /leads/process. Reads
GMAIL_SENDER_EMAIL (and DEFAULT_COUNTRY_CODE via services.phone_service) at
call time and performs zero network I/O. Raw-line header values
("Header-Name: value") from n8n's unsimplified Gmail trigger are normalised
before rule checks.

IMPORTANT NOTES:
- A phone number extracted from an email body may belong to someone other
  than the sender (SMS is dry-run in this project; add a source guard before
  ever enabling live SMS).
- These ordered rules are the contract with the n8n email intake workflow.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
from typing import Literal
import uuid

import phonenumbers
from pydantic import EmailStr, TypeAdapter, ValidationError

from models import LeadInput
from services import phone_service


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Changing this namespace would break idempotency across email retries.
_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "urn:lead-response:email-intake")

# Per-sender inbound email rate cap shared with the HTTP intake router.
SENDER_CAP = 3
SENDER_CAP_WINDOW_HOURS = 24

_EMAIL_ADAPTER = TypeAdapter(EmailStr)

_AUTO_PRECEDENCE = frozenset({"bulk", "list", "junk", "auto_reply"})
_BULK_LIST_HEADERS = ("list-id", "list-unsubscribe", "list-post")
_NO_REPLY_LOCALS = frozenset(
    {
        "noreply",
        "no-reply",
        "no_reply",
        "donotreply",
        "do-not-reply",
        "mailer-daemon",
        "postmaster",
    }
)

_AUTH_PREFIX_RE = re.compile(r"^mx\.google\.com\s*;", re.IGNORECASE)
_AUTH_HOST_RE = re.compile(r"(?:^|\s)mx\.google\.com\s*;", re.IGNORECASE)
_DMARC_PASS_RE = re.compile(r"\bdmarc=pass\b", re.IGNORECASE)
_NAME_SPLIT_RE = re.compile(r"[._\-+0-9]+")


# ---------------------------------------------------------------------------
# Output contract
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EvaluationResult:
    """Structured gatekeeper result for one evaluated inbound email."""

    decision: Literal["accept", "ignore"]
    reason: str
    lead_id: str | None
    lead: LeadInput | None


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _ignore(reason: str) -> EvaluationResult:
    """Build an ignore EvaluationResult with no lead payload or id."""
    return EvaluationResult(
        decision="ignore",
        reason=reason,
        lead_id=None,
        lead=None,
    )


def _strip_header_name(name: str, value: str) -> str:
    """Normalise an n8n raw header line by stripping its own leading 'Name:' prefix once."""
    if not name:
        return value
    stripped = value.lstrip()
    prefix_len = len(name)
    if stripped[:prefix_len].lower() != name.lower():
        return value
    rest = stripped[prefix_len:].lstrip(" \t")
    if rest.startswith(":"):
        return rest[1:].strip()
    return value


def _normalize_headers(headers: object) -> dict[str, list[str]]:
    """Lower-case header names, strip raw-line prefixes, and keep str/list[str] values."""
    if not isinstance(headers, dict):
        return {}

    normalized: dict[str, list[str]] = {}
    for raw_key, raw_val in headers.items():
        if not isinstance(raw_key, str):
            continue
        key = raw_key.lower()
        if isinstance(raw_val, str):
            normalized.setdefault(key, []).append(_strip_header_name(key, raw_val))
        elif isinstance(raw_val, list) and all(isinstance(item, str) for item in raw_val):
            normalized.setdefault(key, []).extend(
                _strip_header_name(key, item) for item in raw_val
            )
    return normalized


def _clean_single_line(raw: str, max_len: int) -> str:
    """Collapse whitespace/newlines to a single space, strip control chars, and cap."""
    collapsed = re.sub(r"\s+", " ", raw)
    no_ctrl = "".join(ch for ch in collapsed if ord(ch) >= 32 and ord(ch) != 127)
    return " ".join(no_ctrl.split())[:max_len].strip()


def _strip_one_angle_pair(raw: str) -> str:
    """Strip whitespace and remove at most one outer '<...>' angle bracket pair."""
    stripped = raw.strip()
    if len(stripped) >= 2 and stripped.startswith("<") and stripped.endswith(">"):
        return stripped[1:-1].strip()
    return stripped


def _derive_name(from_name: object, sender: str) -> str:
    """Derive a clean contact name from from_name or fallback to sender local part."""
    if isinstance(from_name, str):
        cleaned = _clean_single_line(from_name, 200)
        if cleaned:
            return cleaned

    local_raw = sender.rsplit("@", 1)[0]
    tokens = [tok for tok in _NAME_SPLIT_RE.split(local_raw) if tok]
    if tokens:
        joined = " ".join(tok.title() for tok in tokens)[:200].strip()
        if joined:
            return joined
    return "Email Sender"


def _extract_first_phone(body_text: str) -> str | None:
    """Search up to the first 20000 chars of unquoted body text for a valid phone."""
    search_text = body_text[:20000]
    region = phone_service._default_region()
    matcher = phonenumbers.PhoneNumberMatcher(
        search_text,
        region,
        leniency=phonenumbers.Leniency.VALID,
    )
    first_match = next(iter(matcher), None)
    if first_match is None:
        return None
    return phonenumbers.format_number(
        first_match.number,
        phonenumbers.PhoneNumberFormat.E164,
    )


def _evaluate_email_impl(
    *,
    message_id: object,
    from_address: object,
    from_name: object,
    subject: object,
    text: object,
    headers: object,
) -> EvaluationResult:
    """Execute the ordered inbound-email gatekeeper rules."""
    # Rule 1: mailbox configured
    mailbox_raw = os.getenv("GMAIL_SENDER_EMAIL")
    if not isinstance(mailbox_raw, str) or not mailbox_raw.strip():
        return _ignore("mailbox_not_configured")
    mailbox = mailbox_raw.strip().lower()

    # Rule 2: valid sender
    if not isinstance(from_address, str):
        return _ignore("invalid_sender")
    stripped_from = from_address.strip()
    if not stripped_from:
        return _ignore("invalid_sender")
    try:
        validated = _EMAIL_ADAPTER.validate_python(stripped_from)
    except ValidationError:
        return _ignore("invalid_sender")
    sender = str(validated).strip().lower()

    # Rule 3: self-sent check
    if sender == mailbox:
        return _ignore("self_sent")

    norm_headers = _normalize_headers(headers)

    # Rule 4: auto-submitted / precedence / auto-reply headers
    auto_submitted = norm_headers.get("auto-submitted")
    if auto_submitted is not None:
        if not auto_submitted or any(val.strip().lower() != "no" for val in auto_submitted):
            return _ignore("auto_submitted")

    precedence = norm_headers.get("precedence")
    if precedence is not None and any(
        val.strip().lower() in _AUTO_PRECEDENCE for val in precedence
    ):
        return _ignore("auto_submitted")

    if any(
        key.startswith("x-autoreply") or key.startswith("x-autorespond")
        for key in norm_headers
    ):
        return _ignore("auto_submitted")

    # Rule 5: bulk or mailing-list headers
    if any(header_name in norm_headers for header_name in _BULK_LIST_HEADERS):
        return _ignore("bulk_or_list")

    # Rule 6: bounce indicators
    if any(val.strip() == "<>" for val in norm_headers.get("return-path", ())):
        return _ignore("bounce")
    if any(
        "multipart/report" in val.lower() or "delivery-status" in val.lower()
        for val in norm_headers.get("content-type", ())
    ):
        return _ignore("bounce")

    # Rule 7: no-reply or bounce sender local-part
    local_base = sender.rsplit("@", 1)[0].split("+", 1)[0]
    if local_base in _NO_REPLY_LOCALS or local_base.startswith("bounce"):
        return _ignore("no_reply_sender")

    # Rule 8: reply thread headers
    for thread_header in ("in-reply-to", "references"):
        if any(val.strip() for val in norm_headers.get(thread_header, ())):
            return _ignore("reply_thread")

    # Rule 9: Google MX Authentication-Results + DMARC check
    auth_vals = norm_headers.get("authentication-results")
    if auth_vals is None or len(auth_vals) != 1:
        return _ignore("auth_failed")
    auth_str = auth_vals[0].strip()
    if not _AUTH_PREFIX_RE.match(auth_str):
        return _ignore("auth_failed")
    if not _DMARC_PASS_RE.search(auth_str):
        return _ignore("auth_failed")
    if len(_AUTH_HOST_RE.findall(auth_str)) != 1:
        return _ignore("auth_failed")

    # Rule 10: message_id required
    if not isinstance(message_id, str):
        return _ignore("no_message_id")
    normalised_message_id = _strip_one_angle_pair(message_id)
    if not normalised_message_id:
        return _ignore("no_message_id")

    # Rule 11: non-empty unquoted body required
    if not isinstance(text, str):
        return _ignore("empty_body")
    unquoted_lines = [
        line for line in text.splitlines()
        if not line.strip().startswith(">")
    ]
    clean_body = "\n".join(unquoted_lines).strip()
    if not clean_body:
        return _ignore("empty_body")

    # Accept: construct deterministic lead_id and LeadInput
    lead_id = str(uuid.uuid5(_NAMESPACE, normalised_message_id))
    lead_name = _derive_name(from_name, sender)

    clean_subject = _clean_single_line(subject, 300) if isinstance(subject, str) else ""
    if clean_subject:
        raw_message = f"Subject: {clean_subject}\n\n{clean_body}"
    else:
        raw_message = clean_body
    lead_message = raw_message[:5000]

    extracted_phone = _extract_first_phone(clean_body)

    try:
        lead = LeadInput(
            name=lead_name,
            email=sender,
            phone=extracted_phone,
            message=lead_message,
            property_type=None,
            preferred_location=None,
            budget=None,
            timeline=None,
        )
    except ValidationError:
        return _ignore("invalid_lead")

    return EvaluationResult(
        decision="accept",
        reason="accepted",
        lead_id=lead_id,
        lead=lead,
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def evaluate_email(
    *,
    message_id: object = None,
    from_address: object = None,
    from_name: object = None,
    subject: object = None,
    text: object = None,
    headers: object = None,
) -> EvaluationResult:
    """Evaluate an inbound email and return an accept/ignore EvaluationResult.

    Never raises for any input type; unexpected internal errors return an
    ignore result with reason ``"internal_error"`` and no mail content.
    """
    try:
        return _evaluate_email_impl(
            message_id=message_id,
            from_address=from_address,
            from_name=from_name,
            subject=subject,
            text=text,
            headers=headers,
        )
    except Exception:
        return _ignore("internal_error")
