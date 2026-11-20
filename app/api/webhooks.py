"""POST /api/webhooks/github - GitHub pull_request webhook receiver."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from typing import Any, Dict, Optional

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request, status
from pydantic import BaseModel

from app.config.settings import get_settings
from app.services.github_service import (
    GitHubError,
    InvalidPullRequestURL,
    get_github_service,
    parse_github_url,
)
from app.services.review_service import create_review, run_review

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])

HANDLED_ACTIONS = {"opened", "reopened", "synchronize", "ready_for_review"}
_REPO_RE = re.compile(
    r"^(?:https?://github\.com/)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


class WebhookResponse(BaseModel):
    thread_id: Optional[str] = None
    status: str
    message: str = ""


def verify_signature(secret: str, body: bytes, signature_header: Optional[str]) -> bool:
    """Constant-time check of GitHub's X-Hub-Signature-256 header."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def _extract_pr_url(payload: Dict[str, Any]) -> str:
    """PR URL from the payload, or '' when it carries no PR number."""
    pr = payload.get("pull_request") or {}
    url = pr.get("html_url")
    if url:
        return url
    repo_url = _extract_repo_url(payload)
    number = payload.get("number") or pr.get("number")
    if repo_url and number:
        return f"{repo_url}/pull/{number}"
    return ""


def _extract_repo_url(payload: Dict[str, Any]) -> str:
    """Repository URL from `repository` (object or plain URL string) or `repository_url`."""
    repo = payload.get("repository")
    candidates = []
    if isinstance(repo, dict):
        candidates += [repo.get("html_url"), repo.get("full_name")]
    elif isinstance(repo, str):
        candidates.append(repo)
    candidates.append(payload.get("repository_url"))
    for candidate in candidates:
        if isinstance(candidate, str):
            match = _REPO_RE.match(candidate.strip())
            if match:
                return f"https://github.com/{match.group(1)}/{match.group(2)}"
    return ""


def _extract_branch(payload: Dict[str, Any]) -> str:
    pr = payload.get("pull_request") or {}
    branch = ((pr.get("head") or {}).get("ref")) or payload.get("branch") or payload.get("ref")
    if not isinstance(branch, str):
        return ""
    return branch.removeprefix("refs/heads/").strip()


def _resolve_pr_url_from_branch(repo_url: str, branch: str, payload: Dict[str, Any]) -> str:
    """Mock payloads may carry only a repository URL + branch: look up the open PR."""
    owner, repo = repo_url.rsplit("/", 2)[-2:]
    head_owner = (
        (((payload.get("pull_request") or {}).get("head") or {}).get("repo") or {})
        .get("owner", {})
        .get("login")
    )
    try:
        number = get_github_service().find_open_pull_request(owner, repo, branch, head_owner)
    except GitHubError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"GitHub lookup failed: {exc}")
    if number is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"No open pull request found for branch '{branch}'"
        )
    return f"{repo_url}/pull/{number}"


@router.post(
    "/github",
    response_model=WebhookResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Receive GitHub pull_request events and start a review thread",
)
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: Optional[str] = Header(default=None),
    x_github_event: Optional[str] = Header(default=None),
) -> WebhookResponse:
    settings = get_settings()
    body = await request.body()
    if settings.allow_unsigned_webhooks and not x_hub_signature_256:
        logger.warning("ALLOW_UNSIGNED_WEBHOOKS is on: skipping signature check (dev only)")
        x_github_event = x_github_event or "pull_request"
    elif not verify_signature(settings.github_webhook_secret, body, x_hub_signature_256):
        logger.warning("Rejected webhook with invalid signature")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid webhook signature")

    if x_github_event == "ping":
        return WebhookResponse(status="pong", message="Webhook configured correctly")
    if x_github_event != "pull_request":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"Unsupported event type: {x_github_event!r}"
        )
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Invalid JSON payload: {exc}")

    action = payload.get("action") or "opened"  # minimal mock payloads carry no action
    if action not in HANDLED_ACTIONS:
        return WebhookResponse(status="ignored", message=f"Action {action!r} is not handled")
    sender = (payload.get("sender") or {}).get("login", "")
    if settings.agent_bot_login and sender == settings.agent_bot_login:
        return WebhookResponse(status="ignored", message="Event caused by the agent itself")

    pr_url = _extract_pr_url(payload)
    if not pr_url:
        repo_url, branch = _extract_repo_url(payload), _extract_branch(payload)
        if repo_url and branch:
            pr_url = _resolve_pr_url_from_branch(repo_url, branch, payload)
    try:
        ref = parse_github_url(pr_url)
    except InvalidPullRequestURL:
        raise HTTPException(
            422,
            "Payload needs a pull request URL/number, or a repository URL plus branch name",
        )
    thread_id = create_review(ref.owner, ref.repo, ref.number, pr_url)
    background_tasks.add_task(run_review, thread_id)  # keep the webhook response fast
    logger.info("Webhook accepted: %s/%s#%s -> %s", ref.owner, ref.repo, ref.number, thread_id)
    return WebhookResponse(thread_id=thread_id, status="queued", message="Review started")
