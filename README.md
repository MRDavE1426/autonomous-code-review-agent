# Autonomous Code Review & Refactoring Agent (LangGraph)

- **Repository**: [Insert URL]

An AI agent that receives GitHub Pull Request webhooks, lints the changed Python files in a
sandbox, asks an LLM for a refactor, **pauses for a human decision**, loops on reviewer
feedback and only then commits the approved code to the PR branch.

## Problem statement
Teams want automated PR review and refactoring, but an agent must never write to a repository
without human sign-off. This project orchestrates the whole flow as a stateful LangGraph
machine with persistent checkpoints and an `interrupt_before` approval gate.

## Features
- GitHub webhook ingestion with HMAC (`X-Hub-Signature-256`) validation
- GitHub REST integration: pagination, rate-limit/auth/timeout handling, head-branch commits
- Custom `@tool` linter sandbox: AST syntax check + `black --check` + `flake8` (code is never executed)
- LLM refactoring (LangChain `ChatOpenAI`) with validation + retries (no removed functions, no new dependencies, no placeholders)
- Human-in-the-loop: `interrupt_before=["apply_changes_node"]`, reject-with-feedback loop, max-iteration limit
- **True checkpoint rollback**: a rejection forks the thread from the checkpoint taken before `propose_refactor_node` (full history preserved)
- A new push to the same PR supersedes its still-pending review thread
- Optional `X-API-Key` protection (`REVIEW_API_TOKEN`) for `/api/reviews/*`; HMAC for the webhook
- Sandbox: no shell, timeouts, rlimits, scrubbed env and a network-less namespace (`unshare -rn`) when the host allows it; Docker mode with `--network none`
- Persistent state and full chronological history in SQLite (`SqliteSaver`), resumable after restart
- Multiple files per PR handled independently; originals kept separate from proposals
- Duplicate-decision (409), unknown thread (404), unauthorised reviewer (403) protection

## Architecture
```
GitHub PR -> Webhook -> FastAPI -> LangGraph
fetch_pr_node -> lint_code_node -> propose_refactor_node -> validate_refactor_node
   -> approval_gate_node ==[interrupt_before apply_changes_node]== HUMAN
        approve -> apply_changes_node -> GitHub commit -> END
        reject  -> save feedback, iteration+1 -> propose_refactor_node (loop, max N)
```
| Path | Purpose |
|---|---|
| `app/main.py`, `main.py` | FastAPI app (`main.py` is a shim so `uvicorn main:app` works) |
| `app/api/webhooks.py`, `reviews.py` | REST endpoints |
| `app/graph/{state,nodes,routing,workflow}.py` | LangGraph state, nodes, edges, compiled graph |
| `app/services/` | `github_service`, `llm_service`, `refactor_service`, `review_service` |
| `app/tools/linter_tool.py` | `run_linter_tool` (`@tool`) |
| `app/config/settings.py` | validated settings, secret-redacting logs |
| `scripts/` | `e2e_local.py` (live check), `export_openapi.py` |

## Technology stack
Python 3.12, LangGraph, LangChain / langchain-core / langchain-openai, OpenAI API, GitHub REST API,
FastAPI, Uvicorn, Pydantic, SQLite (`langgraph-checkpoint-sqlite`), Black, Flake8, Pytest, Docker, python-dotenv.

