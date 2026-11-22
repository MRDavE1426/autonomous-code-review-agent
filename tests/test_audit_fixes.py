"""Regression tests for the findings of the external audit (P0/P1/P2)."""

import socket
import subprocess
import sys
import threading

import pytest
from fastapi.testclient import TestClient

from app.config.settings import ConfigurationError, reload_settings
from app.graph.nodes import apply_changes_node
from app.main import app
from app.services import review_service as rs
from app.services.github_service import AmbiguousPullRequest, GitHubError
from app.services.refactor_service import analyze_behavior, check_proposal
from app.tools.linter_tool import analyze_code, network_isolation_available
from tests.conftest import (
    COMPREHENSION_VERSION,
    LOOP_VERSION,
    fenced,
    post_webhook,
    pr_payload,
)

PR_URL = "https://github.com/acme/demo/pull/7"
FEEDBACK = "Use list comprehensions instead of loops"

# Same public interface as sample_bad_code.py but violates Black/Flake8 on purpose.
LINT_FAILING = """def calculate_total(items):
    return sum(i*2 for i in items if i>0)


class Shop:
    def __init__(self,name):
        self.name=name
    def names(self,people):
        return [p.upper() for p in people]
"""

INC_ORIGINAL = "def inc(value):\n    return value + 1\n"
INC_CHANGED = "def inc(value):\n    return value + 2\n"


@pytest.fixture
def client(fake_github, fake_llm):
    with TestClient(app) as c:
        yield c


def _start(fake_llm=None):
    tid = rs.create_review("acme", "demo", 7, PR_URL)
    rs.run_review(tid)
    return tid


# ------------------------------------------------------------------ P0: contract
def test_literal_brief_payloads_are_accepted(client, fake_github, fake_llm):
    """The two decision bodies from the brief, byte for byte: no ``reviewer`` field."""
    tid = post_webhook(client, pr_payload()).json()["thread_id"]
    reject = client.post(
        f"/api/reviews/{tid}/approve", json={"approved": False, "feedback": FEEDBACK}
    )
    assert reject.status_code == 202
    assert client.get(f"/api/reviews/{tid}").json()["refactored_code"]["sample.py"] == (
        COMPREHENSION_VERSION
    )
    approve = client.post(f"/api/reviews/{tid}/approve", json={"approved": True})
    assert approve.status_code == 202
    review = client.get(f"/api/reviews/{tid}").json()
    assert review["review_status"] == "completed" and len(fake_github.commits) == 1
    assert review["reviewer"] == "anonymous"  # open dev mode, nothing claimed


def test_openapi_only_requires_approved_and_documents_webhook_body(client):
    spec = client.get("/openapi.json").json()
    assert spec["components"]["schemas"]["ApprovalRequest"]["required"] == ["approved"]
    body = spec["paths"]["/api/webhooks/github"]["post"]["requestBody"]
    assert body["required"] is True
    assert "WebhookPayload" in body["content"]["application/json"]["schema"]["$ref"]
    assert set(body["content"]["application/json"]["examples"]) == {
        "pull_request_event",
        "repository_and_branch",
    }


# ------------------------------------------------------- P0: identity and binding
def test_identity_comes_from_the_key_not_the_body(fake_github, fake_llm, monkeypatch):
    monkeypatch.setenv("REVIEW_API_KEYS", "alice:alice-secret-key,bob:bob-secret-key")
    reload_settings()
    with TestClient(app) as c:
        tid = post_webhook(c, pr_payload()).json()["thread_id"]
        assert c.get(f"/api/reviews/{tid}").status_code == 401  # inspection needs a key too
        bob = {"X-API-Key": "bob-secret-key"}
        r = c.post(
            f"/api/reviews/{tid}/approve",
            json={"approved": True, "reviewer": "alice"},  # spoofed label
            headers=bob,
        )
        assert r.status_code == 202 and r.json()["reviewer"] == "bob"
        review = c.get(f"/api/reviews/{tid}", headers=bob).json()
        approved = [h for h in review["history"] if h["event"] == "approved"][0]
        assert approved["reviewer"] == "bob" and approved["claimed_reviewer"] == "alice"


