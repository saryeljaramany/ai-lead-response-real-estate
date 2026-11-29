"""
routers/intake.py

HTTP routing layer for inbound-email evaluation and lead extraction.

This file contains zero business logic. Its sole responsibility is to:
    1. Validate and bound incoming inbound-email JSON payloads.
    2. Delegate rule evaluation to services/email_intake_service.py.
    3. Return the EvaluationResult decision or map unexpected errors to HTTP.

Endpoint summary:
    POST /intake/email/evaluate  -- Evaluate an inbound email for lead intake.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator

from models import LeadInput
from services.email_intake_service import evaluate_email


router = APIRouter(prefix="/intake", tags=["Intake"])

_MAX_HEADERS = 300
_MAX_HEADER_KEY_LEN = 200
_MAX_HEADER_VAL_LEN = 20000


# ===========================================================================
# REQUEST & RESPONSE MODELS
# ===========================================================================

class EmailEvaluationRequest(BaseModel):
    """Bounded HTTP request payload for POST /intake/email/evaluate."""

    message_id: str | None = Field(None, max_length=998)
    from_address: str | None = Field(None, max_length=320)
    from_name: str | None = Field(None, max_length=500)
    subject: str | None = Field(None, max_length=2000)
    text: str | None = Field(None, max_length=200000)
    headers: dict[str, str | list[str]] = Field(default_factory=dict)

    @field_validator("headers")
    @classmethod
    def validate_headers_bounds(
        cls, value: dict[str, str | list[str]]
    ) -> dict[str, str | list[str]]:
        """Enforce safe upper bounds on header count, key lengths, and value lengths."""
        if len(value) > _MAX_HEADERS:
            raise ValueError(f"headers must contain at most {_MAX_HEADERS} entries.")
        for key, val in value.items():
            if len(key) > _MAX_HEADER_KEY_LEN:
                raise ValueError(
                    f"header name must not exceed {_MAX_HEADER_KEY_LEN} characters."
                )
            if isinstance(val, str):
                if len(val) > _MAX_HEADER_VAL_LEN:
                    raise ValueError(
                        f"header value must not exceed {_MAX_HEADER_VAL_LEN} characters."
                    )
            else:
                for item in val:
                    if len(item) > _MAX_HEADER_VAL_LEN:
                        raise ValueError(
                            f"header value must not exceed {_MAX_HEADER_VAL_LEN} characters."
                        )
        return value


class EmailEvaluationResponse(BaseModel):
    """HTTP response body returned by POST /intake/email/evaluate."""

    decision: Literal["accept", "ignore"]
    reason: str
    lead_id: str | None
    lead: LeadInput | None


# ===========================================================================
# ENDPOINT -- Evaluate Inbound Email
# ===========================================================================

@router.post(
    "/email/evaluate",
    response_model=EmailEvaluationResponse,
    summary="Evaluate an inbound email for lead intake",
    responses={
        200: {
            "description": (
                "Evaluation complete. Check ``decision`` ('accept' or 'ignore') "
                "and ``reason``; ``lead`` and ``lead_id`` are populated on accept."
            ),
        },
        422: {
            "description": (
                "Request validation failed (e.g. oversized text, too many headers, "
                "or invalid field type)."
            ),
        },
        500: {
            "description": "Unexpected internal error while evaluating the email.",
        },
    },
)
def evaluate_email_endpoint(payload: EmailEvaluationRequest) -> EmailEvaluationResponse:
    """Evaluate one inbound email against reply-loop and authentication guards.

    **Receives:**
    An `EmailEvaluationRequest` JSON body containing optional inbound-email
    metadata (`message_id`, `from_address`, `from_name`, `subject`, `text`,
    `headers`).

    **Returns:**
    An `EmailEvaluationResponse` with:
    - `decision` (`"accept"` or `"ignore"`)
    - `reason` (rule outcome code)
    - `lead_id` (deterministic UUID5 on accept, else `null`)
    - `lead` (`LeadInput` object on accept, else `null`)

    **Errors:**
    - `422 Unprocessable Entity` -- payload bounds or types failed validation.
    - `500 Internal Server Error` -- unexpected server error (fixed message).

    **Privacy:**
    Nothing from the email is logged or echoed except the sanitised `LeadInput`
    constructed when `decision == "accept"`.
    """
    try:
        result = evaluate_email(
            message_id=payload.message_id,
            from_address=payload.from_address,
            from_name=payload.from_name,
            subject=payload.subject,
            text=payload.text,
            headers=payload.headers,
        )
        return EmailEvaluationResponse(
            decision=result.decision,
            reason=result.reason,
            lead_id=result.lead_id,
            lead=result.lead,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="Unexpected error while evaluating the email.",
        ) from exc
