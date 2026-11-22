"""LangGraph node functions. Each returns a partial state update."""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, List

from app.graph.state import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_FETCHING,
    STATUS_LINTING,
    STATUS_NO_CHANGES,
    STATUS_PENDING_APPROVAL,
    STATUS_REFACTORING,
    STATUS_VALIDATING,
    ReviewState,
    history_event,
)
from app.services.github_service import (
    GitHubError,
    get_github_service,
    is_supported_file,
    parse_github_url,
)
from app.services.llm_service import LLMError
from app.config.settings import get_settings
from app.services.refactor_service import (
    RefactorError,
    analyze_behavior,
    approval_blockers,
    check_proposal,
    get_refactor_service,
)
from app.tools.linter_tool import run_lint

logger = logging.getLogger(__name__)


def _fail(message: str, event: str) -> Dict[str, Any]:
    logger.error("%s: %s", event, message)
    return {
        "review_status": STATUS_FAILED,
        "error_message": message,
        "history": [history_event(event, error=message)],
    }


# --------------------------------------------------------------- fetch_pr_node
def fetch_pr_node(state: ReviewState) -> Dict[str, Any]:
    """Fetch PR metadata, changed files and their full head-commit contents."""
    try:
        ref = parse_github_url(state.get("pr_url", ""))
        github = get_github_service()
        pr = github.get_pull_request(ref.owner, ref.repo, ref.number)
        files = github.get_pull_request_files(ref.owner, ref.repo, ref.number)
    except GitHubError as exc:
        return _fail(str(exc), "fetch_failed")

    if not files:
        return {
            **_pr_fields(ref, pr),
            "review_status": STATUS_NO_CHANGES,
            "error_message": "Pull request contains no changed files",
            "source_coverage": {"complete": True, "fetched": [], "unreadable": [], "skipped": []},
            "history": [history_event("fetch_pr", files=0, note="empty pull request")],
        }

    contents: Dict[str, str] = {}
    changed: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []  # intentionally not reviewed (deleted / not Python)
    unreadable: List[Dict[str, str]] = []  # eligible but could not be read: incomplete coverage
    eligible = 0
    for item in files:
        name = item["filename"]
        if item["status"] == "removed":
            skipped.append({"file": name, "reason": "deleted file"})
        elif not is_supported_file(name):
            skipped.append({"file": name, "reason": "unsupported or binary file type"})
        else:
            eligible += 1
            try:
                fetched = github.get_file_content(pr["head_repository"], name, pr["head_sha"])
            except GitHubError as exc:
                unreadable.append({"file": name, "reason": str(exc)})
                continue
            contents[name] = fetched["content"]
            changed.append({**item, "sha": fetched["sha"] or item.get("sha")})

    coverage = {
        "complete": not unreadable,
        "fetched": sorted(contents),
        "unreadable": unreadable,
        "skipped": skipped,
    }
    event = history_event(
        "fetch_pr",
        files_fetched=sorted(contents),
        files_skipped=skipped,
        files_unreadable=unreadable,
        base_branch=pr["base_branch"],
        head_branch=pr["head_branch"],
    )
    update: Dict[str, Any] = {
        **_pr_fields(ref, pr),
        "code_contents": contents,
        "changed_files": changed,
        "source_coverage": coverage,
        "history": [event],
    }
    if eligible == 0:
        update.update(
            review_status=STATUS_NO_CHANGES,
            error_message="No supported Python files to review in this pull request",
        )
    elif not contents:
        # Eligible files exist but none could be read: this is a failure, not "no changes".
        names = ", ".join(u["file"] for u in unreadable)
        return {
            **update,
            "review_status": STATUS_FAILED,
            "error_message": f"Could not read any of the {eligible} Python file(s): {names}",
        }
    else:
        update["review_status"] = STATUS_FETCHING  # coverage gaps live in source_coverage
    return update


def _pr_fields(ref, pr) -> Dict[str, Any]:
    return {
        "owner": ref.owner,
        "repository": ref.repo,
        "pr_number": ref.number,
        "base_branch": pr["base_branch"],
        "head_branch": pr["head_branch"],
        "head_sha": pr["head_sha"],
        "head_repository": pr["head_repository"],
    }


# ---------------------------------------------------------------- lint_code_node
def lint_code_node(state: ReviewState) -> Dict[str, Any]:
    """Lint every original file inside the sandbox tool."""
    lint_errors: Dict[str, List[str]] = {}
    lint_results: Dict[str, Dict[str, Any]] = {}
    statuses: Dict[str, str] = {}
    for name, code in state.get("code_contents", {}).items():
        result = run_lint(code)
        lint_errors[name] = result["lint_errors"]
        lint_results[name] = {
            key: result.get(key)
            for key in (
                "syntax_valid",
                "black_passed",
                "flake8_passed",
                "overall_status",
                "stdout",
                "stderr",
                "exit_codes",
                "isolation",
                "infrastructure_error",
            )
        }
        statuses[name] = result["overall_status"]
    return {
        "lint_errors": lint_errors,
        "lint_results": lint_results,
        "review_status": STATUS_LINTING,
        "history": [
            history_event(
                "lint_code", results=statuses, issues={k: len(v) for k, v in lint_errors.items()}
            )
        ],
    }