def test_insecure_configurations_refuse_to_start(monkeypatch):
    monkeypatch.setenv("ALLOWED_REVIEWERS", "alice")  # names without keys prove nothing
    reload_settings()
    with pytest.raises(ConfigurationError, match="ALLOWED_REVIEWERS"):
        with TestClient(app):
            pass
    monkeypatch.setenv("ALLOWED_REVIEWERS", "")
    monkeypatch.setenv("REQUIRE_AUTH", "true")
    reload_settings()
    with pytest.raises(ConfigurationError, match="REQUIRE_AUTH"):
        with TestClient(app):
            pass


def test_decision_bound_to_inspected_draft(client, fake_github):
    tid = post_webhook(client, pr_payload()).json()["thread_id"]
    first = client.get(f"/api/reviews/{tid}").json()["draft_revision"]
    assert first
    r = client.post(
        f"/api/reviews/{tid}/approve",
        json={"approved": False, "feedback": FEEDBACK, "draft_revision": first},
    )
    assert r.status_code == 202
    second = client.get(f"/api/reviews/{tid}").json()["draft_revision"]
    assert second != first  # new draft, new revision
    stale = client.post(
        f"/api/reviews/{tid}/approve", json={"approved": True, "draft_revision": first}
    )
    assert stale.status_code == 409 and "changed" in stale.json()["detail"]
    assert fake_github.commits == []
    ok = client.post(
        f"/api/reviews/{tid}/approve", json={"approved": True, "draft_revision": second}
    )
    assert ok.status_code == 202 and len(fake_github.commits) == 1


def test_draft_revision_can_be_made_mandatory(fake_github, fake_llm, monkeypatch):
    monkeypatch.setenv("REQUIRE_DRAFT_REVISION", "true")
    reload_settings()
    with TestClient(app) as c:
        tid = post_webhook(c, pr_payload()).json()["thread_id"]
        assert c.post(f"/api/reviews/{tid}/approve", json={"approved": True}).status_code == 409
        rev = c.get(f"/api/reviews/{tid}").json()["draft_revision"]
        r = c.post(f"/api/reviews/{tid}/approve", json={"approved": True, "draft_revision": rev})
        assert r.status_code == 202


# ----------------------------------------------- P1: lint / validation gate writes
def test_lint_failing_draft_cannot_be_approved_or_written(client, fake_github, fake_llm):
    fake_llm.replies = [fenced(LINT_FAILING, "still messy")]  # model never fixes it
    tid = post_webhook(client, pr_payload()).json()["thread_id"]
    review = client.get(f"/api/reviews/{tid}").json()
    result = review["validation_results"]["sample.py"]
    assert result["lint_status"] == "failed" and result["valid"] is False
    assert review["approvable"] is False and review["approval_blockers"]
    r = client.post(f"/api/reviews/{tid}/approve", json={"approved": True})
    assert r.status_code == 409 and "cannot be approved" in r.json()["detail"]
    assert fake_github.commits == []
    # ...but the reviewer can still reject with feedback to get a better proposal
    fake_llm.replies = None
    assert (
        client.post(
            f"/api/reviews/{tid}/approve", json={"approved": False, "feedback": FEEDBACK}
        ).status_code
        == 202
    )
    assert client.get(f"/api/reviews/{tid}").json()["approvable"] is True


def test_write_node_itself_refuses_invalid_drafts(fake_github):
    state = {
        "is_approved": True,
        "reviewer": "alice",
        "thread_id": "t",
        "owner": "acme",
        "repository": "demo",
        "pr_number": 7,
        "head_branch": "feature/bad-code",
        "head_sha": "headsha123",
        "head_repository": "acme/demo",
        "code_contents": {"a.py": "x = 1\n"},
        "refactored_code": {"a.py": "x=2\n"},
        "validation_results": {"a.py": {"valid": False, "blocking_reasons": ["lint failed"]}},
    }
    out = apply_changes_node(state)
    assert out["review_status"] == "failed" and "lint failed" in out["error_message"]
    assert fake_github.commits == []
    state["validation_results"] = {}  # never validated == not writable
    assert apply_changes_node(state)["review_status"] == "failed"
    assert fake_github.commits == []


