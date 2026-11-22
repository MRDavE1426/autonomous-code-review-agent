# Autonomous Code Review & Refactoring Agent (LangGraph)

- **Repository**: [Insert URL]  <!-- TODO before submitting: paste your GitHub repository link here -->

An AI agent that receives GitHub Pull Request webhooks, lints the changed Python files in a
sandbox, asks an LLM for a refactor, **pauses for a human decision**, loops on reviewer
feedback and only then commits the approved code to the PR branch.

## Problem statement
Teams want automated PR review and refactoring, but an agent must never write to a repository
without human sign-off. This project orchestrates the whole flow as a stateful LangGraph
machine with persistent checkpoints and an `interrupt_before` approval gate.

## Features
- GitHub webhook ingestion with HMAC (`X-Hub-Signature-256`) validation
- GitHub REST integration: pagination, rate-limit/auth/timeout handling, **atomic single-commit write-back** (Git Data API, fast-forward only, bound to the reviewed head commit)
- Custom `@tool` linter sandbox: AST syntax check + `black --check` + `flake8` (code is never executed)
- LLM refactoring (LangChain `ChatOpenAI`) with validation + retries (no removed functions, no new dependencies, no placeholders)
- Human-in-the-loop: `interrupt_before=["apply_changes_node"]`, reject-with-feedback loop, max-iteration limit
- **True checkpoint rollback**: a rejection forks the thread from the checkpoint taken before `propose_refactor_node` (full history preserved)
- A new push to the same PR supersedes its still-pending review thread
- Per-person API keys (`REVIEW_API_KEYS`) for `/api/reviews/*`: the approver identity comes from the key, not the request body; HMAC for the webhook
- Write-back gate: a draft that fails lint/validation (or hits a linter error) can never be approved or written; behaviour changes are flagged `unverified`
- Sandbox: no shell, timeouts, rlimits, scrubbed env and a network-less namespace (`unshare -rn`) when the host allows it; Docker mode with `--network none`
- Persistent state and full chronological history in SQLite (`SqliteSaver`), resumable after restart
- Multiple files per PR handled independently; originals kept separate from proposals
- Duplicate-decision (409), stale-draft (409), unknown thread (404), unauthorised reviewer (403) protection
- Durable webhook de-duplication (`X-GitHub-Delivery`) and durable supersede of older runs of the same PR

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
| `LLM_BASE_URL` | no | OpenAI-compatible provider endpoint; for Groq use `https://api.groq.com/openai/v1` and set `OPENAI_API_KEY` to your Groq key |
| `DATABASE_PATH` | no | default `data/reviews.db` |
| `LOG_LEVEL` | no | default `INFO` |
| `MAX_REVIEW_ITERATIONS` / `MAX_REFACTOR_RETRIES` | no | defaults 3 / 2 |
| `SANDBOX_MODE` | no | `local` (default) or `docker` |
| `REVIEW_API_KEYS` | no | `alice:<key>,bob:<key>` (keys 8+ chars). Each key is one reviewer identity; `/api/reviews/*` (read **and** decide) then require `X-API-Key` |
| `REVIEW_API_TOKEN` | no | single shared key (proves possession of the key only; actor is recorded as `shared-api-token`) |
| `REQUIRE_AUTH` | no | `true` = refuse to start without `REVIEW_API_KEYS`/`REVIEW_API_TOKEN` (**set this in any deployment**) |
| `REQUIRE_DRAFT_REVISION` | no | `true` = decisions must carry the `draft_revision` returned by `GET`; stale drafts get 409 |
| `STRICT_BEHAVIOR_CHECK` | no | `true` = only formatting-only (AST-identical) changes may be written back |
| `SANDBOX_REQUIRE_ISOLATION` | no | `true` = lint results become an infrastructure error when no network namespace is available |
| `LINT_MAX_LINE_LENGTH` | no | default 88 (Black + Flake8) |
| `ALLOW_UNSIGNED_WEBHOOKS` | no | **dev only**, default `false`; accept webhooks without a signature header (a wrong signature is still refused) |
| `ALLOWED_REVIEWERS` | no | comma list of identities from `REVIEW_API_KEYS`; empty = any authenticated key. Startup fails if set without `REVIEW_API_KEYS` |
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
For Groq, use `LLM_BASE_URL=https://api.groq.com/openai/v1`, set `OPENAI_API_KEY` to your Groq key,
and choose an active Groq model in `OPENAI_MODEL` (for example `openai/gpt-oss-120b`).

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

### Decision bodies (exactly as in the brief)
```json
{"approved": true}
{"approved": false, "feedback": "Use list comprehensions instead of loops"}
```
`feedback` is optional (a rejection without it gets a default "produce a different, improved refactor" instruction).
The reviewer is **not** part of the contract: it is derived from the authenticated `X-API-Key`. Two optional fields exist:
`reviewer` (an unverified display label, stored as `claimed_reviewer`; in open dev mode it is also used as the actor name) and
`draft_revision` (copy it from `GET`; if the draft changed since you looked, the decision is refused with 409).

`GET /api/reviews/{id}` also returns `approvable` / `approval_blockers` (why a draft cannot be written, e.g. lint still failing),
per-file `validation_results[...].behavior_status` (`ast_equivalent` or `unverified`) with `behavior_warnings`, and `source_coverage`
(files that were fetched, unreadable or skipped).