# ---------------------------------------------------------- propose_refactor_node
def propose_refactor_node(state: ReviewState) -> Dict[str, Any]:
    """Ask the LLM for a refactored version of each file (uses reviewer feedback)."""
    service = get_refactor_service()
    feedback = state.get("reviewer_feedback")
    previous = state.get("refactored_code", {}) if feedback else {}
    proposals: Dict[str, str] = {}
    summaries: Dict[str, str] = {}
    failures: Dict[str, str] = {}
    try:
        for name, original in state.get("code_contents", {}).items():
            try:
                result = service.refactor_file(
                    name,
                    original,
                    state.get("lint_errors", {}).get(name, []),
                    reviewer_feedback=feedback,
                    previous_proposal=previous.get(name),
                )
            except RefactorError as exc:
                failures[name] = str(exc)
                continue
            proposals[name] = result.code
            summaries[name] = result.summary
    except LLMError as exc:
        return _fail(str(exc), "refactor_failed")
    if not proposals:
        return _fail(
            "Refactoring failed for every file: " + "; ".join(failures.values()), "refactor_failed"
        )
    iteration = state.get("iteration_count", 0)
    return {
        "refactored_code": proposals,
        "review_summary": summaries,
        "is_approved": None,
        "review_status": STATUS_REFACTORING,
        "error_message": None,
        "history": [
            history_event(
                "propose_refactor",
                iteration=iteration,
                files=sorted(proposals),
                failures=failures,
                used_feedback=feedback,
                proposal=dict(proposals),
            )
        ],
    }


# -------------------------------------------------------- validate_refactor_node
def validate_refactor_node(state: ReviewState) -> Dict[str, Any]:
    """Independently re-validate every proposal.

    ``valid`` means "safe to write back": the proposal parses, keeps the public
    interface, introduces no dependencies AND passes Black + Flake8 inside the sandbox.
    A linter/tool failure is blocking too. Behaviour preservation is reported
    separately (``behavior_status``) because static checks cannot prove it.
    """
    strict = get_settings().strict_behavior_check
    results: Dict[str, Dict[str, Any]] = {}
    for name, proposed in state.get("refactored_code", {}).items():
        original = state.get("code_contents", {}).get(name, "")
        original_ok = state.get("lint_results", {}).get(name, {}).get("syntax_valid", True)
        lint = run_lint(proposed)
        blocking: List[str] = []
        problems: List[str] = []
        if not lint["syntax_valid"]:
            blocking += lint["lint_errors"][:5] or ["Proposed code does not parse"]
        else:
            problems = check_proposal(original, proposed, original_parses=bool(original_ok))
            blocking += problems
        if lint["overall_status"] != "passed" and lint["syntax_valid"]:
            if lint.get("infrastructure_error") or lint["overall_status"] == "error":
                blocking.append("Linter tool error: lint status could not be established")
            else:
                blocking.append(f"Lint did not pass ({len(lint['lint_errors'])} issue(s) remain)")
        behavior = (
            analyze_behavior(original, proposed)
            if lint["syntax_valid"] and original_ok
            else {"status": "unverified", "warnings": ["Behaviour could not be analysed"]}
        )
        if strict and proposed != original and behavior["status"] != "ast_equivalent":
            blocking.append(
                "STRICT_BEHAVIOR_CHECK: only formatting-only (AST-identical) changes may be "
                "written back automatically"
            )
        results[name] = {
            "valid": not blocking,
            "syntax_valid": lint["syntax_valid"],
            "lint_status": lint["overall_status"],
            "lint_errors": lint["lint_errors"],
            "problems": problems,
            "blocking_reasons": blocking,
            "behavior_status": behavior["status"],
            "behavior_warnings": behavior["warnings"],
        }
    return {
        "validation_results": results,
        "review_status": STATUS_VALIDATING,
        "history": [
            history_event(
                "validate_refactor",
                valid={k: v["valid"] for k, v in results.items()},
                behavior={k: v["behavior_status"] for k, v in results.items()},
            )
        ],
    }


