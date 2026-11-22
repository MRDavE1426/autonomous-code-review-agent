"""Graph routing, HITL gate, rollback, persistence and safety tests."""

import pytest

from app.graph.nodes import apply_changes_node
from app.graph.workflow import get_workflow, reset_workflow
from app.services import review_service as rs
from app.services.github_service import GitHubAuthError, GitHubConflictError
from app.services.llm_service import LLMError
from app.services.refactor_service import (
    RefactorError,
    check_proposal,
    extract_code_and_summary,
)
from tests.conftest import BAD_CODE, COMPREHENSION_VERSION, LOOP_VERSION, fenced

PR_URL = "https://github.com/acme/demo/pull/7"


def start(run=True):
    thread_id = rs.create_review("acme", "demo", 7, PR_URL)
    if run:
        rs.run_review(thread_id)
    return thread_id


def state_of(thread_id):
    return rs.get_review(thread_id)


def test_pipeline_pauses_at_approval_gate(fake_github, fake_llm):
    tid = start()
    review = state_of(tid)
    assert review["review_status"] == "pending_approval"
    assert review["awaiting_approval"] is True
    assert review["next_nodes"] == ["apply_changes_node"]
    assert review["head_branch"] == "feature/bad-code" and review["base_branch"] == "main"
    assert review["original_code"]["sample.py"] == BAD_CODE  # original preserved
    assert review["refactored_code"]["sample.py"] == LOOP_VERSION
    assert review["lint_errors"]["sample.py"]
    assert review["validation_results"]["sample.py"]["valid"] is True
    assert fake_github.commits == []  # nothing written before approval
    events = [h["event"] for h in review["history"]]
    assert events == [
        "review_created",
        "fetch_pr",
        "lint_code",
        "propose_refactor",
        "validate_refactor",
        "awaiting_approval",
    ]


def test_rejection_rolls_back_to_refactor_node_and_pauses_again(fake_github, fake_llm):
    tid = start()
    calls_before = len(fake_llm.prompts)
    out = rs.submit_decision(tid, False, "Use list comprehensions instead of loops", "alice")
    assert out["resume"] is True and out["iteration_count"] == 1
    # state rolled back: the next node is the refactor node, feedback is stored
    snap = get_workflow().get_state({"configurable": {"thread_id": tid}})
    assert snap.next == ("propose_refactor_node",)
    assert snap.values["reviewer_feedback"] == "Use list comprehensions instead of loops"
    rs.run_review(tid)
    review = state_of(tid)
    assert len(fake_llm.prompts) == calls_before + 1
    assert "Use list comprehensions instead of loops" in fake_llm.prompts[-1]
    assert "PREVIOUS PROPOSAL THAT THE REVIEWER REJECTED" in fake_llm.prompts[-1]
    assert review["refactored_code"]["sample.py"] == COMPREHENSION_VERSION
    assert review["awaiting_approval"] is True and review["iteration_count"] == 1
    rejected = [h for h in review["history"] if h["event"] == "rejected"][0]
    assert rejected["rejected_proposal"]["sample.py"] == LOOP_VERSION  # preserved
    assert fake_github.commits == []


def test_approval_commits_to_head_branch_and_completes(fake_github, fake_llm):
    tid = start()
    out = rs.submit_decision(tid, True, None, "alice")
    assert out["resume"] is True
    rs.run_review(tid)
    review = state_of(tid)
    assert review["review_status"] == "completed" and review["next_nodes"] == []
    assert len(fake_github.commits) == 1
    commit = fake_github.commits[0]
    assert commit["branch"] == "feature/bad-code"
    assert commit["files"] == {"sample.py": LOOP_VERSION}
    assert commit["expected_head_sha"] == "headsha123"  # bound to the reviewed head
    assert review["commit_results"][0]["committed"] is True
    assert review["is_approved"] is True and review["reviewer"] == "alice"


def test_full_reject_then_approve_flow(fake_github, fake_llm):
    tid = start()
    rs.submit_decision(tid, False, "Use list comprehensions instead of loops", "alice")
    rs.run_review(tid)
    rs.submit_decision(tid, True, None, "alice")
    rs.run_review(tid)
    assert fake_github.commits[0]["files"]["sample.py"] == COMPREHENSION_VERSION
    assert state_of(tid)["review_status"] == "completed"