def test_linter_tool_error_is_blocking(client, fake_github, fake_llm, monkeypatch):
    from app.graph import nodes

    real = nodes.run_lint

    def broken(code):
        out = real(code)
        return {**out, "overall_status": "error", "infrastructure_error": True}

    tid = rs.create_review("acme", "demo", 7, PR_URL)
    monkeypatch.setattr(nodes, "run_lint", broken)
    rs.run_review(tid)
    review = rs.get_review(tid)
    assert review["validation_results"]["sample.py"]["valid"] is False
    assert review["approvable"] is False
    with pytest.raises(rs.DraftNotApprovable):
        rs.submit_decision(tid, True, None, "alice")
    assert fake_github.commits == []


def test_behaviour_change_is_flagged_not_called_proven(fake_github, fake_llm):
    fake_github.contents["sample.py"] = INC_ORIGINAL
    fake_llm.replies = [fenced(INC_CHANGED, "simplified")]  # value + 1 -> value + 2
    tid = _start()
    result = rs.get_review(tid)["validation_results"]["sample.py"]
    assert result["lint_status"] == "passed" and result["valid"] is True
    assert result["behavior_status"] == "unverified"
    assert any("constants differ" in w for w in result["behavior_warnings"])


def test_strict_mode_only_allows_formatting_only_changes(fake_github, fake_llm, monkeypatch):
    monkeypatch.setenv("STRICT_BEHAVIOR_CHECK", "true")
    reload_settings()
    fake_github.contents["sample.py"] = INC_ORIGINAL
    fake_llm.replies = [fenced(INC_CHANGED, "simplified")]
    tid = _start()
    review = rs.get_review(tid)
    assert review["validation_results"]["sample.py"]["valid"] is False
    assert review["approvable"] is False
    # an AST-identical (formatting-only) proposal is still allowed
    formatted = "def inc(value):\n    return value + 1\n"
    assert analyze_behavior("def inc(value): return value+1\n", formatted)["status"] == (
        "ast_equivalent"
    )


def test_signature_changes_are_blocking():
    original = "def f(a, b=1):\n    return a + b\n"
    assert check_proposal(original, "def f(a, b=2):\n    return a + b\n")
    assert check_proposal(original, "def f(a):\n    return a\n")
    assert check_proposal(original, "async def f(a, b=1):\n    return a + b\n")
    assert check_proposal(original, "def f(a, b=1) -> int:\n    return a + b\n") == []  # hints ok


def test_nested_function_removal_is_detected():
    original = "class A:\n    def m(self):\n        return 1\n"
    assert any("removed" in p for p in check_proposal(original, "class A:\n    pass\n"))


# --------------------------------------------------------- P1: atomic write-back
def _two_files(fake_github):
    fake_github.files.append(
        {
            "filename": "other.py",
            "status": "added",
            "additions": 1,
            "deletions": 0,
            "patch": "x",
            "sha": "blob2",
        }
    )
    from tests.conftest import BAD_CODE

    fake_github.contents["other.py"] = BAD_CODE


def test_conflict_on_write_commits_nothing_for_any_file(fake_github, fake_llm):
    _two_files(fake_github)
    tid = _start()
    fake_github.head_sha = "someone-pushed"  # branch moved while the human was reviewing
    rs.submit_decision(tid, True, None, "alice")
    rs.run_review(tid)
    review = rs.get_review(tid)
    assert review["review_status"] == "failed" and "moved" in review["error_message"]
    assert fake_github.commits == []
    assert [r["committed"] for r in review["commit_results"]] == [] or not any(
        r["committed"] for r in review["commit_results"]
    )


def test_atomic_failure_marks_every_file_uncommitted(fake_github, fake_llm):
    _two_files(fake_github)
    tid = _start()
    fake_github.fail_commit = GitHubError("simulated conflict on the second file")
    rs.submit_decision(tid, True, None, "alice")
    rs.run_review(tid)
    review = rs.get_review(tid)
    assert review["review_status"] == "failed"
    assert [r["committed"] for r in review["commit_results"]] == [False, False]
    assert fake_github.commits == []


