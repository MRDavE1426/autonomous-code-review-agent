# Verification Report

Updated 2026-11-22 after the audit fixes and macOS sandbox compatibility fix (see `docs/AUDIT_RESPONSE.md`). The latest verification ran on macOS with Python 3.14.6; the earlier report was produced with Python 3.12.3.

## 0. Latest run (post-audit)
| Check | Result |
|---|---|
| `python -m pytest` | **120 passed** |
| `python scripts/e2e_local.py` (real uvicorn, local fake GitHub/OpenAI) | all three brief scenarios passed, including feedback reroute, approval checkpoint, single atomic write, branch-only signed webhook, and redelivery de-duplication |
| `black --check .` / `flake8 app tests scripts main.py` / `git diff --check` | clean |
| Mac local sandbox | parser and lint checks passed after skipping unsupported macOS `RLIMIT_AS`; CPU/file-size limits and process timeouts remain active |
| Not verified | Docker build/run (daemon unavailable), live GitHub/OpenAI, project-specific regression CI, `uvicorn --reload` smoke test |

## 1. Requirement checklist (PDF brief)
| # | Requirement (PDF section) | Status | Where / evidence |
|---|---|---|---|
| 1 | State schema with pr_url, code_contents, lint_errors, refactored_code, is_approved, reviewer_feedback, history (2.1) | Done | `app/graph/state.py` |
| 2 | fetch_pr_node, lint_code_node, propose_refactor_node, apply_changes_node (2.1) | Done | `app/graph/nodes.py` (+ validate_refactor_node, approval_gate_node) |
| 3 | Persistent checkpointer, SqliteSaver (2.2) | Done | `app/graph/workflow.py`; `test_state_persists_in_sqlite_across_restart` |
| 4 | interrupt_before=["apply_changes_node"] (2.2) | Done | `workflow.py` `compile(...)`; Test Case 1 |
| 5 | Feedback written to state, thread rolled back, re-route to propose_refactor_node (2.2) | Done | `review_service._rollback_and_fork` (checkpoint fork); `test_rejection_forks_from_checkpoint_before_refactor_node` |
| 6 | @tool run_linter_tool writing temp file, black --check / flake8 via subprocess (2.3) | Done | `app/tools/linter_tool.py` |
| 7 | POST /api/webhooks/github (2.4) | Done | `app/api/webhooks.py` (HMAC, event validation) |
| 8 | POST /api/reviews/{thread_id}/approve (2.4) | Done | `app/api/reviews.py` |
| 9 | pytest: rollback assertions + lint tool isolation on bad code (2.5) | Done | `tests/test_graph.py`, `tests/test_linter.py`, `tests/test_advanced.py` |
| 10 | app/, tests/, configs layout (3.1) | Done | repo tree |
| 11 | .env + .env.example, no secrets in code (3.2) | Done | `.env.example`; `.env` is git-ignored |
| 2b | Linter stdout/errors returned into graph state (2.3) | Done | `lint_results` + `lint_errors` in state; `test_linter_stdout_and_stderr_are_stored_in_graph_state` |
| 3b | Resume interrupted workflows after restart | Done | `resume_interrupted_reviews` (runs at startup); `test_interrupted_workflows_resume_after_restart` |
| 12 | At least 8 git commits (3.3) | Done | see `git log` |
| 13 | Test Case 1 / 2 / 3 (4), incl. payload with only repository URL + branch name | Done (mocked externals) | section 6; `tests/test_webhook_branch.py` |
| 14 | `uvicorn main:app --reload` (4) | Done | root `main.py` shim; smoke-tested with --reload |
| 15 | OpenAPI spec file (5) | Done | `openapi.json` (regenerate: `python scripts/export_openapi.py`) |
| 16 | README with config, keys, test commands (5) | Done | `README.md` |
| 17 | GitHub repository link (5) | **Needs you** | push the repo and paste URL in README |
| 18 | Run against real GitHub + OpenAI | **Needs you** | not executed here |
| 19 | Docker build/run/persistence verification | **Needs you** | no Docker in this environment |

## 2. Implemented file mapping
`app/main.py` app + lifespan config validation | `app/api/{webhooks,reviews}.py` endpoints | `app/graph/{state,nodes,routing,workflow}.py` LangGraph | `app/services/{github,llm,refactor,review}_service.py` | `app/tools/linter_tool.py` | `app/config/settings.py` | `tests/` | `scripts/` | `Dockerfile`, `Dockerfile.sandbox`, `docker-compose.yml`, `.dockerignore`

