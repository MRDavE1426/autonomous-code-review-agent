"""Rollback fork, superseding, API-key auth, logging and sandbox hardening tests."""

import logging

import pytest
from fastapi.testclient import TestClient

from app.graph.workflow import get_workflow
from app.main import app
from app.services import review_service as rs
from app.tools.linter_tool import analyze_code, isolation_mode, network_isolation_available
from tests.conftest import COMPREHENSION_VERSION, LOOP_VERSION, post_webhook, pr_payload

PR_URL = "https://github.com/acme/demo/pull/7"
FEEDBACK = "Use list comprehensions instead of loops"


def _cfg(tid):
    return {"configurable": {"thread_id": tid}}


def test_rejection_forks_from_checkpoint_before_refactor_node(fake_github, fake_llm):
    tid = rs.create_review("acme", "demo", 7, PR_URL)
    rs.run_review(tid)
    graph = get_workflow()
    pending_checkpoint = graph.get_state(_cfg(tid)).config["configurable"]["checkpoint_id"]
    rs.submit_decision(tid, False, FEEDBACK, "alice")
    snap = graph.get_state(_cfg(tid))
    # the new head of the thread is a fork whose parent is the checkpoint taken after linting
    parent = graph.get_state(snap.parent_config)
    assert parent.next == ("propose_refactor_node",)
    assert parent.values["review_status"] == "linting"
    assert snap.config["configurable"]["checkpoint_id"] != pending_checkpoint
    rs.run_review(tid)
    review = rs.get_review(tid)
    assert review["refactored_code"]["sample.py"] == COMPREHENSION_VERSION
    # full history survives the rollback, in chronological order
    events = [h["event"] for h in review["history"]]
    assert events == [
        "review_created",
        "fetch_pr",
        "lint_code",
        "propose_refactor",
        "validate_refactor",
        "awaiting_approval",
        "rejected",
        "propose_refactor",
        "validate_refactor",
        "awaiting_approval",
    ]
    rejected = [h for h in review["history"] if h["event"] == "rejected"][0]
    assert rejected["rejected_proposal"]["sample.py"] == LOOP_VERSION
    assert rejected["rolled_back_to_checkpoint"]


def test_new_push_supersedes_pending_review_of_same_pr(fake_github, fake_llm):
    first = rs.create_review("acme", "demo", 7, PR_URL)
    rs.run_review(first)
    second = rs.create_review("acme", "demo", 7, PR_URL)
    old = rs.get_review(first)
    assert old["review_status"] == "superseded" and old["awaiting_approval"] is False
    assert old["history"][-1]["event"] == "superseded"
    with pytest.raises(rs.DecisionConflict):
        rs.submit_decision(first, True, None, "alice")
    rs.run_review(second)
    assert rs.get_review(second)["awaiting_approval"] is True
    assert fake_github.commits == []


def test_other_prs_are_not_superseded(fake_github, fake_llm):
    first = rs.create_review("acme", "demo", 7, PR_URL)
    rs.run_review(first)
    rs.create_review("acme", "demo", 8, "https://github.com/acme/demo/pull/8")
    assert rs.get_review(first)["awaiting_approval"] is True


def test_review_endpoints_require_api_key_when_configured(fake_github, fake_llm, monkeypatch):
    monkeypatch.setenv("REVIEW_API_TOKEN", "super-secret-token")
    from app.config.settings import reload_settings

    reload_settings()
    with TestClient(app) as c:
        tid = post_webhook(c, pr_payload()).json()["thread_id"]  # webhook uses HMAC, not the key
        assert c.get(f"/api/reviews/{tid}").status_code == 401
        assert c.get(f"/api/reviews/{tid}", headers={"X-API-Key": "wrong"}).status_code == 401
        body = {"approved": True, "reviewer": "r"}
        assert c.post(f"/api/reviews/{tid}/approve", json=body).status_code == 401
        assert fake_github.commits == []
        headers = {"X-API-Key": "super-secret-token"}
        assert c.get(f"/api/reviews/{tid}", headers=headers).status_code == 200
        assert c.post(f"/api/reviews/{tid}/approve", json=body, headers=headers).status_code == 202
        assert len(fake_github.commits) == 1


def test_halt_at_approval_checkpoint_is_logged(fake_github, fake_llm, caplog):
    with caplog.at_level(logging.INFO, logger="app.services.review_service"):
        tid = rs.create_review("acme", "demo", 7, PR_URL)
        rs.run_review(tid)
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert tid in messages and "HALTED at approval checkpoint" in messages


def test_linter_reports_isolation_mode_and_blocks_network():
    result = analyze_code("x = 1\n")
    assert result["isolation"] == isolation_mode()
    if not network_isolation_available():
        pytest.skip("unshare network namespaces unavailable on this host")
    assert "unshare-net" in result["isolation"]


def test_line_length_is_configurable(monkeypatch):
    long_line = "value = [" + ", ".join(str(i) for i in range(30)) + "]\n"
    assert len(long_line) > 88
    from app.config.settings import reload_settings

    monkeypatch.setenv("LINT_MAX_LINE_LENGTH", "200")
    reload_settings()
    assert "E501" not in " ".join(analyze_code(long_line)["lint_errors"])
    monkeypatch.setenv("LINT_MAX_LINE_LENGTH", "88")
    reload_settings()
    assert (
        "E501" in " ".join(analyze_code(long_line)["lint_errors"])
        or not analyze_code(long_line)["black_passed"]
    )


def test_interrupted_workflows_resume_after_restart(fake_github, fake_llm):
    from app.graph.workflow import reset_workflow

    queued = rs.create_review("acme", "demo", 7, PR_URL)  # created, never started (crash)
    approved = rs.create_review("acme", "demo", 8, "https://github.com/acme/demo/pull/8")
    rs.run_review(approved)
    rs.submit_decision(approved, True, None, "alice")  # decided, but process died before commit
    waiting = rs.create_review("acme", "demo", 9, "https://github.com/acme/demo/pull/9")
    rs.run_review(waiting)
    reset_workflow()  # simulate restart
    resumed = rs.resume_interrupted_reviews()
    assert sorted(resumed) == sorted([queued, approved])
    assert rs.get_review(queued)["awaiting_approval"] is True
    assert rs.get_review(approved)["review_status"] == "completed"
    assert len(fake_github.commits) == 1
    assert rs.get_review(waiting)["awaiting_approval"] is True  # untouched: still needs a human