def test_duplicate_decision_is_rejected(fake_github, fake_llm):
    tid = start()
    rs.submit_decision(tid, True, None, "alice")
    with pytest.raises(rs.DecisionConflict):
        rs.submit_decision(tid, True, None, "alice")  # while resuming
    rs.run_review(tid)
    with pytest.raises(rs.DecisionConflict):
        rs.submit_decision(tid, False, "too late", "alice")  # after completion
    assert len(fake_github.commits) == 1


def test_decision_on_unknown_thread(fake_github, fake_llm):
    with pytest.raises(rs.ReviewNotFound):
        rs.submit_decision("nope", True, None, "alice")


def test_decision_before_pause_is_a_conflict(fake_github, fake_llm):
    tid = start(run=False)
    with pytest.raises(rs.DecisionConflict):
        rs.submit_decision(tid, True, None, "alice")


def test_unauthorized_reviewer_is_blocked(fake_github, fake_llm, monkeypatch):
    monkeypatch.setenv("ALLOWED_REVIEWERS", "alice,bob")
    monkeypatch.setenv("REVIEW_API_KEYS", "alice:alice-secret-key,bob:bob-secret-key")
    from app.config.settings import reload_settings

    reload_settings()
    tid = start()
    with pytest.raises(rs.UnauthorizedReviewer):
        rs.submit_decision(tid, True, None, "mallory")
    assert state_of(tid)["awaiting_approval"] is True


def test_write_node_cannot_run_without_explicit_approval(fake_github, fake_llm):
    tid = start()
    # Resume the paused graph WITHOUT any reviewer decision.
    rs.run_review(tid)
    review = state_of(tid)
    assert fake_github.commits == []
    assert review["review_status"] == "failed"
    assert "Unauthorized write blocked" in review["error_message"]


def test_apply_node_guard_direct(fake_github):
    for state in (
        {"is_approved": None},
        {"is_approved": False, "reviewer": "x"},
        {"is_approved": True},
    ):
        out = apply_changes_node(state)
        assert out["review_status"] == "failed"
    assert fake_github.commits == []


def test_max_iterations_stops_retry_loop(fake_github, fake_llm):
    tid = start()
    for i in range(3):
        out = rs.submit_decision(tid, False, f"change {i}", "alice")
        if out["resume"]:
            rs.run_review(tid)
    review = state_of(tid)
    assert review["review_status"] == "rejected"
    assert review["iteration_count"] == 3 and review["next_nodes"] == []
    assert fake_github.commits == []
    with pytest.raises(rs.DecisionConflict):
        rs.submit_decision(tid, True, None, "alice")


def test_state_persists_in_sqlite_across_restart(fake_github, fake_llm):
    tid = start()
    reset_workflow()  # simulates a process restart: new connection, new graph
    review = state_of(tid)
    assert review["awaiting_approval"] is True
    rs.submit_decision(tid, True, None, "alice")
    reset_workflow()
    rs.run_review(tid)
    assert state_of(tid)["review_status"] == "completed"


def test_multiple_files_are_handled_independently(fake_github, fake_llm):
    fake_github.files.append(
        {
            "filename": "other.py",
            "status": "added",
            "additions": 3,
            "deletions": 0,
            "patch": "x",
            "sha": "blob1",
        }
    )
    fake_github.contents["other.py"] = BAD_CODE
    tid = start()
    review = state_of(tid)
    assert sorted(review["refactored_code"]) == ["other.py", "sample.py"]
    rs.submit_decision(tid, True, None, "alice")
    rs.run_review(tid)
    assert len(fake_github.commits) == 1  # ONE atomic commit for the whole batch
    assert sorted(fake_github.commits[0]["files"]) == ["other.py", "sample.py"]


