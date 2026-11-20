import base64

import pytest
import requests
import responses

from app.services.github_service import (
    GitHubAuthError,
    GitHubConflictError,
    GitHubError,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubService,
    InvalidPullRequestURL,
    parse_github_url,
)

API = "https://api.github.com"


@pytest.fixture
def svc():
    return GitHubService(token="ghp_unit_test_token")


def test_parse_github_url_ok():
    ref = parse_github_url("https://github.com/acme/demo/pull/42")
    assert (ref.owner, ref.repo, ref.number) == ("acme", "demo", 42)
    assert parse_github_url("https://github.com/a/b.c/pull/1/files").repo == "b.c"
    assert parse_github_url("https://api.github.com/repos/a/b/pulls/9").number == 9


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "https://example.com/a/b/pull/1",
        "https://github.com/a/b/issues/1",
        "nonsense",
        None,
    ],
)
def test_parse_github_url_invalid(bad):
    with pytest.raises(InvalidPullRequestURL):
        parse_github_url(bad)


@responses.activate
def test_get_pull_request_returns_branches(svc):
    responses.get(
        f"{API}/repos/acme/demo/pulls/7",
        json={
            "number": 7,
            "title": "T",
            "state": "open",
            "base": {"ref": "main"},
            "head": {"ref": "feat", "sha": "abc", "repo": {"full_name": "fork/demo"}},
        },
    )
    pr = svc.get_pull_request("acme", "demo", 7)
    assert pr["base_branch"] == "main" and pr["head_branch"] == "feat"
    assert pr["head_sha"] == "abc" and pr["head_repository"] == "fork/demo"
    assert responses.calls[0].request.headers["Authorization"] == "Bearer ghp_unit_test_token"


@responses.activate
def test_get_pull_request_files_follows_pagination(svc):
    page1 = [
        {
            "filename": "a.py",
            "status": "added",
            "additions": 1,
            "deletions": 0,
            "patch": "p",
            "sha": "s1",
        }
    ]
    page2 = [
        {
            "filename": "b.py",
            "status": "modified",
            "additions": 2,
            "deletions": 1,
            "patch": "q",
            "sha": "s2",
        }
    ]
    responses.get(
        f"{API}/repos/acme/demo/pulls/7/files",
        json=page1,
        headers={"Link": f'<{API}/repos/acme/demo/pulls/7/files?page=2>; rel="next"'},
    )
    responses.get(f"{API}/repos/acme/demo/pulls/7/files?page=2", json=page2)
    files = svc.get_pull_request_files("acme", "demo", 7)
    assert [f["filename"] for f in files] == ["a.py", "b.py"]
    assert files[1]["additions"] == 2 and files[1]["patch"] == "q"


@responses.activate
def test_get_file_content_decodes_base64(svc):
    body = base64.b64encode(b"print('hi')\n").decode()
    responses.get(
        f"{API}/repos/acme/demo/contents/a.py",
        json={"type": "file", "encoding": "base64", "content": body, "sha": "s1"},
    )
    out = svc.get_file_content("acme/demo", "a.py", "abc")
    assert out == {"content": "print('hi')\n", "sha": "s1"}


@responses.activate
def test_binary_file_is_rejected(svc):
    body = base64.b64encode(b"\xff\xfe\x00\x01").decode()
    responses.get(
        f"{API}/repos/acme/demo/contents/a.bin",
        json={"type": "file", "encoding": "base64", "content": body, "sha": "s"},
    )
    with pytest.raises(GitHubError):
        svc.get_file_content("acme/demo", "a.bin", "abc")


@responses.activate
@pytest.mark.parametrize(
    "status,headers,exc",
    [
        (401, {}, GitHubAuthError),
        (404, {}, GitHubNotFoundError),
        (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "123"}, GitHubRateLimitError),
        (429, {}, GitHubRateLimitError),
        (500, {}, GitHubError),
    ],
)
def test_error_mapping(svc, status, headers, exc):
    responses.get(
        f"{API}/repos/acme/demo/pulls/7", status=status, headers=headers, json={"message": "boom"}
    )
    with pytest.raises(exc):
        svc.get_pull_request("acme", "demo", 7)


@responses.activate
def test_timeout_is_translated(svc):
    responses.get(f"{API}/repos/acme/demo/pulls/7", body=requests.Timeout("slow"))
    with pytest.raises(GitHubError, match="timed out"):
        svc.get_pull_request("acme", "demo", 7)


@responses.activate
def test_commit_goes_to_requested_branch(svc):
    responses.get(f"{API}/repos/acme/demo/contents/a.py", json={"sha": "blob1"})
    put = responses.put(
        f"{API}/repos/acme/demo/contents/a.py",
        json={"commit": {"sha": "c123", "html_url": "http://c"}},
    )
    out = svc.commit_file_changes(
        "acme/demo", "feat", "a.py", "x = 1\n", "msg", expected_sha="blob1"
    )
    assert out["commit_sha"] == "c123" and out["branch"] == "feat"
    import json as _json

    sent = _json.loads(put.calls[0].request.body)
    assert sent["branch"] == "feat" and sent["sha"] == "blob1"
    assert base64.b64decode(sent["content"]) == b"x = 1\n"


@responses.activate
def test_commit_refuses_when_file_changed_since_review(svc):
    responses.get(f"{API}/repos/acme/demo/contents/a.py", json={"sha": "someone-else"})
    with pytest.raises(GitHubConflictError):
        svc.commit_file_changes("acme/demo", "feat", "a.py", "x", "m", expected_sha="blob1")
    assert not [c for c in responses.calls if c.request.method == "PUT"]
