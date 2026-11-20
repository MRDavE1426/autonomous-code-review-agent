"""GitHub REST API integration (pull requests, file contents, commits)."""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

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
        """Return the number of the open PR whose head is ``branch`` (None if none)."""
        data = self._request(
            "GET",
            f"{self._api_url}/repos/{owner}/{repo}/pulls",
            params={"state": "open", "head": f"{head_owner or owner}:{branch}", "per_page": 1},
        ).json()
        if isinstance(data, list) and data:
            return int(data[0]["number"])
        return None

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

    def commit_file_changes(
        self,
        repository: str,
        branch: str,
        path: str,
        new_content: str,
        message: str,
        expected_sha: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Commit one file to ``branch``. Refuses if the file changed since review."""
        current = self._request(
            "GET",
            f"{self._api_url}/repos/{repository}/contents/{path}",
            params={"ref": branch},
        ).json()
        current_sha = current.get("sha")
        if expected_sha and current_sha != expected_sha:
            raise GitHubConflictError(
                f"{path} changed on branch '{branch}' since the review started"
            )
        body = {
            "message": message,
            "content": base64.b64encode(new_content.encode("utf-8")).decode("ascii"),
            "sha": current_sha,
            "branch": branch,
        }
        data = self._request(
            "PUT", f"{self._api_url}/repos/{repository}/contents/{path}", json=body
        ).json()
        commit = data.get("commit") or {}
        return {
            "commit_sha": commit.get("sha"),
            "commit_url": commit.get("html_url"),
            "branch": branch,
            "path": path,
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