## Installation
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then fill in the secrets
```

## Configuration (`.env`)
| Variable | Required | Notes |
|---|---|---|
| `GITHUB_TOKEN` | yes | PAT with contents read/write on the target repo |
| `GITHUB_WEBHOOK_SECRET` | yes | same secret as in the GitHub webhook settings |
| `OPENAI_API_KEY` | yes | |
| `OPENAI_MODEL` | no | default `gpt-4o-mini` |
| `DATABASE_PATH` | no | default `data/reviews.db` |
| `LOG_LEVEL` | no | default `INFO` |
| `MAX_REVIEW_ITERATIONS` / `MAX_REFACTOR_RETRIES` | no | defaults 3 / 2 |
| `SANDBOX_MODE` | no | `local` (default) or `docker` |
| `REVIEW_API_TOKEN` | no | if set, `/api/reviews/*` require header `X-API-Key` |
| `LINT_MAX_LINE_LENGTH` | no | default 88 (Black + Flake8) |
| `ALLOW_UNSIGNED_WEBHOOKS` | no | **dev only**, default `false`; accept webhooks without a signature header (a wrong signature is still refused) |
| `ALLOWED_REVIEWERS` | no | comma list; empty = anyone may decide |
| `AGENT_BOT_LOGIN` | no | GitHub login of the token owner; its own pushes are ignored (prevents review loops) |

The server refuses to start if a required variable is missing. Secrets are redacted from logs.

## GitHub API setup
1. Create a fine-grained token (or classic PAT with `repo`) -> `GITHUB_TOKEN`. Needs **Contents: read & write** and **Pull requests: read**.
2. Repo -> Settings -> Webhooks -> Add webhook: Payload URL `https://<public-host>/api/webhooks/github`,
   Content type `application/json`, Secret = `GITHUB_WEBHOOK_SECRET`, event **Pull requests**.
   For local dev expose port 8000 with a tunnel (e.g. `ngrok http 8000`).
3. Commits go to the PR **head branch** (forks need push access to the fork).

## OpenAI API setup
Create a key at platform.openai.com -> `OPENAI_API_KEY`; choose a model with `OPENAI_MODEL`.

## Run
```bash
uvicorn main:app --reload          # as in the brief
# or: uvicorn app.main:app --host 0.0.0.0 --port 8000
```
Swagger UI: http://localhost:8000/docs

## API
| Method & path | Description |
|---|---|
| `POST /api/webhooks/github` | validates signature + event, starts a thread, returns `202 {thread_id, status}`. Accepts full GitHub PR payloads **or** a minimal `{"repository": "https://github.com/OWNER/REPO", "branch": "my-branch"}` (the open PR for that branch is looked up via the GitHub API) |
| `GET /api/reviews/{thread_id}` | status, lint errors, original/refactored code, diffs, history |
| `POST /api/reviews/{thread_id}/approve` | submit decision, resume thread (`202`) |
| `GET /health` | health + config validity |

Approve: `{"approved": true, "feedback": null, "reviewer": "reviewer_name"}`
Reject: `{"approved": false, "feedback": "Use list comprehensions instead of loops", "reviewer": "reviewer_name"}`
(feedback is optional as in the brief; a rejection without it gets a default "produce a different, improved refactor" instruction). Errors: 401 bad signature, 400 wrong event, 403 reviewer not allowed,
404 unknown thread, 409 not awaiting a decision (duplicate), 422 invalid payload.
On startup the server resumes workflows that a crash/restart interrupted (threads waiting for a human are left alone).

## Approval workflow
1. Webhook -> thread created, graph runs fetch -> lint -> refactor -> validate -> approval gate and **pauses** (`awaiting_approval: true`).
2. `GET /api/reviews/{id}` shows the diff. Reviewer posts a decision.
3. **Reject**: feedback saved, rejected proposal kept in `history`, `iteration_count+1`, graph routes back to `propose_refactor_node` (feedback + previous proposal go into the prompt), validates and pauses again. After `MAX_REVIEW_ITERATIONS` rejections the review is closed (`rejected`).
4. **Approve**: the same thread resumes, `apply_changes_node` re-verifies approval and commits each valid changed file to the head branch (aborts on conflicts if the file changed since the review began), status `completed`.

Quick manual demo:
```bash
curl -s localhost:8000/api/reviews/<thread_id>
curl -s -X POST localhost:8000/api/reviews/<thread_id>/approve -H 'content-type: application/json' \
  -d '{"approved": false, "feedback": "Use list comprehensions instead of loops", "reviewer": "me"}'
curl -s -X POST localhost:8000/api/reviews/<thread_id>/approve -H 'content-type: application/json' \
  -d '{"approved": true, "feedback": null, "reviewer": "me"}'
```

## Testing
```bash
pytest                       # 84 tests, all external APIs mocked, no real commits
python scripts/e2e_local.py  # real uvicorn + local fake GitHub/OpenAI servers, runs the 3 brief test cases over HTTP
python scripts/export_openapi.py   # regenerates openapi.json
python scripts/send_mock_webhook.py --repo-url https://github.com/OWNER/REPO --pr 1 --branch my-branch   # Test Case 1 against a running server
```
Covers: syntax errors, linter failures, GitHub failures, OpenAI failures, SQLite persistence across restart,
duplicate approval, invalid LLM output, retry limits, rollback routing and unauthorised write prevention.

## Docker
```bash
docker compose up --build        # app on :8000, SQLite volume `review_data`, non-root, limits, no secrets in image
docker compose --profile build-sandbox build sandbox   # optional image for SANDBOX_MODE=docker
```
The app container runs as UID 10001, read-only root FS, all capabilities dropped, 512 MB / 1 CPU.
`SANDBOX_MODE=docker` runs each lint in a throw-away container with `--network none`, `--read-only`,
`--cap-drop ALL`, 256 MB, 0.5 CPU, pids limit (requires the Docker CLI/socket, so use it when the app runs on a host).
Inside Compose the default `local` mode is used: linters run as restricted subprocesses (no shell, timeouts, rlimits, scrubbed env)
and never execute the submitted code.

## Limitations
- Only `.py` files are reviewed; deleted/binary files are skipped. Files over 1 MB cannot be read via the contents API.
- One commit per file (GitHub contents API), not a single atomic commit.
- `SANDBOX_MODE=docker` needs Docker access on the host; `local` mode has no network namespace isolation (the linters never run user code).
- Review endpoints use a single shared `REVIEW_API_TOKEN` plus the optional `ALLOWED_REVIEWERS` name list (reviewer name is self-declared); use a gateway/SSO for per-user identity in production.
- A run that is already executing when a newer push arrives cannot be cancelled; only threads waiting for approval are superseded.
- Reviewer decisions are processed in the background; poll `GET /api/reviews/{id}` for progress.
- Not run against real GitHub/OpenAI in this repository's automated verification (see tests: mocked and local fake servers).

## Windows notes
Use PowerShell: `python -m venv .venv`, `.venv\Scripts\Activate.ps1` (if blocked: `Set-ExecutionPolicy -Scope Process Bypass`),
`pip install -r requirements.txt`, `copy .env.example .env`. Network-namespace isolation (`unshare`) is Linux-only; on Windows the
linter uses the restricted-subprocess mode. Use Docker/WSL2 for the strongest isolation.
