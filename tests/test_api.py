"""FastAPI integration tests incl. the three verification test cases of the brief."""

import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.conftest import (
    COMPREHENSION_VERSION,
    LOOP_VERSION,
    post_webhook,
    pr_payload,
)

FEEDBACK = "Use list comprehensions instead of loops"


@pytest.fixture
def client(fake_github, fake_llm):
    with TestClient(app) as c:
        yield c


def test_health(client):
    body = client.get("/health").json()
    assert body["status"] == "ok" and body["config_valid"] is True


def test_startup_fails_without_required_config(monkeypatch):
    from app.config.settings import ConfigurationError, reload_settings

    monkeypatch.setenv("OPENAI_API_KEY", "")
    reload_settings()
    with pytest.raises(ConfigurationError, match="OPENAI_API_KEY"):
        with TestClient(app):
            pass


def test_case_1_webhook_ingestion_lint_and_hitl_pause(client, fake_github, fake_llm):
    resp = post_webhook(client, pr_payload())
    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "queued" and data["thread_id"].startswith("pr-acme-demo-7-")

    review = client.get(f"/api/reviews/{data['thread_id']}").json()
    # repository details extracted, files fetched, linting + refactoring executed
    assert (review["owner"], review["repository"], review["pr_number"]) == ("acme", "demo", 7)
    assert review["changed_files"] == ["sample.py"]
    assert review["lint_errors"]["sample.py"]
    assert review["refactored_code"]["sample.py"] == LOOP_VERSION
    assert "+++ b/sample.py" in review["diffs"]["sample.py"]
    # halted at the approval checkpoint
    assert review["review_status"] == "pending_approval"
    assert review["awaiting_approval"] is True
    assert review["next_nodes"] == ["apply_changes_node"]
    assert fake_github.commits == []


def test_case_2_feedback_loop(client, fake_github, fake_llm):
    tid = post_webhook(client, pr_payload()).json()["thread_id"]
    runs_before = len(fake_llm.prompts)
    resp = client.post(
        f"/api/reviews/{tid}/approve",
        json={"approved": False, "feedback": FEEDBACK, "reviewer": "reviewer_name"},
    )
    assert resp.status_code == 202
    assert resp.json()["iteration_count"] == 1
    review = client.get(f"/api/reviews/{tid}").json()
    assert review["reviewer_feedback"] == FEEDBACK  # stored
    assert len(fake_llm.prompts) == runs_before + 1  # node re-ran
    assert FEEDBACK in fake_llm.prompts[-1]  # used feedback
    assert review["refactored_code"]["sample.py"] == COMPREHENSION_VERSION  # new draft
    assert review["awaiting_approval"] is True  # paused again
    assert review["review_status"] == "pending_approval"
    assert fake_github.commits == []


def test_case_3_approval_commits_and_completes(client, fake_github, fake_llm):
    tid = post_webhook(client, pr_payload()).json()["thread_id"]
    client.post(
        f"/api/reviews/{tid}/approve",
        json={"approved": False, "feedback": FEEDBACK, "reviewer": "reviewer_name"},
    )
    resp = client.post(
        f"/api/reviews/{tid}/approve",
        json={"approved": True, "feedback": None, "reviewer": "reviewer_name"},
    )
    assert resp.status_code == 202 and resp.json()["status"] == "approved"
    review = client.get(f"/api/reviews/{tid}").json()
    assert review["review_status"] == "completed" and review["next_nodes"] == []
    assert len(fake_github.commits) == 1
    commit = fake_github.commits[0]
    assert commit["branch"] == "feature/bad-code"
    assert commit["files"]["sample.py"] == COMPREHENSION_VERSION
    assert review["commit_results"][0]["committed"] is True
    events = [h["event"] for h in review["history"]]
    assert events.count("rejected") == 1 and events[-2:] == ["approved", "apply_changes"]


def test_duplicate_approval_returns_409(client, fake_github):
    tid = post_webhook(client, pr_payload()).json()["thread_id"]
    body = {"approved": True, "feedback": None, "reviewer": "r"}
    assert client.post(f"/api/reviews/{tid}/approve", json=body).status_code == 202
    assert client.post(f"/api/reviews/{tid}/approve", json=body).status_code == 409
    assert len(fake_github.commits) == 1


def test_unknown_thread_returns_404(client):
    assert client.get("/api/reviews/missing").status_code == 404
    r = client.post("/api/reviews/missing/approve", json={"approved": True, "reviewer": "r"})
    assert r.status_code == 404


