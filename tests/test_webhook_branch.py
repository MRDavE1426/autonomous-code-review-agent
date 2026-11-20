"""Brief-style minimal payloads: repository URL + branch name (no PR number)."""

import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.conftest import post_webhook


@pytest.fixture
def client(fake_github, fake_llm):
    with TestClient(app) as c:
        yield c


def test_repo_url_and_branch_only_payload_resolves_open_pr(client, fake_github):
    payload = {"repository": "https://github.com/acme/demo", "branch": "feature/bad-code"}
    resp = post_webhook(client, payload)
    assert resp.status_code == 202
    tid = resp.json()["thread_id"]
    assert tid.startswith("pr-acme-demo-7-")
    review = client.get(f"/api/reviews/{tid}").json()
    assert review["pr_number"] == 7 and review["awaiting_approval"] is True


def test_repository_object_with_ref_is_accepted(client):
    payload = {"repository": {"full_name": "acme/demo"}, "ref": "refs/heads/feature/bad-code"}
    assert post_webhook(client, payload).status_code == 202


def test_branch_without_open_pr_gives_404(client):
    payload = {"repository": "https://github.com/acme/demo", "branch": "no-such-branch"}
    assert post_webhook(client, payload).status_code == 404


def test_github_lookup_failure_gives_502(client, fake_github):
    from app.services.github_service import GitHubError

    fake_github.fail_fetch = GitHubError("boom")
    payload = {"repository": "https://github.com/acme/demo", "branch": "feature/bad-code"}
    assert post_webhook(client, payload).status_code == 502


def test_payload_without_repo_or_branch_is_422(client):
    assert post_webhook(client, {"foo": "bar"}).status_code == 422


def test_unsigned_webhook_rejected_by_default(client):
    body = json.dumps({"repository": "https://github.com/acme/demo", "branch": "feature/bad-code"})
    assert client.post("/api/webhooks/github", content=body).status_code == 401


def test_unsigned_webhook_allowed_only_with_dev_flag(fake_github, fake_llm, monkeypatch):
    monkeypatch.setenv("ALLOW_UNSIGNED_WEBHOOKS", "true")
    from app.config.settings import reload_settings

    reload_settings()
    body = json.dumps({"repository": "https://github.com/acme/demo", "branch": "feature/bad-code"})
    with TestClient(app) as c:
        assert c.post("/api/webhooks/github", content=body).status_code == 202
        # a present-but-wrong signature is still refused
        bad = c.post(
            "/api/webhooks/github",
            content=body,
            headers={"X-Hub-Signature-256": "sha256=deadbeef", "X-GitHub-Event": "pull_request"},
        )
        assert bad.status_code == 401
