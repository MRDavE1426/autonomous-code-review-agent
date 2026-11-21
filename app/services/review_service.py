"""Orchestration layer between FastAPI and the LangGraph workflow."""

from __future__ import annotations

import difflib
import logging
import re
import sqlite3
import threading
import uuid
from typing import Any, Dict, List, Optional

from app.config.settings import get_settings
from app.graph.routing import APPLY, REFACTOR
from app.graph.state import (
    STATUS_APPROVED,
    STATUS_CHANGES_REQUESTED,
    STATUS_PENDING_APPROVAL,
    STATUS_REJECTED,
    STATUS_SUPERSEDED,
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


def _index_conn() -> sqlite3.Connection:
    """Short-lived connection to the same SQLite file for the PR -> thread index."""
    conn = sqlite3.connect(get_settings().database_path, timeout=10)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS review_threads (thread_id TEXT PRIMARY KEY, owner TEXT,"
        " repo TEXT, pr_number INTEGER, created_at TEXT)"
    )
    return conn


def _register_thread(thread_id: str, owner: str, repo: str, number: int) -> None:
    conn = _index_conn()
    try:
        with conn:
            conn.execute(
                "INSERT INTO review_threads VALUES (?, ?, ?, ?, datetime('now'))",
                (thread_id, owner, repo, number),
            )
    finally:
        conn.close()


def _older_threads(owner: str, repo: str, number: int, exclude: str) -> List[str]:
    conn = _index_conn()
    try:
        rows = conn.execute(
            "SELECT thread_id FROM review_threads WHERE owner=? AND repo=? AND pr_number=?"
            " AND thread_id != ?",
            (owner, repo, number, exclude),
        ).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


def supersede_older_reviews(owner: str, repo: str, number: int, new_thread_id: str) -> List[str]:
    """Close pending-approval threads of the same PR when a newer push arrives."""
    closed: List[str] = []
    for old_id in _older_threads(owner, repo, number, new_thread_id):
        with _decision_lock:
            snap = get_workflow().get_state(_config(old_id))
            v = snap.values
            pending = tuple(snap.next) == (APPLY,)
            if not (pending and v.get("review_status") == STATUS_PENDING_APPROVAL):
                continue
            get_workflow().update_state(
                _config(old_id),
                {
                    "is_approved": False,
                    "iteration_count": v.get("max_iterations", 3),
                    "review_status": STATUS_SUPERSEDED,
                    "history": [history_event("superseded", by_thread=new_thread_id)],
                },
                as_node="approval_gate_node",
            )
            closed.append(old_id)
            logger.info("Thread %s superseded by %s", old_id, new_thread_id)
    return closed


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
    _register_thread(thread_id, owner, repo, number)
    supersede_older_reviews(owner, repo, number, thread_id)
    logger.info("Review thread %s created for %s", thread_id, pr_url)
    return thread_id


def run_review(thread_id: str) -> None:
    """Run / resume the graph until it pauses or finishes (background-safe)."""
    try:
        graph = get_workflow()
        graph.invoke(None, _config(thread_id))
        snap = graph.get_state(_config(thread_id))
        status = snap.values.get("review_status")
        if tuple(snap.next) == (APPLY,) and status == STATUS_PENDING_APPROVAL:
            logger.info(
                "Thread %s HALTED at approval checkpoint (before apply_changes_node): "
                "status=%s iteration=%s files=%s",
                thread_id,
                status,
                snap.values.get("iteration_count", 0),
                sorted(snap.values.get("refactored_code", {})),
            )
        else:
            logger.info("Thread %s finished run: status=%s", thread_id, status)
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
        "lint_results": v.get("lint_results", {}),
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
            event = history_event(
                "rejected",
                reviewer=reviewer,
                feedback=feedback,
                iteration=iteration,
                rejected_proposal=dict(v.get("refactored_code", {})),
            )
            update = {
                "is_approved": False,
                "reviewer": reviewer,
                "reviewer_feedback": feedback,
                "iteration_count": iteration,
                "review_status": STATUS_REJECTED if exhausted else STATUS_CHANGES_REQUESTED,
                "history": [event],
            }
            resume = not exhausted
            if resume:
                _rollback_and_fork(graph, thread_id, v, update, event)
                return {
                    "status": update["review_status"],
                    "resume": True,
                    "iteration_count": iteration,
                }
        graph.update_state(_config(thread_id), update, as_node="approval_gate_node")
        return {
            "status": update["review_status"],
            "resume": resume,
            "iteration_count": update.get("iteration_count", v.get("iteration_count", 0)),
        }


def _find_rollback_point(graph, thread_id: str):
    """Newest checkpoint whose next node is propose_refactor_node (state before the draft)."""
    for snap in graph.get_state_history(_config(thread_id)):
        if tuple(snap.next) == (REFACTOR,):
            return snap
    return None


def _rollback_and_fork(
    graph, thread_id: str, current: Dict[str, Any], update: Dict[str, Any], event: Dict[str, Any]
) -> None:
    """Roll the thread back to the checkpoint before propose_refactor_node and fork from it.

    The fork keeps the full chronological history (events recorded after the rollback
    point plus the rejection) and carries the rejected proposal so the LLM can see it.
    Falls back to re-routing from the approval gate if no such checkpoint exists.
    """
    target = _find_rollback_point(graph, thread_id)
    if target is None:
        graph.update_state(_config(thread_id), update, as_node="approval_gate_node")
        return
    kept = len(target.values.get("history", []))
    missing = list(current.get("history", []))[kept:]
    event["rolled_back_to_checkpoint"] = target.config["configurable"]["checkpoint_id"]
    fork = {k: v for k, v in update.items() if k != "history"}
    fork["refactored_code"] = dict(current.get("refactored_code", {}))  # rejected draft
    fork["history"] = missing + [event]
    graph.update_state(target.config, fork, as_node="lint_code_node")
    logger.info(
        "Thread %s rolled back to checkpoint %s", thread_id, event["rolled_back_to_checkpoint"]
    )


def resume_interrupted_reviews(run: bool = True) -> List[str]:
    """Resume threads cut off by a restart/crash (graph mid-run, or approved but not applied).

    Threads waiting for a human decision are left alone. Assumes a single server process.
    """
    resumable: List[str] = []
    conn = _index_conn()
    try:
        thread_ids = [r[0] for r in conn.execute("SELECT thread_id FROM review_threads")]
    finally:
        conn.close()
    graph = get_workflow()
    for thread_id in thread_ids:
        try:
            snap = graph.get_state(_config(thread_id))
        except Exception:
            logger.exception("Could not read thread %s while recovering", thread_id)
            continue
        status = snap.values.get("review_status") if snap.values else None
        nxt = tuple(snap.next)
        if not nxt or status in TERMINAL_STATUSES:
            continue
        if nxt == (APPLY,) and status != STATUS_APPROVED:
            continue  # waiting for a human
        resumable.append(thread_id)
    for thread_id in resumable:
        logger.info("Resuming interrupted review thread %s", thread_id)
        if run:
            run_review(thread_id)
    return resumable


def is_terminal(status: Optional[str]) -> bool:
    return status in TERMINAL_STATUSES
