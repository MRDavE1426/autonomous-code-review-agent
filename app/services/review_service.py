"""Orchestration layer between FastAPI and the LangGraph workflow."""

from __future__ import annotations

import difflib
import logging
import re
import threading
import uuid
from typing import Any, Dict, List, Optional

from app.config.settings import get_settings
from app.graph.routing import APPLY
from app.graph.state import (
    STATUS_APPROVED,
    STATUS_CHANGES_REQUESTED,
    STATUS_PENDING_APPROVAL,
    STATUS_REJECTED,
    TERMINAL_STATUSES,
    history_event,
    initial_state,
)
from app.graph.workflow import get_workflow

logger = logging.getLogger(__name__)
_decision_lock = threading.Lock()


class ReviewNotFound(Exception):
    pass


class DecisionConflict(Exception):
    """The review is not waiting for a decision (duplicate / stale request)."""


class UnauthorizedReviewer(Exception):
    pass


def _config(thread_id: str) -> Dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}}


def new_thread_id(owner: str, repo: str, number: int) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", f"{owner}-{repo}")
    return f"pr-{safe}-{number}-{uuid.uuid4().hex[:8]}"


def create_review(owner: str, repo: str, number: int, pr_url: str, **extra: Any) -> str:
    """Persist the initial graph state for a new thread and return its id."""
    thread_id = new_thread_id(owner, repo, number)
    state = initial_state(
        thread_id,
        pr_url,
        get_settings().max_review_iterations,
        owner=owner,
        repository=repo,
        pr_number=number,
        **extra,
    )
    get_workflow().update_state(_config(thread_id), state, as_node="__start__")
    logger.info("Review thread %s created for %s", thread_id, pr_url)
    return thread_id


def run_review(thread_id: str) -> None:
    """Run / resume the graph until it pauses or finishes (background-safe)."""
    try:
        get_workflow().invoke(None, _config(thread_id))
    except Exception:
        logger.exception("Workflow crashed for thread %s", thread_id)
        try:
            get_workflow().update_state(
                _config(thread_id),
                {
                    "review_status": "failed",
                    "error_message": "Internal workflow error (see server logs)",
                    "history": [history_event("workflow_crashed")],
                },
            )
        except Exception:
            logger.exception("Could not record crash for thread %s", thread_id)


def _snapshot(thread_id: str):
    snap = get_workflow().get_state(_config(thread_id))
    if not snap.values:
        raise ReviewNotFound(thread_id)
    return snap


def _diffs(values: Dict[str, Any]) -> Dict[str, str]:
    originals = values.get("code_contents", {})
    out: Dict[str, str] = {}
    for name, proposed in values.get("refactored_code", {}).items():
        out[name] = "".join(
            difflib.unified_diff(
                originals.get(name, "").splitlines(keepends=True),
                proposed.splitlines(keepends=True),
                fromfile=f"a/{name}",
                tofile=f"b/{name}",
            )
        )
    return out


def get_review(thread_id: str) -> Dict[str, Any]:
    snap = _snapshot(thread_id)
    v = snap.values
    status = v.get("review_status")
    awaiting = tuple(snap.next) == (APPLY,) and status == STATUS_PENDING_APPROVAL
    return {
        "thread_id": thread_id,
        "pr_url": v.get("pr_url"),
        "owner": v.get("owner"),
        "repository": v.get("repository"),
        "pr_number": v.get("pr_number"),
        "base_branch": v.get("base_branch"),
        "head_branch": v.get("head_branch"),
        "review_status": status,
        "awaiting_approval": awaiting,
        "next_nodes": list(snap.next),
        "iteration_count": v.get("iteration_count", 0),
        "max_iterations": v.get("max_iterations"),
        "is_approved": v.get("is_approved"),
        "reviewer": v.get("reviewer"),
        "reviewer_feedback": v.get("reviewer_feedback"),
        "changed_files": [f["filename"] for f in v.get("changed_files", [])],
        "lint_errors": v.get("lint_errors", {}),
        "original_code": v.get("code_contents", {}),
        "refactored_code": v.get("refactored_code", {}),
        "review_summary": v.get("review_summary", {}),
        "validation_results": v.get("validation_results", {}),
        "diffs": _diffs(v),
        "commit_results": v.get("commit_results", []),
        "error_message": v.get("error_message"),
        "history": v.get("history", []),
    }


def submit_decision(
    thread_id: str, approved: bool, feedback: Optional[str], reviewer: str
) -> Dict[str, Any]:
    """Record a reviewer decision on the paused thread.

    Returns a dict with the new status and whether the graph must be resumed.
    Raises ReviewNotFound / UnauthorizedReviewer / DecisionConflict.
    """
    allowed = get_settings().allowed_reviewers
    if allowed and reviewer not in allowed:
        raise UnauthorizedReviewer(f"Reviewer '{reviewer}' is not authorised")
    with _decision_lock:  # serialises duplicate / concurrent decisions
        snap = _snapshot(thread_id)
        v = snap.values
        if not (tuple(snap.next) == (APPLY,) and v.get("review_status") == STATUS_PENDING_APPROVAL):
            raise DecisionConflict(
                f"Review is not awaiting a decision (status: {v.get('review_status')})"
            )
        graph = get_workflow()
        if approved:
            update = {
                "is_approved": True,
                "reviewer": reviewer,
                "reviewer_feedback": feedback,
                "review_status": STATUS_APPROVED,
                "history": [
                    history_event(
                        "approved",
                        reviewer=reviewer,
                        feedback=feedback,
                        iteration=v.get("iteration_count", 0),
                    )
                ],
            }
            resume = True
        else:
            iteration = v.get("iteration_count", 0) + 1
            exhausted = iteration >= v.get("max_iterations", get_settings().max_review_iterations)
            update = {
                "is_approved": False,
                "reviewer": reviewer,
                "reviewer_feedback": feedback,
                "iteration_count": iteration,
                "review_status": STATUS_REJECTED if exhausted else STATUS_CHANGES_REQUESTED,
                "history": [
                    history_event(
                        "rejected",
                        reviewer=reviewer,
                        feedback=feedback,
                        iteration=iteration,
                        rejected_proposal=dict(v.get("refactored_code", {})),
                    )
                ],
            }
            resume = not exhausted
        graph.update_state(_config(thread_id), update, as_node="approval_gate_node")
        return {
            "status": update["review_status"],
            "resume": resume,
            "iteration_count": update.get("iteration_count", v.get("iteration_count", 0)),
        }


def is_terminal(status: Optional[str]) -> bool:
    return status in TERMINAL_STATUSES