def test_closed_pull_request_is_not_written(fake_github, fake_llm):
    tid = _start()
    fake_github.pr_state = "closed"
    rs.submit_decision(tid, True, None, "alice")
    rs.run_review(tid)
    review = rs.get_review(tid)
    assert review["review_status"] == "failed" and "not open" in review["error_message"]
    assert fake_github.commits == []


def test_operation_id_is_stable_for_retries(fake_github, fake_llm):
    tid = _start()
    rs.submit_decision(tid, True, None, "alice")
    rs.run_review(tid)
    first = rs.get_review(tid)["operation_id"]
    assert first and fake_github.commits[0]["operation_id"] == first
    from app.graph.nodes import operation_id_for

    state = {"thread_id": tid, "head_sha": "headsha123"}
    assert operation_id_for(state, {"sample.py": LOOP_VERSION}) == first


# ------------------------------------------------------------- P2: fetch coverage
def test_unreadable_files_are_reported_as_incomplete_coverage(fake_github, fake_llm):
    _two_files(fake_github)
    fake_github.fail_read["other.py"] = GitHubError("contents API error 500")
    tid = _start()
    review = rs.get_review(tid)
    coverage = review["source_coverage"]
    assert coverage["complete"] is False and coverage["fetched"] == ["sample.py"]
    assert coverage["unreadable"][0]["file"] == "other.py"
    assert review["awaiting_approval"] is True  # the readable file is still reviewed


def test_all_files_unreadable_is_a_failure_not_no_changes(fake_github, fake_llm):
    fake_github.fail_read["sample.py"] = GitHubError("contents API error 500")
    tid = _start()
    review = rs.get_review(tid)
    assert review["review_status"] == "failed"
    assert "Could not read any" in review["error_message"]
    assert fake_llm.prompts == []


def test_pr_without_python_files_is_no_changes(fake_github, fake_llm):
    fake_github.files = [
        {"filename": "logo.png", "status": "added", "additions": 0, "deletions": 0, "sha": "y"}
    ]
    tid = _start()
    review = rs.get_review(tid)
    assert review["review_status"] == "no_changes"
    assert review["source_coverage"]["complete"] is True


# ----------------------------------------------------------- P2: webhook handling
def _delivery(client, payload, delivery_id):
    import json

    from tests.conftest import WEBHOOK_SECRET, sign

    body = json.dumps(payload).encode()
    return client.post(
        "/api/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": sign(body, WEBHOOK_SECRET),
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": delivery_id,
            "Content-Type": "application/json",
        },
    )


def test_redelivered_webhook_creates_only_one_thread(client, fake_llm):
    first = _delivery(client, pr_payload(), "delivery-1")
    again = _delivery(client, pr_payload(), "delivery-1")
    assert first.json()["status"] == "queued"
    assert again.status_code == 202 and again.json()["status"] == "duplicate"
    assert again.json()["thread_id"] == first.json()["thread_id"]
    other = _delivery(client, pr_payload(), "delivery-2")
    assert other.json()["status"] == "queued"


def test_nested_payload_types_are_validated(client):
    bad = pr_payload()
    bad["pull_request"]["head"] = "not-an-object"
    r = post_webhook(client, bad)
    assert r.status_code == 422
    bad = pr_payload()
    bad["number"] = "seven"
    assert post_webhook(client, bad).status_code == 422


def test_ambiguous_branch_lookup_is_a_conflict(client, fake_github):
    def ambiguous(owner, repo, branch, head_owner=None):
        raise AmbiguousPullRequest(branch, [3, 9])

    fake_github.find_open_pull_request = ambiguous
    payload = {"repository": "https://github.com/acme/demo", "branch": "feature/bad-code"}
    r = post_webhook(client, payload)
    assert r.status_code == 409 and "3, 9" in r.json()["detail"]


def test_newer_delivery_closes_a_thread_that_has_not_started(fake_github, fake_llm):
    old = rs.create_review("acme", "demo", 7, PR_URL)  # queued, run_review not yet called
    new = rs.create_review("acme", "demo", 7, PR_URL)
    rs.run_review(old)  # the slow worker finally starts: must not do any work
    assert rs.get_review(old)["review_status"] == "superseded"
    assert fake_llm.prompts == []
    rs.run_review(new)
    assert rs.get_review(new)["awaiting_approval"] is True


