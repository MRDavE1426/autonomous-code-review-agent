import base64
import json

import pytest
import requests
import responses

from app.services.github_service import (
    AmbiguousPullRequest,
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


REPO = f"{API}/repos/acme/demo"


def _stub_branch(head="base1", message="x"):
    responses.get(f"{REPO}/git/ref/heads/feat", json={"object": {"sha": head}})
    responses.get(
        f"{REPO}/git/commits/{head}",
        json={"sha": head, "tree": {"sha": "tree0"}, "parents": [], "message": message},
    )


@responses.activate
def test_atomic_commit_publishes_all_files_in_one_commit_to_the_branch(svc):
    _stub_branch("base1")
    blobs = iter(["blobA", "blobB"])
    responses.add_callback(
        responses.POST,
        f"{REPO}/git/blobs",
        callback=lambda req: (201, {}, json.dumps({"sha": next(blobs)})),
    )
    tree = responses.post(f"{REPO}/git/trees", json={"sha": "tree1"})
    commit = responses.post(f"{REPO}/git/commits", json={"sha": "c123", "html_url": "http://c"})
    ref = responses.patch(f"{REPO}/git/refs/heads/feat", json={})
    out = svc.commit_files_atomic(
        "acme/demo", "feat", {"a.py": "x = 1\n", "b.py": "y = 2\n"}, "msg", "base1", "op1"
    )
    assert out["commit_sha"] == "c123" and out["paths"] == ["a.py", "b.py"]
    tree_body = json.loads(tree.calls[0].request.body)
    assert tree_body["base_tree"] == "tree0" and [e["path"] for e in tree_body["tree"]] == [
        "a.py",
        "b.py",
    ]
    commit_body = json.loads(commit.calls[0].request.body)
    assert commit_body["parents"] == ["base1"] and "Review-Operation: op1" in commit_body["message"]
    ref_body = json.loads(ref.calls[0].request.body)
    assert ref_body == {"sha": "c123", "force": False}  # fast-forward only
    assert len(commit.calls) == 1  # a single commit for both files


@responses.activate
def test_atomic_commit_refuses_when_branch_moved_and_writes_nothing(svc):
    _stub_branch("someone-elses-commit")
    with pytest.raises(GitHubConflictError):
        svc.commit_files_atomic("acme/demo", "feat", {"a.py": "x"}, "m", "base1", "op1")
    assert not [c for c in responses.calls if c.request.method in ("POST", "PATCH", "PUT")]


@responses.activate
def test_retry_after_landed_write_is_idempotent(svc):
    # The branch head is already OUR commit (child of the reviewed head, same operation id).
    responses.get(f"{REPO}/git/ref/heads/feat", json={"object": {"sha": "ours"}})
    responses.get(
        f"{REPO}/git/commits/ours",
        json={
            "sha": "ours",
            "parents": [{"sha": "base1"}],
            "message": "refactor\n\nReview-Operation: op1",
            "html_url": "http://c",
        },
    )
    out = svc.commit_files_atomic("acme/demo", "feat", {"a.py": "x"}, "m", "base1", "op1")
    assert out["commit_sha"] == "ours" and out["reconciled"] is True
    assert not [c for c in responses.calls if c.request.method in ("POST", "PATCH")]


@responses.activate
def test_uncertain_ref_update_is_reconciled(svc):
    refs = iter(["base1", "c123"])  # first look: untouched; after the failure: our commit landed
    responses.add_callback(
        responses.GET,
        f"{REPO}/git/ref/heads/feat",
        callback=lambda req: (200, {}, json.dumps({"object": {"sha": next(refs)}})),
    )
    responses.get(
        f"{REPO}/git/commits/base1",
        json={"sha": "base1", "tree": {"sha": "tree0"}, "parents": [], "message": "m"},
    )
    responses.get(
        f"{REPO}/git/commits/c123",
        json={
            "sha": "c123",
            "parents": [{"sha": "base1"}],
            "message": "m\n\nReview-Operation: op1",
        },
    )
    responses.post(f"{REPO}/git/blobs", json={"sha": "blobA"})
    responses.post(f"{REPO}/git/trees", json={"sha": "tree1"})
    responses.post(f"{REPO}/git/commits", json={"sha": "c123"})
    responses.patch(f"{REPO}/git/refs/heads/feat", status=500, json={"message": "boom"})
    out = svc.commit_files_atomic("acme/demo", "feat", {"a.py": "x"}, "m", "base1", "op1")
    assert out["commit_sha"] == "c123" and out["reconciled"] is True


@responses.activate
def test_non_fast_forward_ref_update_is_a_conflict(svc):
    _stub_branch("base1")
    responses.post(f"{REPO}/git/blobs", json={"sha": "blobA"})
    responses.post(f"{REPO}/git/trees", json={"sha": "tree1"})
    responses.post(f"{REPO}/git/commits", json={"sha": "c123"})
    responses.patch(f"{REPO}/git/refs/heads/feat", status=422, json={"message": "not ff"})
    with pytest.raises(GitHubConflictError):
        svc.commit_files_atomic("acme/demo", "feat", {"a.py": "x"}, "m", "base1", "op1")


@responses.activate
def test_branch_lookup_reports_ambiguity(svc):
    responses.get(f"{REPO}/pulls", json=[{"number": 3}, {"number": 9}])
    with pytest.raises(AmbiguousPullRequest) as exc:
        svc.find_open_pull_request("acme", "demo", "feat")
    assert exc.value.numbers == [3, 9]


@responses.activate
def test_branch_lookup_finds_fork_heads_by_scanning(svc):
    def callback(request):
        if "head=" in request.url:
            return (200, {}, "[]")  # nothing when assuming the head lives in the base repo
        return (
            200,
            {},
            json.dumps(
                [{"number": 5, "head": {"ref": "feat"}}, {"number": 6, "head": {"ref": "x"}}]
            ),
        )

    responses.add_callback(responses.GET, f"{REPO}/pulls", callback=callback)
    assert svc.find_open_pull_request("acme", "demo", "feat") == 5
