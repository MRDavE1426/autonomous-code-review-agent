"""Review inspection and human approval endpoints."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import hmac

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Security, status
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, field_validator, model_validator

from app.services.review_service import (
    DecisionConflict,
    ReviewNotFound,
    UnauthorizedReviewer,
    get_review,
    run_review,
    submit_decision,
)

from app.config.settings import get_settings

logger = logging.getLogger(__name__)
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(key: Optional[str] = Security(_api_key_header)) -> None:
    """If REVIEW_API_TOKEN is configured, every review endpoint requires it."""
    expected = get_settings().review_api_token
    if not expected:
        return
    if not key or not hmac.compare_digest(key.encode(), expected.encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing or invalid X-API-Key")


router = APIRouter(prefix="/api/reviews", tags=["reviews"], dependencies=[Depends(require_api_key)])


DEFAULT_REJECTION_FEEDBACK = (
    "The reviewer rejected the proposal without comments. Produce a different, improved "
    "refactor that still fixes every lint issue and preserves the original behaviour."
)


class ApprovalRequest(BaseModel):
    approved: bool
    feedback: Optional[str] = Field(default=None, max_length=4000)
    reviewer: str = Field(min_length=1, max_length=100)

    @field_validator("reviewer")
    @classmethod
    def _reviewer_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("reviewer must not be blank")
        return value.strip()

    @model_validator(mode="after")
    def _rejection_needs_feedback(self) -> "ApprovalRequest":
        if self.feedback is not None:
            self.feedback = self.feedback.strip() or None
        if not self.approved and not self.feedback:
            self.feedback = DEFAULT_REJECTION_FEEDBACK
        return self

    model_config = {
        "json_schema_extra": {
            "examples": [
                {"approved": True, "feedback": None, "reviewer": "reviewer_name"},
                {
                    "approved": False,
                    "feedback": "Use list comprehensions instead of loops",
                    "reviewer": "reviewer_name",
                },
            ]
        }
    }


class ApprovalResponse(BaseModel):
    thread_id: str
    status: str
    message: str
    iteration_count: int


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


@router.get("/{thread_id}", response_model=ReviewResponse, summary="Get review state")
def read_review(thread_id: str) -> Dict[str, Any]:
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
    thread_id: str, decision: ApprovalRequest, background_tasks: BackgroundTasks
) -> ApprovalResponse:
    try:
        outcome = submit_decision(
            thread_id, decision.approved, decision.feedback, decision.reviewer
        )
    except ReviewNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Review thread '{thread_id}' not found")
    except UnauthorizedReviewer as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc))
    except DecisionConflict as exc:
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
    )
