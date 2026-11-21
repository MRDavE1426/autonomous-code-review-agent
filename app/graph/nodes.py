"""LangGraph node functions. Each returns a partial state update."""

from __future__ import annotations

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
from app.services.refactor_service import (
    RefactorError,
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
            "history": [history_event("fetch_pr", files=0, note="empty pull request")],
        }

    contents: Dict[str, str] = {}
    changed: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    for item in files:
        name = item["filename"]
        if item["status"] == "removed":
            skipped.append({"file": name, "reason": "deleted file"})
        elif not is_supported_file(name):
            skipped.append({"file": name, "reason": "unsupported or binary file type"})
        else:
            try:
                fetched = github.get_file_content(pr["head_repository"], name, pr["head_sha"])
            except GitHubError as exc:
                skipped.append({"file": name, "reason": str(exc)})
                continue
            contents[name] = fetched["content"]
            changed.append({**item, "sha": fetched["sha"] or item.get("sha")})

    event = history_event(
        "fetch_pr",
        files_fetched=sorted(contents),
        files_skipped=skipped,
        base_branch=pr["base_branch"],
        head_branch=pr["head_branch"],
    )
    update: Dict[str, Any] = {
        **_pr_fields(ref, pr),
        "code_contents": contents,
        "changed_files": changed,
        "history": [event],
    }
    if not contents:
        update.update(
            review_status=STATUS_NO_CHANGES,
            error_message="No supported Python files to review in this pull request",
        )
    else:
        update["review_status"] = STATUS_FETCHING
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
    """Independently re-validate every proposal (AST, behaviour checks, linter)."""
    results: Dict[str, Dict[str, Any]] = {}
    for name, proposed in state.get("refactored_code", {}).items():
        original = state.get("code_contents", {}).get(name, "")
        problems = check_proposal(original, proposed)
        lint = run_lint(proposed)
        results[name] = {
            "valid": not problems and lint["syntax_valid"],
            "syntax_valid": lint["syntax_valid"],
            "lint_status": lint["overall_status"],
            "lint_errors": lint["lint_errors"],
            "problems": problems,
        }
    return {
        "validation_results": results,
        "review_status": STATUS_VALIDATING,
        "history": [
            history_event("validate_refactor", valid={k: v["valid"] for k, v in results.items()})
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
def apply_changes_node(state: ReviewState) -> Dict[str, Any]:
    """Commit approved changes to the PR head branch. Never runs without approval."""
    if state.get("is_approved") is not True or not state.get("reviewer"):
        # Final approval verification: refuse any write without explicit approval.
        return {
            "review_status": STATUS_FAILED,
            "error_message": "Unauthorized write blocked: no explicit reviewer approval",
            "history": [history_event("write_blocked", reason="not approved")],
        }
    github = get_github_service()
    shas = {f["filename"]: f.get("sha") for f in state.get("changed_files", [])}
    branch = state["head_branch"]
    results: List[Dict[str, Any]] = []
    for name, proposed in state.get("refactored_code", {}).items():
        validation = state.get("validation_results", {}).get(name, {})
        if proposed == state.get("code_contents", {}).get(name):
            results.append({"filename": name, "committed": False, "reason": "unchanged"})
            continue
        if not validation.get("valid"):
            results.append({"filename": name, "committed": False, "reason": "failed validation"})
            continue
        try:
            commit = github.commit_file_changes(
                state["head_repository"],
                branch,
                name,
                proposed,
                f"refactor: apply AI review for {name} (approved by {state['reviewer']})",
                expected_sha=shas.get(name),
            )
            results.append({"filename": name, "committed": True, **commit})
        except GitHubError as exc:
            results.append({"filename": name, "committed": False, "error": str(exc)})
    errors = [r for r in results if r.get("error")]
    committed = [r for r in results if r.get("committed")]
    invalid = [r for r in results if r.get("reason") == "failed validation"]
    message = "; ".join(f"{r['filename']}: {r['error']}" for r in errors) or None
    if errors:
        status = STATUS_FAILED
    elif committed:
        status = STATUS_COMPLETED
    elif invalid:
        status = STATUS_FAILED
        message = "Nothing committed: every proposal failed validation"
    else:
        status = STATUS_NO_CHANGES
        message = "Nothing committed: proposals were identical to the originals"
    return {
        "commit_results": results,
        "review_status": status,
        "error_message": message,
        "history": [
            history_event(
                "apply_changes", branch=branch, reviewer=state["reviewer"], results=results
            )
        ],
    }