## 3. LangGraph architecture
`START -> fetch_pr_node -> lint_code_node -> propose_refactor_node -> validate_refactor_node -> approval_gate_node -> [interrupt_before apply_changes_node]`
approve -> `apply_changes_node -> END`; reject -> fork from checkpoint before `propose_refactor_node` (loop, max `MAX_REVIEW_ITERATIONS`); failure / empty PR -> `END`.

## 4. Human approval workflow
Pause (`awaiting_approval: true`) -> reviewer decision -> approve resumes same thread and commits to head branch; reject stores feedback, keeps rejected proposal in history, increments iteration, rolls back + regenerates, pauses again. Duplicate decision 409, unknown thread 404, reviewer not allowed 403, bad/missing key 401, rejection without feedback is accepted (feedback is optional per the brief; a default instruction is used). `apply_changes_node` re-checks explicit approval and refuses to write otherwise.

## 5. API endpoints
POST /api/webhooks/github | GET /api/reviews/{thread_id} | POST /api/reviews/{thread_id}/approve | GET /health

## 6. Test execution results
`pytest`: **84 passed** (external APIs mocked, no real commits)

| File | Result |
|---|---|
| `tests/test_advanced.py` | 8 passed |
| `tests/test_api.py` | 17 passed |
| `tests/test_github.py` | 19 passed |
| `tests/test_graph.py` | 25 passed |
| `tests/test_linter.py` | 8 passed |
| `tests/test_webhook_branch.py` | 7 passed |
Live check `python scripts/e2e_local.py` (real uvicorn + local fake GitHub/OpenAI servers):

      [PASS] webhook accepted (202) with thread id
      [PASS] repository details extracted
      [PASS] files fetched
      [PASS] sandbox linter found issues
      [PASS] AI refactor generated
      [PASS] paused at approval checkpoint
      [PASS] no commit before approval
      [PASS] rejection accepted (202)
      [PASS] feedback stored
      [PASS] proposal regenerated with comprehensions
      [PASS] paused again
      [PASS] still no commit
      [PASS] approval accepted (202)
      [PASS] workflow completed
      [PASS] exactly one commit
      [PASS] commit went to head branch
      [PASS] committed approved code
      [PASS] duplicate approval rejected (409)
    ALL LIVE VERIFICATION CHECKS PASSED
    (server logged: HALTED at approval checkpoint)
    (no secrets found in server log)

## 7. Docker verification
**Not performed** (Docker CLI is present, but the daemon was unavailable). Files provided: non-root user, `/data` volume for SQLite, no secrets in image, read-only root FS, cap_drop ALL, mem/cpu/pids limits. Run `docker compose up --build` and `curl localhost:8000/health` to verify.

## 8. Git commit history
```
eb970df chore: scaffold project layout, pinned requirements and env template
5a67d9c feat(config,github): validated settings, secret-redacting logs and GitHub REST service
91d8825 feat(state): typed ReviewState schema with append-only history
38e7c34 feat(tools): sandboxed @tool linter (AST + black --check + flake8)
6acafc0 feat(ai): ChatOpenAI service and validated refactoring engine with retries
c1f1454 feat(graph): StateGraph workflow, routing, SqliteSaver checkpointer and interrupt_before gate
4d0c3df feat(api): webhook receiver, review/approval endpoints, health check and app entry
98198b0 test: linter sandbox and GitHub service tests with mocked HTTP
47a59a0 test(graph): routing, rollback, HITL gate, persistence and safety tests
503417d build: Docker (non-root, volume, limits), sandbox image, compose, openapi export, live e2e script
9ef2173 style: black formatting and unused import cleanup (flake8 clean)
96b6d2f docs: README with setup, API, workflow, testing and Docker instructions
9a75e56 style: remove last unused import (flake8 clean)
af1616f feat(sandbox): network isolation via unshare, isolation report, configurable line length
91df114 feat(hitl): true checkpoint rollback fork on rejection, supersede stale PR threads, halt logging
736aa99 feat(api): optional X-API-Key protection for review endpoints
505d8e3 test: rollback fork, supersede, API key, sandbox isolation; add webhook sender script
32a6512 docs: README updates (rollback, auth, sandbox isolation, repo placeholder)
```
Commits were made while building in this session; author identity is a placeholder (see README / hand-over notes to rewrite it).

## 9. Remaining limitations
Only .py files; one commit per file (contents API); Docker sandbox mode and Compose untested here; reviewer identity is self-declared plus optional shared API key; an already-running workflow cannot be cancelled when superseded; real GitHub/OpenAI never exercised.

## 10. Run locally
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill GITHUB_TOKEN, GITHUB_WEBHOOK_SECRET, OPENAI_API_KEY
uvicorn main:app --reload
pytest
```
