"""GitHub REST API integration (pull requests, file contents, commits)."""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.config.settings import get_settings

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = (".py",)
MAX_PAGES = 30  # GitHub lists at most 3000 files per PR (30 x 100)

_PR_URL_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/(?P<owner>[A-Za-z0-9_.-]+)/"
    r"(?P<repo>[A-Za-z0-9_.-]+)/pull/(?P<number>\d+)(?:[/?#].*)?$"
)
_API_PR_URL_RE = re.compile(
    r"^https?://api\.github\.com/repos/(?P<owner>[A-Za-z0-9_.-]+)/"
    r"(?P<repo>[A-Za-z0-9_.-]+)/pulls/(?P<number>\d+)/?$"
)


class GitHubError(Exception):
    """Base class for GitHub integration failures."""


class InvalidPullRequestURL(GitHubError):
    pass


class GitHubAuthError(GitHubError):
    pass


class GitHubNotFoundError(GitHubError):
    pass


class GitHubRateLimitError(GitHubError):
    pass


class GitHubConflictError(GitHubError):
    pass


class AmbiguousPullRequest(GitHubError):
    """More than one open PR matches the head branch."""

    def __init__(self, branch: str, numbers: List[int]) -> None:
        super().__init__(f"Branch '{branch}' matches several open pull requests: {numbers}")
        self.numbers = numbers


@dataclass(frozen=True)
class PullRequestRef:
    owner: str
    repo: str
    number: int


def parse_github_url(pr_url: str) -> PullRequestRef:
    """Extract owner, repository and PR number from a GitHub PR URL."""
    if not isinstance(pr_url, str) or not pr_url.strip():
        raise InvalidPullRequestURL("Pull request URL is empty")
    candidate = pr_url.strip()
    match = _PR_URL_RE.match(candidate) or _API_PR_URL_RE.match(candidate)
    if not match:
        raise InvalidPullRequestURL(f"Not a valid GitHub pull request URL: {pr_url!r}")
    return PullRequestRef(
        owner=match.group("owner"),
        repo=match.group("repo"),
        number=int(match.group("number")),
    )


def is_supported_file(filename: str) -> bool:
    return filename.lower().endswith(SUPPORTED_EXTENSIONS)


