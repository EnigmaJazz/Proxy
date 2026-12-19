# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

`AGENTS.md` is the code-review contract (consumed by the `gga` pre-commit hook) and holds the hard rules (R1 Glass Pipe, no in-flight payload injection, async-only request path, no module-level mutable globals, no `print()`, no bare `except:`). Read it before changing request-path code. This file only adds what it doesn't cover.

## What this is

An OpenAI-compatible proxy (`POST /v1/chat/completions`, `GET /v1/models`, `GET /health`) that fronts ONE PolyStrata large-model server (`http://127.0.0.1:18600/v1`, model `qwen4-35b-a3b-ud-iq4_xs`) for every task. Classification is deterministic and local (`routing.classify_request`): compiled word-boundary rules on the cleaned latest user turn, with fast paths for Dream v2, compaction and scheduled cron. Only request parameters vary by task type. The proxy no longer hot-swaps models, starts or stops services, or arms the GPU. It still queues background work in SQLite, manages cooling, and can hand a request to a headless `opencode serve` backend. Python 3.14, FastAPI, uvloop; it listens on `0.0.0.0:13000` (the listen host and port are set in `proxy.py`'s `uvicorn.run` call).

## Commands

All Python runs from the repo-local venv. The repo is flat (no package directory, no `pyproject.toml`); modules import each other by bare name from the repo root.

```bash
.venv/bin/python proxy.py                                # run the server (uvicorn + uvloop, port 13000)
.venv/bin/python -m pytest tests/ -v                     # full suite
.venv/bin/python -m pytest tests/test_routing.py -v      # one file
.venv/bin/python -m pytest tests/test_routing.py -k name # one test
```

- There is no hosted CI. Run the tests locally.
- Async tests must use `@pytest_asyncio.fixture` (strict mode), not plain `@pytest.fixture`.
- `tests/conftest.py` stubs `flashrank`, swaps `Database` and the other heavy dependencies for no-ops *before* `import proxy`, and disables the lifespan, then drives the real app through `httpx.ASGITransport`. Use its fixtures instead of building your own app. An autouse fixture shrinks the bridge's `_IDLE_GRACE_S` (45s in production) so scripted streams finish quickly.
- Machine-specific paths live in `local_config.py` (git-ignored). Copy `local_config.example.py` to create it. Code must fall back to generic defaults when it is absent. `ai-proxy.service` is a template with `__PLACEHOLDER__` values.

## Architecture

Request flow: `proxy.py` (FastAPI app, `AppState`, lifespan, background workers) → `routes.py` (`chat_completions` plus slash-style embedded commands like `/pause`, `/resume`, `/cloud`, `/opencode`) → `routing.py` (`resolve_route_for_lane_a`, the deterministic `classify_request`, `ROUTE_MAP`, `RouteDecision`) → `llm.py` (`open_chat_stream` / `stream_llm` / `call_llm`, status-first upstream open and retries on 409/429/503) → the model service.

Pieces that span several files:

- **Lifespan and shared state.** `proxy.py` builds `AppState` and wires `Database`, `SystemdController`, `CoolingStateMachine`, the hardware monitor and the hand-edited sampling table (`SamplingTable`). It also starts `queue_worker`; the retired ZRAM keepalive and idle-cleanup workers are gone. Per-request state belongs on the request and shared state on `app.state.*`. The module-level globals that exist are the documented carve-outs in `AGENTS.md`.
- **Model routing.** `systemd.py` only resolves ports (`get_port`); it has no service lifecycle. `hardware.py` keeps sensors, metrics, thermal shutdown and notifications. `cooling.py` writes CPU/GPU IPC files for the fans. There is no prompt priming.
- **Model profiles.** `profile_loader.py` loads the hand-edited sampling table from `config/model_profiles.yaml`. There is no generator and no drift hook.
- **PolyStrata unit.** `polystrata.service` is the systemd unit template for the large-model server; it is not installed or enabled by code.
- **Outbound-copy mutations.** `context_governance.py`, the date stamp in `routes.py` (`_inject_current_datetime`), and `search_enrichment.py` may change only the outbound model copy. Never change the client's stored conversation or the DB audit copy. Each has an `X-Proxy-*: off` per-request opt-out. These are the only sanctioned exceptions to the Glass Pipe rule. New exceptions need an explicit carve-out in `AGENTS.md`.
- **opencode bridge.** `opencode_bridge.py` is the core: it handles `model: "opencode"`, `/opencode`, and queue-worker escalation. `opencode_backends.py` is the transport abstraction. Bridge v4 leaves ONE transport: `SecureBackend`, the systemd-owned secure-opencode server on `127.0.0.1:4096` (stateless; it never spawns or recycles a server — `ensure_opencode_serve` is a health probe only, and the server's own `opencode-perm` resolves permission prompts out-of-band). `OPENCODE_BACKEND` no longer selects a transport; it is read once at import to warn an operator still setting a retired value (`serve`, `openchamber`).
- **Native web search.** `tools/web_search.py` runs SearXNG → Trafilatura → FlashRank. The `tools/` package shadows the legacy `tools.py`, which is kept for reference only.
- **Constants.** Endpoints, hardware limits and field sets live in `constants.py`. Add new ones there, not inline, and use `get_logger(name)` from it for logging.
- **Persistence.** `ai_queue.db` (SQLite, job queue and stream chunks) plus `background_queue.json` and `recovery_state.json` for restart recovery. All are git-ignored runtime state.
- **Tests and operator CLIs.** The single-server change has a dedicated test set `tests/test_polystrata_*.py` (endpoints, sampling, upstream, agents, pictures, no-model-management, service file), and `scripts/` holds operator helper CLIs only — no llama model tools remain.

## Workflow conventions

- Conventional commits: `type(scope): subject`. No `Co-Authored-By` or AI attribution trailers (AGENTS.md rule 8).
- After each routed task, append a row to `ROUTER-LOG.md` and add a `ROUTED: <class>@<gate-outcome>` trailer to the commit (recipe in `AGENTS.md` → "Task routing").
- New code paths need a regression test (rule 7).
- Design history lives in `openspec/` (specs, changes) and `docs/brainstorms/` (R1–R10 violations, R19 fix background).
- `AGENTS.md`'s module map writes some paths as `proxy/…`. That is stale. The files sit at the repo root.
