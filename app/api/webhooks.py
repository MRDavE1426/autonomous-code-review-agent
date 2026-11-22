"""POST /api/webhooks/github - GitHub pull_request webhook receiver."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from typing import Optional, Union

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, ValidationError

from app.config.settings import get_settings
from app.services.github_service import (
    AmbiguousPullRequest,
    GitHubError,
    InvalidPullRequestURL,
    get_github_service,
    parse_github_url,
)
from app.services.review_service import (
    claim_delivery,
    create_review,
    delivery_thread,
    finish_delivery,
    run_review,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])

HANDLED_ACTIONS = {"opened", "reopened", "synchronize", "ready_for_review"}
_REPO_RE = re.compile(
    r"^(?:https?://github\.com/)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


class WebhookOwner(BaseModel):
    model_config = ConfigDict(extra="allow")
    login: Optional[str] = None


class WebhookRepo(BaseModel):
    model_config = ConfigDict(extra="allow")
    full_name: Optional[str] = None
    html_url: Optional[str] = None
    owner: Optional[WebhookOwner] = None


class WebhookGitRef(BaseModel):
    model_config = ConfigDict(extra="allow")
    ref: Optional[str] = None
    repo: Optional[WebhookRepo] = None


class WebhookPullRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    number: Optional[int] = None
    html_url: Optional[str] = None
    head: Optional[WebhookGitRef] = None
    base: Optional[WebhookGitRef] = None


class WebhookSender(BaseModel):
    model_config = ConfigDict(extra="allow")
    login: Optional[str] = None


class WebhookPayload(BaseModel):
    """Accepted body: a full GitHub ``pull_request`` event, OR the minimal mock form
    ``{"repository": "https://github.com/OWNER/REPO", "branch": "my-branch"}``."""

    model_config = ConfigDict(extra="allow")
    action: Optional[str] = None
    number: Optional[int] = None
    pull_request: Optional[WebhookPullRequest] = None
    repository: Optional[Union[WebhookRepo, str]] = None
    repository_url: Optional[str] = None
    branch: Optional[str] = None
    ref: Optional[str] = None
    sender: Optional[WebhookSender] = None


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


def _extract_pr_url(payload: WebhookPayload) -> str:
    """PR URL from the payload, or '' when it carries no PR number."""
    pr = payload.pull_request
    if pr and pr.html_url:
        return pr.html_url
    repo_url = _extract_repo_url(payload)
    number = payload.number or (pr.number if pr else None)
    if repo_url and number:
        return f"{repo_url}/pull/{number}"
    return ""


def _extract_repo_url(payload: WebhookPayload) -> str:
    """Repository URL from `repository` (object or plain URL string) or `repository_url`."""
    repo = payload.repository
    candidates = []
    if isinstance(repo, WebhookRepo):
        candidates += [repo.html_url, repo.full_name]
    elif isinstance(repo, str):
        candidates.append(repo)
    candidates.append(payload.repository_url)
    for candidate in candidates:
        if isinstance(candidate, str):
            match = _REPO_RE.match(candidate.strip())
            if match:
                return f"https://github.com/{match.group(1)}/{match.group(2)}"
    return ""


def _extract_branch(payload: WebhookPayload) -> str:
    pr = payload.pull_request
    branch = (pr.head.ref if pr and pr.head else None) or payload.branch or payload.ref
    if not isinstance(branch, str):
        return ""
    return branch.removeprefix("refs/heads/").strip()


def _resolve_pr_url_from_branch(repo_url: str, branch: str, payload: WebhookPayload) -> str:
    """Mock payloads may carry only a repository URL + branch: look up the open PR."""
    owner, repo = repo_url.rsplit("/", 2)[-2:]
    pr = payload.pull_request
    head_repo = pr.head.repo if pr and pr.head else None
    head_owner = head_repo.owner.login if head_repo and head_repo.owner else None
    try:
        number = get_github_service().find_open_pull_request(owner, repo, branch, head_owner)
    except AmbiguousPullRequest as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc))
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
    x_github_delivery: Optional[str] = Header(default=None),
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
        raw = json.loads(body)
        if not isinstance(raw, dict):
            raise ValueError("payload must be a JSON object")
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Invalid JSON payload: {exc}")
    try:
        payload = WebhookPayload.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(
            422,
            exc.errors(include_url=False, include_context=False, include_input=False),
        )

    action = payload.action or "opened"  # minimal mock payloads carry no action
    if action not in HANDLED_ACTIONS:
        return WebhookResponse(status="ignored", message=f"Action {action!r} is not handled")
    sender = payload.sender.login if payload.sender and payload.sender.login else ""
    if settings.agent_bot_login and sender == settings.agent_bot_login:
        return WebhookResponse(status="ignored", message="Event caused by the agent itself")

    pr_url = _extract_pr_url(payload)
    if not pr_url:
        repo_url, branch = _extract_repo_url(payload), _extract_branch(payload)
        if repo_url and branch:
            # blocking HTTP call: keep it off the event loop
            pr_url = await run_in_threadpool(_resolve_pr_url_from_branch, repo_url, branch, payload)
    try:
        ref = parse_github_url(pr_url)
    except InvalidPullRequestURL:
        raise HTTPException(
            422,
            "Payload needs a pull request URL/number, or a repository URL plus branch name",
        )

    claimed = False
    if x_github_delivery:
        # Durable de-duplication: GitHub redelivers on timeouts; one delivery -> one thread.
        claimed = await run_in_threadpool(claim_delivery, x_github_delivery)
        if not claimed:
            existing = await run_in_threadpool(delivery_thread, x_github_delivery)
            return WebhookResponse(
                thread_id=existing,
                status="duplicate",
                message="This delivery id was already processed",
            )
    thread_id = None
    try:
        thread_id = await run_in_threadpool(create_review, ref.owner, ref.repo, ref.number, pr_url)
    finally:
        if claimed:
            await run_in_threadpool(finish_delivery, x_github_delivery, thread_id)
    background_tasks.add_task(run_review, thread_id)  # keep the webhook response fast
    logger.info("Webhook accepted: %s/%s#%s -> %s", ref.owner, ref.repo, ref.number, thread_id)
    return WebhookResponse(thread_id=thread_id, status="queued", message="Review started")
