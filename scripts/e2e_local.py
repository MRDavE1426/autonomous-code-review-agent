"""Live end-to-end check of the 3 verification test cases of the brief.

Starts REAL `uvicorn main:app`, plus a local fake GitHub API and a local fake
OpenAI API (so no real repository or paid API is touched), then drives the
service over HTTP exactly like a webhook sender and a reviewer would.

Run:  python scripts/e2e_local.py
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.conftest import BAD_CODE, COMPREHENSION_VERSION, LOOP_VERSION, fenced  # noqa: E402

SECRET = "e2e-secret"
GH_PORT, OAI_PORT, APP_PORT = 18081, 18082, 18080
GITHUB_STATE = {"content": BAD_CODE, "commits": [], "blobs": {}, "head": "head1"}


class FakeGitHub(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence
        pass

    def _json(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/repos/acme/demo/pulls/7":
            return self._json(
                200,
                {
                    "number": 7,
                    "title": "demo",
                    "state": "open",
                    "base": {"ref": "main"},
                    "head": {
                        "ref": "feature/bad-code",
                        "sha": "head1",
                        "repo": {"full_name": "acme/demo"},
                    },
                },
            )
        if path == "/repos/acme/demo/pulls/7/files":
            return self._json(
                200,
                [
                    {
                        "filename": "sample.py",
                        "status": "modified",
                        "additions": 5,
                        "deletions": 1,
                        "patch": "@@",
                        "sha": "blob1",
                    }
                ],
            )
        if path == "/repos/acme/demo/pulls":
            return self._json(200, [{"number": 7, "head": {"ref": "feature/bad-code"}}])
        if path == "/repos/acme/demo/git/ref/heads/feature/bad-code":
            return self._json(200, {"object": {"sha": GITHUB_STATE["head"]}})
        if path.startswith("/repos/acme/demo/git/commits/"):
            sha = path.rsplit("/", 1)[1]
            if sha == "head1":
                return self._json(200, {"sha": "head1", "tree": {"sha": "tree0"}, "parents": []})
            msg = next((c["message"] for c in GITHUB_STATE["commits"] if c["sha"] == sha), "")
            return self._json(200, {"sha": sha, "parents": [{"sha": "head1"}], "message": msg})
        if path == "/repos/acme/demo/contents/sample.py":
            enc = base64.b64encode(GITHUB_STATE["content"].encode()).decode()
            return self._json(
                200, {"type": "file", "encoding": "base64", "content": enc, "sha": "blob1"}
            )
        self._json(404, {"message": "Not Found"})

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

    def do_POST(self):
        path, body = urlparse(self.path).path, self._body()
        if path.endswith("/git/blobs"):
            sha = f"blob{len(GITHUB_STATE['blobs']) + 1}"
            GITHUB_STATE["blobs"][sha] = body["content"]
            return self._json(201, {"sha": sha})
        if path.endswith("/git/trees"):
            GITHUB_STATE["tree"] = body
            return self._json(201, {"sha": "tree1"})
        if path.endswith("/git/commits"):
            sha = f"newcommit{len(GITHUB_STATE['commits']) + 1}"
            GITHUB_STATE["pending"] = {
                "sha": sha,
                "message": body["message"],
                "parents": body["parents"],
            }
            return self._json(201, {"sha": sha, "html_url": "http://fake/commit"})
        self._json(404, {"message": "Not Found"})

    def do_PATCH(self):
        body = self._body()
        pending = GITHUB_STATE["pending"]
        entry = GITHUB_STATE["tree"]["tree"][0]
        GITHUB_STATE["commits"].append(
            {
                **pending,
                "branch": "feature/bad-code",
                "content": GITHUB_STATE["blobs"][entry["sha"]],
                "force": body["force"],
                "auth": self.headers.get("Authorization", "")[:10],
            }
        )
        GITHUB_STATE["head"] = body["sha"]
        self._json(200, {"ref": "refs/heads/feature/bad-code"})


class FakeOpenAI(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompt = req["messages"][-1]["content"]
        feedback = prompt.split("HUMAN REVIEWER FEEDBACK", 1)
        if len(feedback) == 2 and "list comprehensions" in feedback[1]:
            text = fenced(COMPREHENSION_VERSION, "Replaced loops with comprehensions")
        else:
            text = fenced(LOOP_VERSION, "Applied Black formatting and fixed lint issues")
        data = json.dumps(
            {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-test",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": text},
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def serve(handler, port):
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def check(label, condition):
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}")
    if not condition:
        raise SystemExit(f"Verification failed: {label}")


def main() -> None:
    serve(FakeGitHub, GH_PORT)
    serve(FakeOpenAI, OAI_PORT)
    db = Path(tempfile.mkdtemp()) / "e2e.db"
    env = {
        **os.environ,
        "GITHUB_TOKEN": "ghp_e2e_token",
        "GITHUB_WEBHOOK_SECRET": SECRET,
        "OPENAI_API_KEY": "sk-e2e-key",
        "OPENAI_MODEL": "gpt-test",
        "OPENAI_BASE_URL": f"http://127.0.0.1:{OAI_PORT}/v1",
        "DATABASE_PATH": str(db),
        "GITHUB_API_URL": f"http://127.0.0.1:{GH_PORT}",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--port", str(APP_PORT)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{APP_PORT}"
    try:
        for _ in range(50):
            try:
                if requests.get(f"{base}/health", timeout=1).ok:
                    break
            except requests.RequestException:
                time.sleep(0.2)
        else:
            raise SystemExit("server did not start")
        print("Server started with uvicorn main:app")

        def wait(thread_id, pred, timeout=60):
            end = time.time() + timeout
            while time.time() < end:
                r = requests.get(f"{base}/api/reviews/{thread_id}").json()
                if pred(r):
                    return r
                time.sleep(0.5)
            raise SystemExit(f"timeout waiting; last status {r['review_status']}")

        print("TEST CASE 1: webhook ingestion, linting, HITL pause")
        payload = {
            "action": "opened",
            "number": 7,
            "pull_request": {
                "number": 7,
                "html_url": "https://github.com/acme/demo/pull/7",
                "head": {"ref": "feature/bad-code"},
                "base": {"ref": "main"},
            },
            "repository": {"html_url": "https://github.com/acme/demo"},
            "sender": {"login": "octocat"},
        }
        body = json.dumps(payload).encode()
        sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        resp = requests.post(
            f"{base}/api/webhooks/github",
            data=body,
            headers={
                "X-Hub-Signature-256": sig,
                "X-GitHub-Event": "pull_request",
                "Content-Type": "application/json",
            },
        )
        check("webhook accepted (202) with thread id", resp.status_code == 202)
        tid = resp.json()["thread_id"]
        r = wait(tid, lambda s: s["awaiting_approval"] or s["review_status"] == "failed")
        check(
            "repository details extracted",
            (r["owner"], r["repository"], r["pr_number"]) == ("acme", "demo", 7),
        )
        check("files fetched", r["changed_files"] == ["sample.py"])
        check("sandbox linter found issues", len(r["lint_errors"]["sample.py"]) > 5)
        check("AI refactor generated", r["refactored_code"]["sample.py"] == LOOP_VERSION)
        check("paused at approval checkpoint", r["next_nodes"] == ["apply_changes_node"])
        check("no commit before approval", GITHUB_STATE["commits"] == [])

        print("TEST CASE 2: feedback + refactor loop")
        resp = requests.post(
            f"{base}/api/reviews/{tid}/approve",
            json={"approved": False, "feedback": "Use list comprehensions instead of loops"},
        )
        check("rejection accepted (202)", resp.status_code == 202)
        r = wait(tid, lambda s: s["awaiting_approval"] and s["iteration_count"] == 1)
        check(
            "feedback stored", r["reviewer_feedback"] == "Use list comprehensions instead of loops"
        )
        check(
            "proposal regenerated with comprehensions",
            r["refactored_code"]["sample.py"] == COMPREHENSION_VERSION,
        )
        check("paused again", r["next_nodes"] == ["apply_changes_node"])
        check("still no commit", GITHUB_STATE["commits"] == [])

        print("TEST CASE 3: approval + GitHub commit")
        resp = requests.post(
            f"{base}/api/reviews/{tid}/approve",
            json={"approved": True},
        )
        check("approval accepted (202)", resp.status_code == 202)
        r = wait(tid, lambda s: s["review_status"] in ("completed", "failed"))
        check("workflow completed", r["review_status"] == "completed")
        check("exactly one commit", len(GITHUB_STATE["commits"]) == 1)
        check(
            "commit went to head branch", GITHUB_STATE["commits"][0]["branch"] == "feature/bad-code"
        )
        check(
            "committed approved code",
            GITHUB_STATE["commits"][0]["content"] == COMPREHENSION_VERSION,
        )
        check("fast-forward only (force=false)", GITHUB_STATE["commits"][0]["force"] is False)
        check(
            "operation id recorded in commit message",
            "Review-Operation:" in GITHUB_STATE["commits"][0]["message"],
        )
        dup = requests.post(
            f"{base}/api/reviews/{tid}/approve",
            json={"approved": True},
        )
        check("duplicate approval rejected (409)", dup.status_code == 409)
        print("EXTRA: minimal signed payload (repository URL + branch only)")
        mini = json.dumps(
            {"repository": "https://github.com/acme/demo", "branch": "feature/bad-code"}
        ).encode()
        mini_sig = "sha256=" + hmac.new(SECRET.encode(), mini, hashlib.sha256).hexdigest()
        resp = requests.post(
            f"{base}/api/webhooks/github",
            data=mini,
            headers={
                "X-Hub-Signature-256": mini_sig,
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "e2e-delivery-1",
                "Content-Type": "application/json",
            },
        )
        check("branch-only payload accepted (202)", resp.status_code == 202)
        again = requests.post(
            f"{base}/api/webhooks/github",
            data=mini,
            headers={
                "X-Hub-Signature-256": mini_sig,
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "e2e-delivery-1",
                "Content-Type": "application/json",
            },
        )
        check("redelivery de-duplicated", again.json()["status"] == "duplicate")
        print("ALL LIVE VERIFICATION CHECKS PASSED")
    finally:
        proc.terminate()
        try:
            out = proc.communicate(timeout=10)[0]
        except subprocess.TimeoutExpired:
            proc.kill()
            out = proc.communicate()[0]
        print("--- server log (tail) ---")
        print("\n".join(out.splitlines()[-12:]))
        assert "HALTED at approval checkpoint" in out, "checkpoint status was not logged"
        print("(server logged: HALTED at approval checkpoint)")
        assert "ghp_e2e_token" not in out and "sk-e2e-key" not in out, "secret leaked in logs"
        print("(no secrets found in server log)")


if __name__ == "__main__":
    main()
