"""Send a signed mock GitHub pull_request webhook to a running server (Test Case 1).

Usage:
  python scripts/send_mock_webhook.py --repo-url https://github.com/OWNER/REPO --pr 1 \
      --branch feature-branch [--host http://localhost:8000]
The secret is read from GITHUB_WEBHOOK_SECRET (env or .env).
"""

import argparse
import hashlib
import hmac
import json
import os

import requests
from dotenv import load_dotenv

load_dotenv()
parser = argparse.ArgumentParser()
parser.add_argument("--repo-url", required=True)
parser.add_argument("--pr", type=int, default=0, help="PR number (omit with --minimal)")
parser.add_argument(
    "--minimal",
    action="store_true",
    help='send only {"repository": URL, "branch": BRANCH}; the server looks up the open PR',
)
parser.add_argument("--branch", default="feature")
parser.add_argument("--host", default="http://localhost:8000")
args = parser.parse_args()

secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
if not secret:
    raise SystemExit("Set GITHUB_WEBHOOK_SECRET first")
repo_url = args.repo_url.rstrip("/")
if args.minimal:
    payload = {"repository": repo_url, "branch": args.branch}
elif not args.pr:
    raise SystemExit("--pr is required unless --minimal is used")
else:
    payload = {
        "action": "opened",
        "number": args.pr,
        "pull_request": {
            "number": args.pr,
            "html_url": f"{repo_url}/pull/{args.pr}",
            "head": {"ref": args.branch},
            "base": {"ref": "main"},
        },
        "repository": {"html_url": repo_url},
        "sender": {"login": "mock-user"},
    }
body = json.dumps(payload).encode()
signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
resp = requests.post(
    f"{args.host}/api/webhooks/github",
    data=body,
    headers={
        "X-Hub-Signature-256": signature,
        "X-GitHub-Event": "pull_request",
        "Content-Type": "application/json",
    },
    timeout=30,
)
print(resp.status_code, resp.text)