def test_run_overtaken_mid_flight_never_waits_for_a_human(fake_github, fake_llm):
    old = rs.create_review("acme", "demo", 7, PR_URL)
    original_complete = fake_llm.complete
    fired = []

    def overtaken(system_prompt, user_prompt):
        if not fired:  # a newer push arrives while the old run is inside the LLM call
            fired.append(1)
            worker = threading.Thread(target=lambda: rs.create_review("acme", "demo", 7, PR_URL))
            worker.start()
            worker.join()
        return original_complete(system_prompt, user_prompt)

    fake_llm.complete = overtaken
    rs.run_review(old)
    review = rs.get_review(old)
    assert review["review_status"] == "superseded" and review["awaiting_approval"] is False
    with pytest.raises(rs.DecisionConflict):
        rs.submit_decision(old, True, None, "alice")
    assert fake_github.commits == []


def test_supersede_marker_survives_restart(fake_github, fake_llm):
    from app.graph.workflow import reset_workflow

    old = rs.create_review("acme", "demo", 7, PR_URL)
    new = rs.create_review("acme", "demo", 7, PR_URL)
    reset_workflow()  # restart: only SQLite remains
    assert rs.superseded_by(old) == new
    assert rs.superseded_by(new) is None


# ------------------------------------------------------------ P1: sandbox hardening
@pytest.mark.skipif(not network_isolation_available(), reason="needs unshare -rn")
def test_sandboxed_process_really_has_no_network():
    """Not just the mode string: a child run the way the linter runs it cannot connect."""
    from app.tools.linter_tool import _execute_argv

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    probe = (
        "import socket,sys\n"
        "s=socket.socket(); s.settimeout(3)\n"
        f"sys.exit(0 if s.connect_ex(('127.0.0.1',{port}))==0 else 7)\n"
    )
    try:
        # control: unrestricted child CAN connect to the listener
        assert subprocess.run([sys.executable, "-c", probe]).returncode == 0
        code, _, _ = _execute_argv([sys.executable, "-c", probe], False, "/tmp", 10)
        assert code == 7  # connect failed inside the network namespace
    finally:
        server.close()


def test_resource_limits_are_applied_without_preexec_fn(monkeypatch):
    from app.tools import linter_tool

    seen = {}
    real_popen = subprocess.Popen

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(linter_tool.subprocess, "Popen", spy)
    code, out, _ = linter_tool._run(
        [sys.executable, "-c", "import resource;print(resource.getrlimit(resource.RLIMIT_CPU)[0])"],
        "/tmp",
        10,
        restricted=True,
    )
    assert code == 0 and out.strip() == "20"  # rlimits applied by the launcher
    assert "preexec_fn" not in seen and seen["start_new_session"] is True


def test_timeouts_kill_the_process_group():
    from app.tools import linter_tool

    code, _, err = linter_tool._run(
        [sys.executable, "-c", "import time;time.sleep(30)"], "/tmp", 1, restricted=False
    )
    assert code == 124 and "Timed out" in err


def test_syntax_errors_are_detected_inside_the_sandbox():
    result = analyze_code("def broken(:\n    pass\n")
    assert result["syntax_valid"] is False and result["overall_status"] == "syntax_error"
    assert any("SyntaxError" in e for e in result["lint_errors"])


def test_unavailable_isolation_is_an_infrastructure_failure_when_required(monkeypatch):
    from app.tools import linter_tool

    monkeypatch.setenv("SANDBOX_REQUIRE_ISOLATION", "true")
    reload_settings()
    monkeypatch.setattr(linter_tool, "network_isolation_available", lambda: False)
    result = analyze_code("x = 1\n")
    assert result["overall_status"] == "error" and result["infrastructure_error"] is True
    assert "isolation unavailable" in result["lint_errors"][0]
    monkeypatch.setenv("SANDBOX_REQUIRE_ISOLATION", "false")
    reload_settings()
    assert analyze_code("x = 1\n")["overall_status"] == "passed"  # degraded but allowed