def test_deleted_and_unsupported_files_are_skipped(fake_github, fake_llm):
    fake_github.files += [
        {
            "filename": "gone.py",
            "status": "removed",
            "additions": 0,
            "deletions": 9,
            "patch": None,
            "sha": "z",
        },
        {
            "filename": "logo.png",
            "status": "added",
            "additions": 0,
            "deletions": 0,
            "patch": None,
            "sha": "y",
        },
    ]
    tid = start()
    review = state_of(tid)
    assert review["changed_files"] == ["sample.py"]
    fetch = [h for h in review["history"] if h["event"] == "fetch_pr"][0]
    reasons = {s["file"]: s["reason"] for s in fetch["files_skipped"]}
    assert "gone.py" in reasons and "logo.png" in reasons


def test_empty_pr_ends_without_refactoring(fake_github, fake_llm):
    fake_github.files = []
    tid = start()
    review = state_of(tid)
    assert review["review_status"] == "no_changes" and fake_llm.prompts == []


def test_github_failure_marks_review_failed(fake_github, fake_llm):
    fake_github.fail_fetch = GitHubAuthError("GitHub authentication failed")
    tid = start()
    review = state_of(tid)
    assert review["review_status"] == "failed"
    assert "authentication" in review["error_message"]
    assert fake_llm.prompts == []


def test_invalid_pr_url_marks_review_failed(fake_github, fake_llm):
    tid = rs.create_review("acme", "demo", 7, "https://example.com/not-a-pr")
    rs.run_review(tid)
    assert state_of(tid)["review_status"] == "failed"


def test_openai_failure_marks_review_failed(fake_github, fake_llm):
    fake_llm.error = LLMError("LLM request failed: RateLimitError")
    tid = start()
    review = state_of(tid)
    assert review["review_status"] == "failed" and "LLM request failed" in review["error_message"]
    assert review["awaiting_approval"] is False


def test_commit_conflict_is_reported(fake_github, fake_llm):
    tid = start()
    fake_github.fail_commit = GitHubConflictError("changed since review")
    rs.submit_decision(tid, True, None, "alice")
    rs.run_review(tid)
    review = state_of(tid)
    assert review["review_status"] == "failed"
    assert review["commit_results"][0]["committed"] is False


def test_invalid_llm_output_is_retried_then_fails(fake_github, fake_llm):
    fake_llm.replies = ["I cannot help with that."]  # never a code block
    tid = start()
    review = state_of(tid)
    assert len(fake_llm.prompts) == 3  # 1 try + MAX_REFACTOR_RETRIES (2)
    assert review["review_status"] == "failed"
    assert fake_github.commits == []


def test_invalid_output_recovers_on_retry(fake_github, fake_llm):
    fake_llm.replies = [fenced("def broken(:\n", "bad"), fenced(LOOP_VERSION, "good")]
    tid = start()
    assert len(fake_llm.prompts) == 2
    assert "YOUR LAST ATTEMPT WAS INVALID" in fake_llm.prompts[1]
    assert state_of(tid)["awaiting_approval"] is True


def test_proposal_removing_functions_is_rejected(fake_github, fake_llm):
    fake_llm.replies = [fenced("def calculate_total(items):\n    return 1\n", "x")]
    tid = start()
    assert state_of(tid)["review_status"] == "failed"
    assert "removed or renamed" in state_of(tid)["error_message"]


def test_check_proposal_rules():
    original = "import os\n\n\ndef f():\n    return os.getcwd()\n"
    assert check_proposal(original, original) == []
    assert "syntax" in check_proposal(original, "def f(:\n")[0].lower()
    assert any("removed" in p for p in check_proposal(original, "import os\n"))
    assert any(
        "third-party" in p for p in check_proposal(original, original + "\nimport requests\n")
    )
    assert any(
        "placeholder" in p for p in check_proposal(original, original + "\n# ... rest of code\n")
    )


def test_extract_code_and_summary():
    code, summary = extract_code_and_summary("- changed x\n```python\nx = 1\n```\n")
    assert code == "x = 1\n" and summary == "- changed x"
    with pytest.raises(RefactorError):
        extract_code_and_summary("no code here")


def test_prompt_contains_lint_errors_and_feedback():
    from app.services.refactor_service import build_prompt

    prompt = build_prompt("a.py", "x=1\n", ["E225 missing whitespace"], "keep names")
    assert "E225 missing whitespace" in prompt and "keep names" in prompt
