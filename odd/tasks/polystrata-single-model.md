# Tasks: one PolyStrata server behind ai-proxy

Tracker for `odd/tasks/polystrata-single-model/plan.md` (approved plan, r2 with C1-C8 corrections).
Branch `feat/polystrata-proxy`, base `e4e61d3`.

## Objective

Serve every task type except Front Desk from one PolyStrata server
(`http://127.0.0.1:18600/v1`, model `qwen4-35b-a3b-ud-iq4_xs`). The proxy may change only the
request parameters by task type. Front Desk stays on `llama-frontdesk`, port 13100. The proxy stays
OpenAI-compatible and keeps the Glass Pipe rule.

## Problem

The proxy still manages per-model llama.cpp services (residency, hot-swap, unload, cold start, slot
cache, GPU arm) and sends llama-only parameters (`thinking_budget_tokens`, proxy-made
`chat_template_kwargs`, six stop sequences) that PolyStrata rejects or ignores. Without this change
the proxy can start an old GPU server, send greedy-decoding parameters, and break agent requests.

## Scope

In: constants, endpoint resolution, sampling table and mode precedence, `/v1/models`, chat payloads,
picture handling, context window, client errors and retries, gate callers on `/v1/chat/completions`,
removal of model management, service unit file, docs.
Out: starting, stopping or installing services; pushing; opening a PR; deleting old units or model
files; files outside this worktree; `.env`.

## Constraints

- Glass Pipe R1: no client text or tool change; the proxy fills absent sampling fields only.
- Personal single-user PC, localhost only.
- No `print()`, type hints required, async in the request path, no bare `except:`.
- Tests first. Test interpreter `/mnt/ai_storage/kinver-hub/proxy/.venv/bin/python`.
  The sandbox worker cannot reach it (no fastapi/httpx inside the sandbox), so the sandbox records
  `py_compile` only and Tier 2 runs pytest on the host.
- One commit per work unit, conventional message, no AI attribution, no push.

Threat model: personal single-user PC, localhost services. In scope: broken agent requests, wrong
sampling values, loss of owner data, a local port exposed to the network, the proxy starting an old
GPU server by accident. Out of scope: hostile local processes, multi-user use, public exposure.

## Acceptance criteria

- S1 one PolyStrata URL constant and one model-name constant; every large-model key resolves to it;
  Front Desk never does; client-visible model names stay valid.
- S2 no start, stop, swap, unload, cold start, slot cache, GPU arm or chatter keep-alive for a large
  model; residency path removed.
- S3 one effective mode per request; full sampling set and `reasoning_effort` sent; client values win
  on direct calls and only absent fields are filled; reclassifier sampling ignored.
- S4 65,536-token window per large-model key; no strict rejection (C4); PolyStrata 400 passed on.
- S5 picture parts pass through unchanged apart from downscale; one config value disables vision and
  returns a clear 400; context counts 300 tokens per picture.
- S6 upstream 4xx maps to the client status; retry only 409, 429, 503 and obey `Retry-After`; clear
  503 when PolyStrata is down; status known before a 200 is built (C2).
- S7 reclassifier and coding gate use `/v1/chat/completions`; Front Desk keeps `/completion`.
- S8 up to four client stop strings pass; longer list gets 400; `STOP_SEQS` never reaches PolyStrata.
- S9 hand-edited profile table replaces generated profiles; generator and drift hook removed;
  `/v1/models` fixed.
- S10 `polystrata.service` added from the handoff draft, binds 127.0.0.1 explicitly, not installed.
- S11 README and AGENTS.md updated, fish switch-over and rollback on `feat/polystrata-proxy`.
- C3 gate deadline catches `TimeoutError` at 15 s and returns defaults; cancellation propagates.
- C5 also corrected: `llm.py:175-183`, `constants.py:157-168`, `systemd.py:211-218`,
  `routing.py:226`/`:635`, `hardware.py:531-538`, `prompt_cache.py:596-616`, tiers and port cache in
  `proxy.py:370-434`, the two llama-only scripts; startup job recovery kept.
- C6 dormant prompt-priming path to the old server removed.
- C7 stop strings accepted as one string or a list of up to four; longer list gets 400, no truncation.
- C8 unit binds 127.0.0.1 explicitly.

## Work units

| ID | Plan unit | Content | Status |
|---|---|---|---|
| U1a | 1 (part) | constants, `get_port`, fixed `/v1/models`, tracker | committed `9d409e6` |
| U1b | 1 + 3 (part) | hand-edited sampling table, mode precedence (C1), payload builders, stop strings (C7) | pending |
| U2 | 2 | `llm.py` chat stream, status before 200, retries, gate callers (S6, S7, C2) | pending |
| U3 | 3 | pictures, vision toggle, 300-token count, gate deadline (S5, C3, C4) | pending |
| U4 | 4 | remove model management, slot cache, GPU arm, priming, llama-only scripts (S2, C5, C6) | pending |
| U5 | 5 | `polystrata.service`, README/AGENTS.md docs (S10, S11, C8) | pending |

## Log

| Unit | Route | Writer | Trigger | Checks | Commit |
|---|---|---|---|---|---|
| U1a | delegated | gentle-ai-worker | multi-file implementation | `py_compile` only (sandbox has no proxy deps); host pytest pending | `9d409e6` |


## Revisions
- r1 2026-12-14T19:24:20Z gentle-orchestrator: create ODD tracker for the PolyStrata single-model change