def test_invalid_decision_payloads_are_422(client):
    tid = post_webhook(client, pr_payload()).json()["thread_id"]
    for body in (
        {},
        {"feedback": "no decision"},
        {"approved": "maybe"},
        {"approved": True, "feedback": "x" * 5000},
    ):
        assert client.post(f"/api/reviews/{tid}/approve", json=body).status_code == 422
    assert client.get(f"/api/reviews/{tid}").json()["awaiting_approval"] is True


def test_unauthorized_reviewer_gets_403(fake_github, fake_llm, monkeypatch):
    monkeypatch.setenv("REVIEW_API_KEYS", "alice:alice-secret-key,eve:eve-secret-key")
    monkeypatch.setenv("ALLOWED_REVIEWERS", "alice")
    from app.config.settings import reload_settings

    reload_settings()
    with TestClient(app) as c:
        tid = post_webhook(c, pr_payload()).json()["thread_id"]
        eve = {"X-API-Key": "eve-secret-key"}
        alice = {"X-API-Key": "alice-secret-key"}
        # eve claims to be alice in the body: irrelevant, identity comes from the key
        r = c.post(
            f"/api/reviews/{tid}/approve",
            json={"approved": True, "reviewer": "alice"},
            headers=eve,
        )
        assert r.status_code == 403
        assert fake_github.commits == []
        r = c.post(f"/api/reviews/{tid}/approve", json={"approved": True}, headers=alice)
        assert r.status_code == 202 and r.json()["reviewer"] == "alice"
        assert len(fake_github.commits) == 1
        review = c.get(f"/api/reviews/{tid}", headers=alice).json()
        assert review["reviewer"] == "alice"


def test_webhook_rejects_bad_signature(client, fake_github):
    assert post_webhook(client, pr_payload(), secret="wrong").status_code == 401
    body = json.dumps(pr_payload()).encode()
    r = client.post(
        "/api/webhooks/github", content=body, headers={"X-GitHub-Event": "pull_request"}
    )
    assert r.status_code == 401


def test_webhook_event_validation(client):
    assert post_webhook(client, pr_payload(), event="push").status_code == 400
    assert post_webhook(client, {}, event="ping").json()["status"] == "pong"
    assert post_webhook(client, pr_payload(action="closed")).json()["status"] == "ignored"
    bad = pr_payload()
    bad["pull_request"].pop("html_url")
    bad.pop("number")
    bad["pull_request"].pop("number")
    bad["pull_request"]["head"] = {}
    bad.pop("repository")  # nothing left to identify a PR (no number, repo or branch)
    assert post_webhook(client, bad).status_code == 422


def test_webhook_falls_back_to_repository_url(client):
    payload = pr_payload()
    payload["pull_request"].pop("html_url")
    r = post_webhook(client, payload)
    assert r.status_code == 202 and r.json()["thread_id"].startswith("pr-acme-demo-7-")


def test_webhook_ignores_agents_own_pushes(fake_github, fake_llm, monkeypatch):
    monkeypatch.setenv("AGENT_BOT_LOGIN", "review-bot")
    from app.config.settings import reload_settings

    reload_settings()
    payload = pr_payload(action="synchronize")
    payload["sender"] = {"login": "review-bot"}
    with TestClient(app) as c:
        assert post_webhook(c, payload).json()["status"] == "ignored"


def test_webhook_failure_is_visible_in_review(fake_llm, fake_github):
    from app.services.github_service import GitHubNotFoundError

    fake_github.fail_fetch = GitHubNotFoundError("not found")
    with TestClient(app) as c:
        tid = post_webhook(c, pr_payload()).json()["thread_id"]
        review = c.get(f"/api/reviews/{tid}").json()
        assert review["review_status"] == "failed" and "not found" in review["error_message"]


def test_secrets_never_appear_in_logs(client, caplog):
    import logging

    from app.config.settings import SecretRedactingFilter

    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "token ghp_unit_test_token used", (), None
    )
    SecretRedactingFilter().filter(record)
    assert "ghp_unit_test_token" not in record.getMessage()


def test_rejection_without_feedback_is_accepted_with_default_feedback(client, fake_llm):
    tid = post_webhook(client, pr_payload()).json()["thread_id"]
    r = client.post(f"/api/reviews/{tid}/approve", json={"approved": False, "reviewer": "r"})
    assert r.status_code == 202
    review = client.get(f"/api/reviews/{tid}").json()
    assert "rejected the proposal without comments" in review["reviewer_feedback"]
    assert review["awaiting_approval"] is True and review["iteration_count"] == 1


def test_linter_stdout_and_stderr_are_stored_in_graph_state(client):
    tid = post_webhook(client, pr_payload()).json()["thread_id"]
    result = client.get(f"/api/reviews/{tid}").json()["lint_results"]["sample.py"]
    assert result["overall_status"] == "failed" and "[flake8]" in result["stdout"]
    assert "stderr" in result and result["isolation"]