class GitHubService:
    def __init__(
        self,
        token: Optional[str] = None,
        api_url: Optional[str] = None,
        timeout: float = 20.0,
    ) -> None:
        settings = get_settings()
        self._token = token if token is not None else settings.github_token
        self._api_url = (api_url or settings.github_api_url).rstrip("/")
        self._timeout = timeout
        self._session = requests.Session()
        retry = Retry(
            total=2,
            backoff_factor=0.5,
            status_forcelist=(502, 503, 504),
            allowed_methods=frozenset({"GET"}),
        )
        self._session.mount("https://", HTTPAdapter(max_retries=retry))
        self._session.mount("http://", HTTPAdapter(max_retries=retry))
        self._session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "autonomous-code-review-agent",
            }
        )
        if self._token:
            self._session.headers["Authorization"] = f"Bearer {self._token}"

    # ------------------------------------------------------------------ http
    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        try:
            response = self._session.request(method, url, timeout=self._timeout, **kwargs)
        except requests.Timeout as exc:
            raise GitHubError(f"GitHub request timed out: {method} {url}") from exc
        except requests.RequestException as exc:
            raise GitHubError(f"GitHub request failed: {exc.__class__.__name__}") from exc
        self._raise_for_status(response)
        return response

    @staticmethod
    def _raise_for_status(response: requests.Response) -> None:
        status = response.status_code
        if status < 400:
            return
        remaining = response.headers.get("X-RateLimit-Remaining")
        message = ""
        try:
            message = str(response.json().get("message", ""))
        except ValueError:
            message = response.text[:200]
        if (
            status == 429
            or (status == 403 and remaining == "0")
            or (status == 403 and "rate limit" in message.lower())
        ):
            reset = response.headers.get("X-RateLimit-Reset", "unknown")
            raise GitHubRateLimitError(f"GitHub rate limit exceeded (reset={reset})")
        if status == 401:
            raise GitHubAuthError("GitHub authentication failed (bad or expired token)")
        if status == 403:
            raise GitHubAuthError(f"GitHub access forbidden: {message}")
        if status == 404:
            raise GitHubNotFoundError(f"GitHub resource not found: {message}")
        if status in (409, 422):
            raise GitHubConflictError(f"GitHub rejected the change ({status}): {message}")
        raise GitHubError(f"GitHub API error {status}: {message}")

    def _paginate(self, url: str, params: Optional[dict] = None) -> List[dict]:
        items: List[dict] = []
        params = dict(params or {})
        params.setdefault("per_page", 100)
        next_url: Optional[str] = url
        pages = 0
        while next_url and pages < MAX_PAGES:
            response = self._request("GET", next_url, params=params if pages == 0 else None)
            data = response.json()
            if not isinstance(data, list):
                raise GitHubError("Unexpected GitHub response while paginating")
            items.extend(data)
            next_url = response.links.get("next", {}).get("url")
            pages += 1
        return items

    # ------------------------------------------------------------- public API
    def get_pull_request(self, owner: str, repo: str, number: int) -> Dict[str, Any]:
        data = self._request("GET", f"{self._api_url}/repos/{owner}/{repo}/pulls/{number}").json()
        head, base = data.get("head") or {}, data.get("base") or {}
        head_repo = (head.get("repo") or {}).get("full_name") or f"{owner}/{repo}"
        return {
            "number": data.get("number", number),
            "title": data.get("title", ""),
            "state": data.get("state", ""),
            "base_branch": base.get("ref", ""),
            "head_branch": head.get("ref", ""),
            "head_sha": head.get("sha", ""),
            "head_repository": head_repo,
        }

    def find_open_pull_request(
        self, owner: str, repo: str, branch: str, head_owner: Optional[str] = None
    ) -> Optional[int]:
        """Number of the single open PR whose head is ``branch`` (None if none).

        Raises AmbiguousPullRequest when several match. When the head owner is not
        known the same-repo lookup is followed by a scan of open PRs, so fork heads
        are found too.
        """
        base = f"{self._api_url}/repos/{owner}/{repo}/pulls"
        data = self._paginate(
            base, {"state": "open", "head": f"{head_owner or owner}:{branch}", "per_page": 100}
        )
        numbers = sorted({int(p["number"]) for p in data})
        if not numbers and not head_owner:
            scan = self._paginate(base, {"state": "open", "per_page": 100})
            numbers = sorted(
                {int(p["number"]) for p in scan if (p.get("head") or {}).get("ref") == branch}
            )
        if len(numbers) > 1:
            raise AmbiguousPullRequest(branch, numbers)
        return numbers[0] if numbers else None

    def get_pull_request_files(self, owner: str, repo: str, number: int) -> List[Dict[str, Any]]:
        raw = self._paginate(f"{self._api_url}/repos/{owner}/{repo}/pulls/{number}/files")
        return [
            {
                "filename": f.get("filename", ""),
                "status": f.get("status", ""),
                "additions": f.get("additions", 0),
                "deletions": f.get("deletions", 0),
                "patch": f.get("patch"),
                "sha": f.get("sha"),
            }
            for f in raw
        ]

    def get_file_content(self, repository: str, path: str, ref: str) -> Dict[str, Any]:
        """Return {'content': str, 'sha': blob sha} for a file at a given ref."""
        data = self._request(
            "GET",
            f"{self._api_url}/repos/{repository}/contents/{path}",
            params={"ref": ref},
        ).json()
        if isinstance(data, list) or data.get("type") != "file":
            raise GitHubError(f"{path} is not a regular file")
        if data.get("encoding") != "base64" or data.get("content") is None:
            raise GitHubError(f"{path} content is unavailable (file too large?)")
        raw = base64.b64decode(data["content"])
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GitHubError(f"{path} is binary or not UTF-8") from exc
        return {"content": text, "sha": data.get("sha")}

    # ------------------------------------------------------------ atomic write-back
    def _ref_head(self, repository: str, branch: str) -> str:
        ref = self._request(
            "GET", f"{self._api_url}/repos/{repository}/git/ref/heads/{quote(branch, safe='/')}"
        ).json()
        return str((ref.get("object") or {}).get("sha") or "")

    def find_operation_commit(
        self, repository: str, branch: str, base_sha: str, operation_id: str
    ) -> Optional[Dict[str, Any]]:
        """Reconcile an uncertain write: did the commit for ``operation_id`` land?

        Returns the commit info when the branch head is a direct child of ``base_sha``
        whose message carries the operation id, None when the branch is still at
        ``base_sha``. Raises GitHubConflictError when the branch moved otherwise.
        """
        head = self._ref_head(repository, branch)
        if head == base_sha:
            return None
        commit = self._request(
            "GET", f"{self._api_url}/repos/{repository}/git/commits/{head}"
        ).json()
        parents = [p.get("sha") for p in commit.get("parents") or []]
        if parents == [base_sha] and f"Review-Operation: {operation_id}" in commit.get(
            "message", ""
        ):
            return {
                "commit_sha": head,
                "commit_url": commit.get("html_url"),
                "branch": branch,
                "reconciled": True,
            }
        raise GitHubConflictError(
            f"Branch '{branch}' moved since the review (head {head[:7]} != reviewed {base_sha[:7]})"
        )

    def commit_files_atomic(
        self,
        repository: str,
        branch: str,
        files: Dict[str, str],
        message: str,
        expected_head_sha: str,
        operation_id: str,
    ) -> Dict[str, Any]:
        """Publish every file in ONE commit on ``branch`` (all or nothing).

        Uses the Git Data API (blobs -> tree -> commit -> fast-forward ref update) and
        refuses unless the branch head is still exactly the commit that was reviewed.
        The commit message carries ``Review-Operation: <id>`` so a retry after an
        uncertain response or restart can detect that the write already happened.
        """
        if not files:
            raise GitHubError("No files to commit")
        if not expected_head_sha:
            raise GitHubConflictError("Reviewed head commit is unknown; refusing to write")
        applied = self.find_operation_commit(repository, branch, expected_head_sha, operation_id)
        if applied:  # an earlier attempt already landed
            return {**applied, "paths": sorted(files)}
        repo_api = f"{self._api_url}/repos/{repository}"
        base_commit = self._request("GET", f"{repo_api}/git/commits/{expected_head_sha}").json()
        base_tree = (base_commit.get("tree") or {}).get("sha")
        tree_entries = []
        for path, content in sorted(files.items()):
            blob = self._request(
                "POST",
                f"{repo_api}/git/blobs",
                json={"content": content, "encoding": "utf-8"},
            ).json()
            tree_entries.append(
                {"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]}
            )
        tree = self._request(
            "POST", f"{repo_api}/git/trees", json={"base_tree": base_tree, "tree": tree_entries}
        ).json()
        full_message = f"{message}\n\nReview-Operation: {operation_id}"
        commit = self._request(
            "POST",
            f"{repo_api}/git/commits",
            json={"message": full_message, "tree": tree["sha"], "parents": [expected_head_sha]},
        ).json()
        try:
            self._request(
                "PATCH",
                f"{repo_api}/git/refs/heads/{quote(branch, safe='/')}",
                json={"sha": commit["sha"], "force": False},  # fast-forward only
            )
        except GitHubConflictError:
            raise
        except GitHubError:
            # Uncertain outcome (timeout / 5xx): ask GitHub what actually happened.
            landed = self.find_operation_commit(repository, branch, expected_head_sha, operation_id)
            if landed is None:
                raise
            return {**landed, "paths": sorted(files)}
        return {
            "commit_sha": commit["sha"],
            "commit_url": commit.get("html_url"),
            "branch": branch,
            "paths": sorted(files),
        }


_service: Optional[GitHubService] = None


def get_github_service() -> GitHubService:
    global _service
    if _service is None:
        _service = GitHubService()
    return _service


def reset_github_service() -> None:
    global _service
    _service = None
