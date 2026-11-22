"""Review inspection and human approval endpoints."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import hmac
from dataclasses import dataclass

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Security, status
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, model_validator

from app.services.review_service import (
    DecisionConflict,
    DraftNotApprovable,
    ReviewNotFound,
    StaleDraft,
    UnauthorizedReviewer,
    get_review,
    run_review,
    submit_decision,
)

from app.config.settings import get_settings

logger = logging.getLogger(__name__)
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


@dataclass(frozen=True)
class Identity:
    """Who is calling. ``verified`` is True only when an API key was checked."""

    name: str
    verified: bool


def resolve_identity(key: Optional[str] = Security(_api_key_header)) -> Identity:
    """Authenticate the caller from X-API-Key.

    * REVIEW_API_KEYS (``alice:key,bob:key``): each key maps to one person.
    * REVIEW_API_TOKEN: one shared key; proves possession of the key only, the actor is
      recorded as ``shared-api-token``.
    * Neither configured: open development mode (anonymous); REQUIRE_AUTH=true forbids it
      at startup.
    """
    settings = get_settings()
    if not settings.auth_configured():
        return Identity("anonymous", False)
    if key:
        presented = key.encode()
        match: Optional[str] = None
        for name, secret in settings.review_api_keys.items():  # no early exit: constant work
            if hmac.compare_digest(presented, secret.encode()):
                match = name
        if match:
            return Identity(match, True)
        if settings.review_api_token and hmac.compare_digest(
            presented, settings.review_api_token.encode()
        ):
            return Identity("shared-api-token", True)
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing or invalid X-API-Key")


# Kept for backwards compatibility with earlier code/tests.
def require_api_key(identity: Identity = Depends(resolve_identity)) -> None:
    return None


router = APIRouter(prefix="/api/reviews", tags=["reviews"])


DEFAULT_REJECTION_FEEDBACK = (
    "The reviewer rejected the proposal without comments. Produce a different, improved "
    "refactor that still fixes every lint issue and preserves the original behaviour."
)


class ApprovalRequest(BaseModel):
    """Decision body exactly as in the project brief: ``approved`` + optional ``feedback``.

    The reviewer identity is NOT taken from this body; it comes from the authenticated
    request. ``reviewer`` is accepted only as an unverified display label (it is recorded
    as ``claimed_reviewer`` in the audit trail and never used for authorisation).
    ``draft_revision`` (from GET) optionally binds the decision to the inspected draft.
    """

    approved: bool
    feedback: Optional[str] = Field(default=None, max_length=4000)
    reviewer: Optional[str] = Field(
        default=None, max_length=100, description="Unverified label only; identity comes from auth"
    )
    draft_revision: Optional[str] = Field(
        default=None,
        max_length=64,
        description="draft_revision from GET; the decision is refused if the draft changed",
    )

    @model_validator(mode="after")
    def _normalise(self) -> "ApprovalRequest":
        if self.feedback is not None:
            self.feedback = self.feedback.strip() or None
        if self.reviewer is not None:
            self.reviewer = self.reviewer.strip() or None
        if not self.approved and not self.feedback:
            self.feedback = DEFAULT_REJECTION_FEEDBACK
        return self

    model_config = {
        "json_schema_extra": {
            "examples": [
                {"approved": True},
                {"approved": False, "feedback": "Use list comprehensions instead of loops"},
            ]
        }
    }


class ApprovalResponse(BaseModel):
    thread_id: str
    status: str
    message: str
    iteration_count: int
    reviewer: Optional[str] = None


class ReviewResponse(BaseModel):
    thread_id: str
    pr_url: Optional[str] = None
    owner: Optional[str] = None
    repository: Optional[str] = None
    pr_number: Optional[int] = None
    base_branch: Optional[str] = None
    head_branch: Optional[str] = None
    review_status: Optional[str] = None
    awaiting_approval: bool
    next_nodes: List[str]
    iteration_count: int
    max_iterations: Optional[int] = None
    is_approved: Optional[bool] = None
    reviewer: Optional[str] = None
    reviewer_feedback: Optional[str] = None
    changed_files: List[str]
    lint_errors: Dict[str, List[str]]
    lint_results: Dict[str, Dict[str, Any]] = {}
    original_code: Dict[str, str]
    refactored_code: Dict[str, str]
    review_summary: Dict[str, str]
    validation_results: Dict[str, Dict[str, Any]]
    diffs: Dict[str, str]
    commit_results: List[Dict[str, Any]]
    error_message: Optional[str] = None
    history: List[Dict[str, Any]]
    head_sha: Optional[str] = None
    draft_revision: str = ""
    approvable: bool = False
    approval_blockers: List[str] = []
    source_coverage: Dict[str, Any] = {}
    operation_id: Optional[str] = None


@router.get("/{thread_id}", response_model=ReviewResponse, summary="Get review state")
def read_review(thread_id: str, identity: Identity = Depends(resolve_identity)) -> Dict[str, Any]:
    try:
        return get_review(thread_id)
    except ReviewNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Review thread '{thread_id}' not found")


@router.post(
    "/{thread_id}/approve",
    response_model=ApprovalResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Approve or reject the proposed refactor and resume the thread",
)
def decide_review(
    thread_id: str,
    decision: ApprovalRequest,
    background_tasks: BackgroundTasks,
    identity: Identity = Depends(resolve_identity),
) -> ApprovalResponse:
    settings = get_settings()
    if settings.allowed_reviewers and (
        not identity.verified or identity.name not in settings.allowed_reviewers
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, f"Reviewer '{identity.name}' is not authorised"
        )
    actor = identity.name
    claimed = decision.reviewer
    if not identity.verified and claimed:
        actor = claimed  # open development mode only: label, not an identity
    try:
        outcome = submit_decision(
            thread_id,
            decision.approved,
            decision.feedback,
            actor,
            claimed_reviewer=claimed,
            draft_revision=decision.draft_revision,
        )
    except ReviewNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Review thread '{thread_id}' not found")
    except UnauthorizedReviewer as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc))
    except (DraftNotApprovable, StaleDraft, DecisionConflict) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc))

    if outcome["resume"]:
        background_tasks.add_task(run_review, thread_id)
    if decision.approved:
        message = "Approved: resuming workflow to commit changes"
    elif outcome["resume"]:
        message = "Feedback saved: regenerating the refactoring proposal"
    else:
        message = "Rejected: maximum review iterations reached, review closed"
    return ApprovalResponse(
        thread_id=thread_id,
        status=outcome["status"],
        message=message,
        iteration_count=outcome["iteration_count"],
        reviewer=actor,
    )
