"""Orchestration layer between FastAPI and the LangGraph workflow."""

from __future__ import annotations

import difflib
import hashlib
import json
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
from app.services.refactor_service import approval_blockers

logger = logging.getLogger(__name__)
_decision_lock = threading.Lock()


class ReviewNotFound(Exception):
    pass


class DecisionConflict(Exception):
    """The review is not waiting for a decision (duplicate / stale request)."""


class UnauthorizedReviewer(Exception):
    pass


class DraftNotApprovable(DecisionConflict):
    """The draft failed validation (lint, structure, strict checks) and cannot be written."""


class StaleDraft(DecisionConflict):
    """The reviewer decided on a draft revision that is no longer the pending one."""


def _config(thread_id: str) -> Dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}}


def new_thread_id(owner: str, repo: str, number: int) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", f"{owner}-{repo}")
    return f"pr-{safe}-{number}-{uuid.uuid4().hex[:8]}"


def _index_conn() -> sqlite3.Connection:
    """Short-lived connection to the same SQLite file for the durable PR/thread indexes."""
    conn = sqlite3.connect(get_settings().database_path, timeout=10)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS review_threads (thread_id TEXT PRIMARY KEY, owner TEXT,"
        " repo TEXT, pr_number INTEGER, created_at TEXT, superseded_by TEXT)"
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(review_threads)")}
    if "superseded_by" not in columns:  # database created by an older version
        conn.execute("ALTER TABLE review_threads ADD COLUMN superseded_by TEXT")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS webhook_deliveries (delivery_id TEXT PRIMARY KEY,"
        " thread_id TEXT, received_at TEXT)"
    )
    return conn


def _register_thread(thread_id: str, owner: str, repo: str, number: int) -> None:
    conn = _index_conn()
    try:
        with conn:
            conn.execute(
                "INSERT INTO review_threads (thread_id, owner, repo, pr_number, created_at)"
                " VALUES (?, ?, ?, ?, datetime('now'))",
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


def _mark_superseded(old_ids: List[str], by_thread: str) -> None:
    """Durably record that newer delivery ``by_thread`` replaces these threads."""
    if not old_ids:
        return
    conn = _index_conn()
    try:
        with conn:
            conn.executemany(
                "UPDATE review_threads SET superseded_by=? WHERE thread_id=?"
                " AND superseded_by IS NULL",
                [(by_thread, old) for old in old_ids],
            )
    finally:
        conn.close()


def superseded_by(thread_id: str) -> Optional[str]:
    conn = _index_conn()
    try:
        row = conn.execute(
            "SELECT superseded_by FROM review_threads WHERE thread_id=?", (thread_id,)
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row and row[0] else None


def claim_delivery(delivery_id: str) -> bool:
    """Atomically claim a webhook delivery id; False if it was already received."""
    conn = _index_conn()
    try:
        with conn:
            conn.execute(
                "INSERT INTO webhook_deliveries (delivery_id, received_at)"
                " VALUES (?, datetime('now'))",
                (delivery_id,),
            )
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()


def delivery_thread(delivery_id: str) -> Optional[str]:
    conn = _index_conn()
    try:
        row = conn.execute(
            "SELECT thread_id FROM webhook_deliveries WHERE delivery_id=?", (delivery_id,)
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row and row[0] else None


def finish_delivery(delivery_id: str, thread_id: Optional[str]) -> None:
    """Attach the created thread to the claim (or release the claim if creation failed)."""
    conn = _index_conn()
    try:
        with conn:
            if thread_id:
                conn.execute(
                    "UPDATE webhook_deliveries SET thread_id=? WHERE delivery_id=?",
                    (thread_id, delivery_id),
                )
            else:
                conn.execute("DELETE FROM webhook_deliveries WHERE delivery_id=?", (delivery_id,))
    finally:
        conn.close()


def _close_as_superseded(thread_id: str, by_thread: str, idle_only: bool = False) -> bool:
    """Move a thread to ``superseded`` (no-op if already terminal).

    ``idle_only=True`` (used when a newer delivery arrives) touches only a thread parked at
    the approval gate: a thread that may be executing right now is left alone and closed by
    ``run_review`` itself once its run ends (the durable marker guarantees that).
    """
    with _decision_lock:
        graph = get_workflow()
        snap = graph.get_state(_config(thread_id))
        values = snap.values
        status = values.get("review_status")
        if not values or status in TERMINAL_STATUSES:
            return False
        if idle_only and not (status == STATUS_PENDING_APPROVAL and tuple(snap.next) == (APPLY,)):
            return False
        graph.update_state(
            _config(thread_id),
            {
                "is_approved": False,
                "iteration_count": values.get("max_iterations", 3),
                "review_status": STATUS_SUPERSEDED,
                "history": [history_event("superseded", by_thread=by_thread)],
            },
            as_node="approval_gate_node",
        )
        logger.info("Thread %s superseded by %s", thread_id, by_thread)
        return True


def supersede_older_reviews(owner: str, repo: str, number: int, new_thread_id: str) -> List[str]:
    """Supersede every older thread of the same PR.

    The marker is stored durably first, so an older run that is still executing (or only
    queued) is closed when it reaches its gate / starts, not just those already waiting.
    """
    older = _older_threads(owner, repo, number, new_thread_id)
    _mark_superseded(older, new_thread_id)
    return [old for old in older if _close_as_superseded(old, new_thread_id, idle_only=True)]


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
        newer = superseded_by(thread_id)
        if newer:  # a newer delivery replaced this thread before it (re)started
            _close_as_superseded(thread_id, newer)
            logger.info("Thread %s not run: superseded by %s", thread_id, newer)
            return
        graph.invoke(None, _config(thread_id))
        newer = superseded_by(thread_id)
        if newer:  # replaced while it was running: never leave it waiting for a human
            _close_as_superseded(thread_id, newer)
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


def compute_draft_revision(values: Dict[str, Any]) -> str:
    """Fingerprint of what the reviewer is shown: source revision + originals + draft."""
    payload = {
        "head_sha": values.get("head_sha"),
        "iteration": values.get("iteration_count", 0),
        "original": values.get("code_contents", {}),
        "proposed": values.get("refactored_code", {}),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def get_review(thread_id: str) -> Dict[str, Any]:
    snap = _snapshot(thread_id)
    v = snap.values
    status = v.get("review_status")
    awaiting = tuple(snap.next) == (APPLY,) and status == STATUS_PENDING_APPROVAL
    blockers = approval_blockers(
        v.get("code_contents", {}), v.get("refactored_code", {}), v.get("validation_results", {})
    )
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
        "head_sha": v.get("head_sha"),
        "draft_revision": compute_draft_revision(v),
        "approval_blockers": blockers,
        "approvable": awaiting and not blockers,
        "source_coverage": v.get("source_coverage", {}),
        "operation_id": v.get("operation_id"),
    }


def submit_decision(
    thread_id: str,
    approved: bool,
    feedback: Optional[str],
    reviewer: str,
    claimed_reviewer: Optional[str] = None,
    draft_revision: Optional[str] = None,
) -> Dict[str, Any]:
    """Record a reviewer decision on the paused thread.

    ``reviewer`` must be the server-verified identity (never a name taken from the request
    body); ``claimed_reviewer`` is an optional unverified label kept only for the audit
    trail. ``draft_revision``, when given, must match the pending draft.

    Returns a dict with the new status and whether the graph must be resumed.
    Raises ReviewNotFound / UnauthorizedReviewer / DecisionConflict (DraftNotApprovable,
    StaleDraft are subclasses).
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
        newer = superseded_by(thread_id)
        if newer:
            raise DecisionConflict(f"Review was superseded by newer thread {newer}")
        current = compute_draft_revision(v)
        if get_settings().require_draft_revision and not draft_revision:
            raise StaleDraft("draft_revision is required: decide on the draft you inspected")
        if draft_revision and draft_revision != current:
            raise StaleDraft(
                f"Draft changed since you inspected it (yours {draft_revision}, current {current})"
            )
        if approved:
            blockers = approval_blockers(
                v.get("code_contents", {}),
                v.get("refactored_code", {}),
                v.get("validation_results", {}),
            )
            if blockers:
                raise DraftNotApprovable(
                    "This draft cannot be approved: "
                    + " | ".join(blockers)
                    + ". Reject it with feedback to get a new proposal."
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
                        claimed_reviewer=claimed_reviewer,
                        draft_revision=current,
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
                claimed_reviewer=claimed_reviewer,
                draft_revision=current,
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