# ------------------------------------------------------------ approval_gate_node
def approval_gate_node(state: ReviewState) -> Dict[str, Any]:
    """Marks the review as waiting for a human. The graph pauses right after it
    because the write node is protected by ``interrupt_before``."""
    return {
        "is_approved": None,
        "review_status": STATUS_PENDING_APPROVAL,
        "history": [
            history_event(
                "awaiting_approval",
                iteration=state.get("iteration_count", 0),
                files=sorted(state.get("refactored_code", {})),
            )
        ],
    }


# ------------------------------------------------------------ apply_changes_node
def _blocked(reason: str, event: str, **details: Any) -> Dict[str, Any]:
    logger.warning("Write blocked: %s", reason)
    return {
        "review_status": STATUS_FAILED,
        "error_message": reason,
        "history": [history_event(event, reason=reason, **details)],
    }


def operation_id_for(state: ReviewState, files: Dict[str, str]) -> str:
    """Stable idempotency key: same thread + reviewed head + same content -> same id."""
    digest = hashlib.sha256()
    digest.update(state.get("thread_id", "").encode())
    digest.update(state.get("head_sha", "").encode())
    for name, content in sorted(files.items()):
        digest.update(name.encode())
        digest.update(hashlib.sha256(content.encode("utf-8")).digest())
    return digest.hexdigest()[:20]


def apply_changes_node(state: ReviewState) -> Dict[str, Any]:
    """Publish approved changes to the PR head branch as ONE commit. Never runs unapproved.

    Pre-flight checks (all must hold, otherwise nothing is written): explicit approval by
    a verified reviewer, every changed file valid, the PR still open and its head still the
    commit the reviewer inspected.
    """
    if state.get("is_approved") is not True or not state.get("reviewer"):
        # Final approval verification: refuse any write without explicit approval.
        return {
            "review_status": STATUS_FAILED,
            "error_message": "Unauthorized write blocked: no explicit reviewer approval",
            "history": [history_event("write_blocked", reason="not approved")],
        }
    originals = state.get("code_contents", {})
    proposals = state.get("refactored_code", {})
    blockers = approval_blockers(originals, proposals, state.get("validation_results", {}))
    if blockers:
        return _blocked(
            "Write blocked: " + " | ".join(blockers), "write_blocked", blockers=blockers
        )
    files = {n: p for n, p in proposals.items() if p != originals.get(n)}
    if not files:
        return {
            "commit_results": [
                {"filename": n, "committed": False, "reason": "unchanged"} for n in proposals
            ],
            "review_status": STATUS_NO_CHANGES,
            "error_message": "Nothing committed: proposals were identical to the originals",
            "history": [history_event("apply_changes", results=[], note="no differences")],
        }

    github = get_github_service()
    branch, head_sha = state["head_branch"], state.get("head_sha", "")
    try:
        pr = github.get_pull_request(state["owner"], state["repository"], state["pr_number"])
    except GitHubError as exc:
        return _blocked(f"Could not re-check the pull request: {exc}", "write_blocked")
    if pr.get("state") != "open":
        return _blocked(
            f"Write blocked: pull request is {pr.get('state')}, not open", "write_blocked"
        )
    if pr.get("head_sha") != head_sha:
        return _blocked(
            "Write blocked: the pull request head moved since the review "
            f"({str(head_sha)[:7]} -> {str(pr.get('head_sha'))[:7]}); re-run the review",
            "write_blocked",
        )

    operation_id = operation_id_for(state, files)
    message = (
        f"refactor: apply AI code review to {len(files)} file(s)\n\n"
        + "\n".join(f"- {n}" for n in sorted(files))
        + f"\n\nApproved-by: {state['reviewer']}"
    )
    try:
        commit = github.commit_files_atomic(
            state["head_repository"], branch, files, message, head_sha, operation_id
        )
    except GitHubError as exc:
        results = [{"filename": n, "committed": False, "error": str(exc)} for n in sorted(files)]
        return {
            "commit_results": results,
            "operation_id": operation_id,
            "review_status": STATUS_FAILED,
            "error_message": f"Nothing was committed (atomic write failed): {exc}",
            "history": [
                history_event(
                    "apply_changes",
                    branch=branch,
                    reviewer=state["reviewer"],
                    operation_id=operation_id,
                    results=results,
                )
            ],
        }
    results = [
        {
            "filename": n,
            "committed": True,
            "commit_sha": commit.get("commit_sha"),
            "commit_url": commit.get("commit_url"),
            "branch": branch,
            "path": n,
        }
        for n in sorted(files)
    ]
    return {
        "commit_results": results,
        "operation_id": operation_id,
        "review_status": STATUS_COMPLETED,
        "error_message": None,
        "history": [
            history_event(
                "apply_changes",
                branch=branch,
                reviewer=state["reviewer"],
                operation_id=operation_id,
                commit_sha=commit.get("commit_sha"),
                results=results,
            )
        ],
    }
