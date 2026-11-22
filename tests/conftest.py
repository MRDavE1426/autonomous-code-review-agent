"""Shared fixtures: isolated settings/DB, fake GitHub and fake LLM (no network)."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from app.config import settings as settings_module
from app.api import webhooks as webhooks_module
from app.graph import nodes
from app.graph.workflow import reset_workflow
from app.services.github_service import (
    reset_github_service,
)
from app.services.llm_service import reset_llm_service
from app.services.refactor_service import RefactorService, reset_refactor_service

WEBHOOK_SECRET = "test-webhook-secret"
BAD_CODE = (Path(__file__).parent.parent / "sample_data" / "sample_bad_code.py").read_text()

LOOP_VERSION = """import sys  # noqa: F401


def calculate_total(items):
    result = []
    for item in items:
        if item > 0:
            result.append(item * 2)
    total = 0
    for r in result:
        total = total + r
    return total


class Shop:
    def __init__(self, name):
        self.name = name

    def names(self, people):
        out = []
        for p in people:
            out.append(p.upper())
        return out
""".replace("import sys  # noqa: F401\n\n\n", "")

COMPREHENSION_VERSION = """def calculate_total(items):
    result = [item * 2 for item in items if item > 0]
    return sum(result)


class Shop:
    def __init__(self, name):
        self.name = name

    def names(self, people):
        return [p.upper() for p in people]
"""


def fenced(code: str, summary: str) -> str:
    return f"- {summary}\n\n```python\n{code}```\n"


class FakeLLM:
    """Deterministic stand-in for ChatOpenAI: honours the comprehension feedback."""

    def __init__(self) -> None:
        self.prompts: List[str] = []
        self.replies: Optional[List[str]] = None
        self.error: Optional[Exception] = None

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        self.prompts.append(user_prompt)
        if self.error:
            raise self.error
        if self.replies is not None:
            return self.replies[min(len(self.prompts), len(self.replies)) - 1]
        feedback_part = user_prompt.split("HUMAN REVIEWER FEEDBACK", 1)
        if len(feedback_part) == 2 and "list comprehensions" in feedback_part[1]:
            return fenced(COMPREHENSION_VERSION, "Replaced loops with comprehensions")
        return fenced(LOOP_VERSION, "Applied Black formatting and fixed lint issues")


class FakeGitHub:
    """Records every call; never touches the network."""

    def __init__(self) -> None:
        self.files = [
            {
                "filename": "sample.py",
                "status": "modified",
                "additions": 5,
                "deletions": 1,
                "patch": "@@ -1 +1 @@",
                "sha": "blob1",
            }
        ]
        self.contents = {"sample.py": BAD_CODE}
        self.commits: List[Dict[str, Any]] = []  # one entry per ATOMIC commit
        self.fail_fetch: Optional[Exception] = None
        self.fail_commit: Optional[Exception] = None
        self.fail_read: Dict[str, Exception] = {}
        self.branch_prs: Dict[str, int] = {"feature/bad-code": 7}
        self.pr_state = "open"
        self.head_sha = "headsha123"

    def get_pull_request(self, owner, repo, number):
        if self.fail_fetch:
            raise self.fail_fetch
        return {
            "number": number,
            "title": "demo",
            "state": self.pr_state,
            "base_branch": "main",
            "head_branch": "feature/bad-code",
            "head_sha": self.head_sha,
            "head_repository": f"{owner}/{repo}",
        }

    def find_open_pull_request(self, owner, repo, branch, head_owner=None):
        if self.fail_fetch:
            raise self.fail_fetch
        return self.branch_prs.get(branch)

    def get_pull_request_files(self, owner, repo, number):
        return self.files

    def get_file_content(self, repository, path, ref):
        if path in self.fail_read:
            raise self.fail_read[path]
        return {"content": self.contents[path], "sha": "blob1"}

    def commit_files_atomic(
        self, repository, branch, files, message, expected_head_sha, operation_id
    ):
        if self.fail_commit:
            raise self.fail_commit
        if expected_head_sha != self.head_sha:
            from app.services.github_service import GitHubConflictError

            raise GitHubConflictError("branch moved")
        record = {
            "repository": repository,
            "branch": branch,
            "files": dict(files),
            "message": message,
            "expected_head_sha": expected_head_sha,
            "operation_id": operation_id,
        }
        self.commits.append(record)
        return {
            "commit_sha": f"commit{len(self.commits)}",
            "commit_url": "https://github.com/x/y/commit/abc",
            "branch": branch,
            "paths": sorted(files),
        }


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    values = {
        "GITHUB_TOKEN": "ghp_unit_test_token",
        "GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "OPENAI_API_KEY": "sk-unit-test-key",
        "OPENAI_MODEL": "gpt-test",
        "DATABASE_PATH": str(tmp_path / "reviews.db"),
        "LOG_LEVEL": "INFO",
        "MAX_REVIEW_ITERATIONS": "3",
        "MAX_REFACTOR_RETRIES": "2",
        "SANDBOX_MODE": "local",
        "ALLOWED_REVIEWERS": "",
        "AGENT_BOT_LOGIN": "",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    settings_module.reload_settings()
    reset_workflow()
    reset_github_service()
    reset_llm_service()
    reset_refactor_service()
    yield
    reset_workflow()
    settings_module.get_settings.cache_clear()


@pytest.fixture
def fake_github(monkeypatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(nodes, "get_github_service", lambda: fake)
    monkeypatch.setattr(webhooks_module, "get_github_service", lambda: fake)
    return fake


@pytest.fixture
def fake_llm(monkeypatch) -> FakeLLM:
    llm = FakeLLM()
    service = RefactorService(llm=llm)
    monkeypatch.setattr(nodes, "get_refactor_service", lambda: service)
    return llm


def sign(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def pr_payload(action: str = "opened", number: int = 7) -> Dict[str, Any]:
    return {
        "action": action,
        "number": number,
        "pull_request": {
            "number": number,
            "html_url": f"https://github.com/acme/demo/pull/{number}",
            "head": {"ref": "feature/bad-code"},
            "base": {"ref": "main"},
        },
        "repository": {"full_name": "acme/demo", "html_url": "https://github.com/acme/demo"},
        "sender": {"login": "octocat"},
    }


def post_webhook(
    client, payload: Dict[str, Any], event: str = "pull_request", secret: str = WEBHOOK_SECRET
):
    body = json.dumps(payload).encode()
    return client.post(
        "/api/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": sign(body, secret),
            "X-GitHub-Event": event,
            "Content-Type": "application/json",
        },
    )
