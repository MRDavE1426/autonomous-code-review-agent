"""Typed LangGraph state for one code-review session (one thread)."""

from __future__ import annotations

import operator
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, Optional, TypedDict


class ReviewState(TypedDict, total=False):
    # ---- mandatory fields from the project brief
    pr_url: str
    code_contents: Dict[str, str]  # filename -> ORIGINAL source (never overwritten)
    lint_errors: Dict[str, List[str]]  # filename -> lint messages for the original
    lint_results: Dict[str, Dict[str, Any]]  # filename -> full tool result (stdout/stderr/...)
    refactored_code: Dict[str, str]  # filename -> latest proposed source
    is_approved: Optional[bool]  # None = undecided
    reviewer_feedback: Optional[str]
    history: Annotated[List[Dict[str, Any]], operator.add]  # append-only log

    # ---- additional fields
    thread_id: str
    owner: str
    repository: str
    head_repository: str  # "owner/repo" holding the head branch (may be a fork)
    pr_number: int
    base_branch: str
    head_branch: str
    head_sha: str
    changed_files: List[Dict[str, Any]]  # filename/status/additions/deletions/patch/sha
    review_status: str
    review_summary: Dict[str, str]  # filename -> explanation of the changes
    validation_results: Dict[str, Dict[str, Any]]
    error_message: Optional[str]
    commit_results: List[Dict[str, Any]]
    iteration_count: int  # number of rejections so far
    max_iterations: int
    reviewer: Optional[str]  # server-verified actor (never a client-supplied name)
    source_coverage: Dict[str, Any]  # fetched / unreadable / skipped files, complete flag
    operation_id: str  # idempotency key of the write-back


# review_status values
STATUS_QUEUED = "queued"
STATUS_FETCHING = "fetching"
STATUS_LINTING = "linting"
STATUS_REFACTORING = "refactoring"
STATUS_VALIDATING = "validating"
STATUS_PENDING_APPROVAL = "pending_approval"
STATUS_APPROVED = "approved"
STATUS_CHANGES_REQUESTED = "changes_requested"
STATUS_COMPLETED = "completed"
STATUS_NO_CHANGES = "no_changes"
STATUS_REJECTED = "rejected"
STATUS_FAILED = "failed"
STATUS_SUPERSEDED = "superseded"

TERMINAL_STATUSES = {
    STATUS_COMPLETED,
    STATUS_NO_CHANGES,
    STATUS_REJECTED,
    STATUS_FAILED,
    STATUS_SUPERSEDED,
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def history_event(event: str, **details: Any) -> Dict[str, Any]:
    """Build a chronological history record."""
    return {"timestamp": utc_now(), "event": event, **details}


def initial_state(thread_id: str, pr_url: str, max_iterations: int, **extra: Any) -> ReviewState:
    state: ReviewState = {
        "thread_id": thread_id,
        "pr_url": pr_url,
        "code_contents": {},
        "lint_errors": {},
        "lint_results": {},
        "refactored_code": {},
        "is_approved": None,
        "reviewer_feedback": None,
        "history": [history_event("review_created", pr_url=pr_url)],
        "changed_files": [],
        "review_status": STATUS_QUEUED,
        "review_summary": {},
        "validation_results": {},
        "error_message": None,
        "commit_results": [],
        "iteration_count": 0,
        "max_iterations": max_iterations,
        "reviewer": None,
        "source_coverage": {},
    }
    state.update(extra)  # type: ignore[typeddict-item]
    return state