Errors: 401 bad signature / missing API key, 400 wrong event, 403 reviewer not allowed, 404 unknown thread, 409 not awaiting a decision
(duplicate), stale draft, draft not approvable, or ambiguous branch (several open PRs), 422 invalid payload.
On startup the server resumes workflows that a crash/restart interrupted (threads waiting for a human are left alone).

### Sending the webhook yourself (signed)
```bash
export GITHUB_WEBHOOK_SECRET=...   # same value as in .env
BODY='{"repository":"https://github.com/OWNER/REPO","branch":"my-branch"}'
SIG="sha256=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$GITHUB_WEBHOOK_SECRET" | sed 's/^.* //')"
curl -s -X POST localhost:8000/api/webhooks/github \
  -H "Content-Type: application/json" -H "X-GitHub-Event: pull_request" \
  -H "X-Hub-Signature-256: $SIG" -d "$BODY"
# or: python scripts/send_mock_webhook.py --repo-url https://github.com/OWNER/REPO --branch my-branch --minimal
```

## Approval workflow
1. Webhook -> thread created, graph runs fetch -> lint -> refactor -> validate -> approval gate and **pauses** (`awaiting_approval: true`).
2. `GET /api/reviews/{id}` shows the diff. Reviewer posts a decision.
3. **Reject**: feedback saved, rejected proposal kept in `history`, `iteration_count+1`, graph routes back to `propose_refactor_node` (feedback + previous proposal go into the prompt), validates and pauses again. After `MAX_REVIEW_ITERATIONS` rejections the review is closed (`rejected`).
4. **Approve**: the same thread resumes, `apply_changes_node` re-verifies approval and publishes **all** approved files as ONE commit on the head branch, status `completed`. Nothing is written unless every changed file passed validation, the PR is still open and the branch head is still exactly the commit the reviewer saw (otherwise status `failed`, zero commits). The commit message carries a `Review-Operation:` id so a retry after a crash/timeout recognises an already-landed write instead of duplicating it.

Quick manual demo:
```bash
curl -s localhost:8000/api/reviews/<thread_id>
curl -s -X POST localhost:8000/api/reviews/<thread_id>/approve -H 'content-type: application/json' \
  -d '{"approved": false, "feedback": "Use list comprehensions instead of loops"}'
curl -s -X POST localhost:8000/api/reviews/<thread_id>/approve -H 'content-type: application/json' \
  -d '{"approved": true}'
```

## Testing
```bash
pytest                       # all external APIs mocked, no real commits
python scripts/e2e_local.py  # real uvicorn + local fake GitHub/OpenAI servers, runs the 3 brief test cases over HTTP
python scripts/export_openapi.py   # regenerates openapi.json
python scripts/send_mock_webhook.py --repo-url https://github.com/OWNER/REPO --pr 1 --branch my-branch   # Test Case 1 against a running server
```
Covers: syntax errors, linter failures, GitHub failures, OpenAI failures, SQLite persistence across restart,
duplicate approval, invalid LLM output, retry limits, rollback routing and unauthorised write prevention, plus
`tests/test_audit_fixes.py`: the literal brief payloads, identity from API keys, stale-draft binding, lint-failing and
behaviour-changing drafts, atomic/idempotent write-back (moved head, closed PR, uncertain responses), webhook
de-duplication and supersede races, partial-read coverage, and a real no-network check of the sandbox.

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
  Files that are eligible but unreadable are reported in `source_coverage.unreadable` (and fail the review if none can be read).
- **Behaviour preservation is not proven.** Only AST-identical (formatting-only) changes are provably safe. Anything else is
  shown as `behavior_status: unverified` with warnings, plus blocking checks for removed/renamed definitions, changed
  signatures/decorators/bases and new dependencies. The human approval is the real gate; run your project's CI against the
  branch after the commit. `STRICT_BEHAVIOR_CHECK=true` restricts automatic write-back to formatting-only changes.
- Authentication is API-key based. Keys map to people, but there is no SSO and no per-repository authorisation; put the
  service behind your gateway for that, and always set `REQUIRE_AUTH=true` outside local development.
- `SANDBOX_MODE=docker` needs Docker access on the host. In `local` mode the boundary is a network namespace
  (`unshare -rn`) plus rlimits; when the host cannot provide the namespace the mode reports `local(rlimits-only)`, `/health`
  shows `sandbox_isolation_degraded: true`, and `SANDBOX_REQUIRE_ISOLATION=true` turns that into a hard failure. The linters
  never execute submitted code, and parsing happens inside the same sandbox.
- On macOS, local mode applies CPU and file-size limits, but the OS does not support the address-space limit used on Linux.
  Use `SANDBOX_MODE=docker` when a memory limit is required.
- A run that is already executing when a newer push arrives is not interrupted, but a durable marker closes it as `superseded`
  as soon as it finishes, so it can never wait for a human or be written. Decision locking is process-local (single server process).
- Reviewer decisions are processed in the background; poll `GET /api/reviews/{id}` for progress.
- Not run against real GitHub/OpenAI or a Docker daemon in this repository's automated verification (mocked and local fake servers only).

## Windows notes
Use PowerShell: `python -m venv .venv`, `.venv\Scripts\Activate.ps1` (if blocked: `Set-ExecutionPolicy -Scope Process Bypass`),
`pip install -r requirements.txt`, `copy .env.example .env`. Network-namespace isolation (`unshare`) is Linux-only; on Windows the
linter uses the restricted-subprocess mode. Use Docker/WSL2 for the strongest isolation.
