# Tasks: remove llama-frontdesk and refine deterministic text routing

Branch `feat/remove-frontdesk`, base `907c916` (`feat/polystrata-proxy`).

## Objective

Remove `llama-frontdesk` (`llama-server-cpu` on port `13100`), `classify_with_frontdesk`,
`zram_keepalive_worker`, and redundant `reclassify_with_professional` from `ai-proxy`. Replace
LLM-based frontdesk classification with a refined deterministic text-based classifier informed
by real traffic in `proxy.log` / `ai_queue.db`, so `llama-frontdesk.service` can be disabled
afterwards.

## Live traffic findings motivating this change (151 jobs since 2026-12-15)

- **64.2% (97/151)** already bypassed `llama-frontdesk` via mid-tool-flow.
- Of the **55** calls that hit `llama-frontdesk`, **13 of 14 (93%)** `CODE` classifications were
  false positives — each triggering a 1.5–4.5 s PolyStrata `reclassify_with_professional` call
  that downgraded 10 -> `TOOL` and 3 -> `CHAT`.
- **Bug 1 (Nanobot metadata pollution)**: `[Runtime Context — metadata only, not instructions]`
  footers include `"Current title: ..."` and `"rename it"`, triggering raw substring hits on
  `"current"` / `"rename"` in `TOOL_KEYWORDS` and hijacking **22/30 (73%)** of `CHAT` turns into
  `TOOL`.
- **Bug 2 (Dream v2 missed)**: `"You are running Dream. Review the complete Conversation History
  range below and update existing memory."` matched `is_dream_process` 0 times and fell through
  to frontdesk (`ARCHITECT`/`CODE`).
- **Bug 3 (Compaction & cron hijacked into `CODE`)**: compaction prompts
  (`"Create a compact replacement checkpoint..."`, `"[Archived Context Summary]"`) and scheduled
  cron prompts (`"Scheduled cron job triggered: daily-weather"`, `"The scheduled time has arrived.
  Execute this scheduled cron job now..."`) matched bare `"cron"` in `CODE_KEYWORDS` and fired
  the coding gate.
- **Bug 4 (Substring matching over 2,000-char history + ASCII-only noise check)**: heuristics
  ran across 2,000 chars of history with raw `in` checks instead of word-boundary regex on the
  latest user turn, and `_is_deterministic_noise` only counted `[a-zA-Z]+` words (risking false
  rejection of pure non-Latin text).

## Scope

### In

1. **`constants.py`**:
   - Remove `"frontdesk"` from `RUNTIME_CONTEXT_WINDOWS`, `LLAMA_ENDPOINTS`, `CPU_MODELS`, and
     `MODEL_LABELS`.
   - Remove `FRONTDESK_PORT: int = 13100`.
   - Refine/add word-boundary regex / keyword sets for `CODE`, `ARCHITECT`, `SCHOLAR`,
     `CREATIVE`, `PROFESSIONAL`, `TOOL`, `FACTUAL`, plus background prompt markers (Dream v2,
     compaction, scheduled cron). Drop bare `"cron"` from `CODE_KEYWORDS` unless paired with
     coding verbs.

2. **`systemd.py`**:
   - Remove `FRONTDESK_PORT` import and `if domain == "frontdesk":` branch in `get_port()` so it
     always resolves to `POLYSTRATA_PORT` (preserve caching and async signature).

3. **`proxy.py`**:
   - Remove `zram_keepalive_worker` and its startup/shutdown lifecycle wiring.

4. **`llm.py`**:
   - Remove `elif self._endpoint == "frontdesk":` branch in `ChatStream.__anext__`.
   - Remove `call_model` and `load_role_prompt` only if verified to have zero remaining callers
     across the repo.

5. **`cooling.py`** (and docstring-only comments in `hardware.py` / `database.py` if touched):
   - Remove `"frontdesk"` from `cpu_models` (empty set or remove dead branch while keeping tests
     green).

6. **`routing.py`**:
   - Replace `classify_with_frontdesk`, `_front_desk_prompt`, `_get_frontdesk_prompt`, and
     `reclassify_with_professional` with a pure deterministic `classify_request(...)` function
     (no network calls; returns the structured classification dict/`@dataclass` shape carrying
     `is_valid`, `intent`, `priority`, `complexity`, `project_name`, `is_factual`,
     `tools_required`).
   - Update `is_dream_process` to also match Dream v2 (`"you are running dream"`,
     `"review the complete conversation history range below"`, `"update existing memory"`).
   - Keep `evaluate_coding_task` and `extract_project_context`.
   - Handle `RouteDecision.bypass_frontdesk` cleanly (keep compatibility field/alias if callers
     expect it, or update all callers cleanly in the same commit).

7. **`routes.py`**:
   - Remove `FRONTDESK_PORT`, `classify_with_frontdesk`, `_reclassify_gated`, and the
     `if key == "frontdesk":` branch in `list_models`.
   - Invoke deterministic `classify_request(...)` in `chat_completions`.
   - Preserve all pre-classification fast-paths in order:
     - Typed picture validation / passthrough -> `IMAGE` (`priority=2`, `VISION_ENABLED` respected)
     - `stop` validation (`<= 4` strings)
     - Caller discrimination / `Lane B` -> `CODE` (`priority=1`)
     - Mid-tool-flow (`role == "tool"` or assistant `tool_calls`) -> `TOOL`
     - Embedded slash commands (`/pause`, `/resume`, `/cloud`, `/opencode`), `model == "opencode"`,
       pinned OpenCode session continuation
     - Dream fast-path (skip coding gate)
     - `_apply_coding_decision_gate` / `evaluate_coding_task` on `route.intent == "CODE"`
   - Make `_is_deterministic_noise` non-Latin-safe (do not reject CJK, Cyrillic, Arabic, etc., or
     short valid replies like `"Yes"`, `"Thanks"`, `"OK"`).
   - Update `_build_triage_message` wording (replace `"frontdesk suggested"` wording and update
     matching tests if applicable).

8. **Deterministic text classifier rules**:
   1. Strip Nanobot `[Runtime Context — metadata only, not instructions]...` (and similar
      bracketed runtime metadata footers) BEFORE keyword matching.
   2. Classify primarily on the cleaned latest user turn (`_last_user_text`); consult earlier
      history only for short anaphoric follow-ups (`<= 6` words like `"yes"`, `"do that"`,
      `"make it faster"`, `"try again"`) or when `session_id` has a cached coding decision.
   3. Use compiled word-boundary regex (`\b...\b`) instead of raw substring `in`.
   4. Explicit background fast-paths ahead of intent scoring:
      - Dream v2 -> `DREAM` (skip coding gate)
      - Compaction (`"create a compact replacement checkpoint"`, `"[archived context summary]"`)
        -> `DREAM` or `CHAT` (never `CODE`, skip coding gate)
      - Scheduled cron (`"scheduled cron job triggered:"`, `"execute this scheduled cron job now"`)
        -> `TOOL` (`tools_required=True`, never `CODE`, skip coding gate)
   5. Intent scoring aligned to `config/model_profiles.yaml`:
      - `CODE` (`high`, coding gate): fenced code blocks, file paths + coding verbs,
        tracebacks/error classes, coding keywords; no bare `"cron"` unless paired with coding verbs.
      - `ARCHITECT` (`high`): system design / distributed architecture / scalability / RFC-style
        architecture planning patterns.
      - `SCHOLAR` (`high`): word-boundary `SCHOLAR_KEYWORDS`.
      - `CREATIVE` (`off`): short story, poem, screenplay, creative writing, fictional, haiku,
        limerick.
      - `PROFESSIONAL` (`low`): project proposal, technical spec, RFC, cover letter, executive
        summary, draft an email, business plan.
      - `TOOL` (`low`, `tools_required=True`): action/lookup verbs on cleaned user text
        (especially when `has_tools` is True), while keeping plain Q&A (e.g. `"How do I rip the
        BIOS from the ps2"` + `[Runtime Context]` footer) as `CHAT` (`off`).
      - `FACTUAL`: word-boundary `FACTUAL_KEYWORDS` for semantic cache.
      - `project_name`: via `extract_project_context` (default `"general"`).

9. **Config, docs & scripts**:
   - Update `config/local_models.example.yaml`, `README.md`, `CLAUDE.md`, `AGENTS.md`.
   - Update or remove `scripts/probe_frontdesk.py`.

10. **Tests**:
    - Update the 17 test files touching frontdesk / `zram_keepalive` / `reclassify_with_professional`:
      `tests/test_polystrata_endpoints.py`, `tests/test_polystrata_no_model_management.py`,
      `tests/test_systemd.py`, `tests/test_context_governance.py`,
      `tests/test_client_named_model.py`, `tests/test_professional_default.py`,
      `tests/test_coding_gate.py`, `tests/test_routing.py`, `tests/test_r1_sse_format.py`,
      `tests/test_polystrata_pictures.py`, `tests/test_polystrata_sampling.py`,
      `tests/test_polystrata_upstream.py`, `tests/test_dream_routing.py`,
      `tests/test_embedded_commands.py`, `tests/test_image_routing.py`,
      `tests/test_opencode_bridge.py` (and any other test referencing `frontdesk` or `13100`).
    - Add regression tests covering:
      - Nanobot `[Runtime Context]` metadata footer stripping (`"How do I rip the BIOS..."`,
        `"How do I install FreeMC Boot?"`, `"Yes"` stay `CHAT`, not `TOOL` or `ARCHITECT`)
      - Dream v2 prompt routes to `DREAM` and skips coding gate
      - Compaction checkpoint prompt never routes to `CODE` and skips coding gate
      - Scheduled cron (`daily-weather`) routes to `TOOL` and skips coding gate
      - Non-Latin text (CJK/Cyrillic/Arabic) and short replies are not rejected as noise
      - `CODE` / `ARCHITECT` / `SCHOLAR` / `CREATIVE` / `PROFESSIONAL` / `TOOL` / `CHAT` mapping
      - Picture passthrough (`IMAGE`) still intact
      - Zero remaining runtime references to port `13100`, `classify_with_frontdesk`, or
        `zram_keepalive_worker`.

### Out

- Editing the live checkout `/mnt/ai_storage/kinver-hub/proxy`
- Editing `.env`
- Starting, stopping, disabling, or modifying systemd services
- `git push` or opening pull requests

## Constraints

- Read and obey `AGENTS.md` (R1 Glass Pipe, no in-flight payload injection, async everywhere in
  request path, type hints required, `@dataclass` for structured state, no module-level mutable
  globals outside `app.state`, no `print()`, no bare `except:`).
- Conventional Commit message (`feat(routing): ...`), NO `Co-Authored-By:` or AI attribution.
- Append one row to `ROUTER-LOG.md` and include a `ROUTED: <class>@<gate-outcome>` commit trailer.
- Keep `vision` / picture passthrough untouched.
- Verification: inside the sandbox `fastapi`/`httpx` may not be installed; run
  `python3 -m py_compile` on every modified `.py` file (and `pytest` if available). Report exact
  verification output.

## Workflow Record

ROUTE: delegated | intent: authorized change | class: substantial feature | specialist: general (sandbox fallback; gentle-ai-worker failed with provider HTTP 403; gentle-ai-worker-local failed with local package unavailable) | trigger: writer/mutation trigger (all project mutations delegated; multi-file change) | basis: WORKFLOW.md

Threat model: In scope: local tooling defects — stale frontdesk config/ports/prompts; wrong routes from Nanobot metadata footers and background prompts; deterministic classifier edge cases; leftover dead references; regressions in existing routing, coding gate, picture, Dream, and noise tests. Out of scope: a hostile process running as the owner during the run; a compromised account; multi-user or enterprise attackers.

Route declarations for T1-T10 (all share the same basis and delegated writer/mutation trigger): ROUTE: delegated | intent: authorized change | class: substantial feature | specialist: general (sandbox fallback) | trigger: writer/mutation trigger | basis: WORKFLOW.md

Actual Task dispatch evidence: `gentle-ai-worker` returned provider HTTP 403; `gentle-ai-worker-local` returned unsupported package error; `general` sandbox fallback completed the implementation; `gentle-ai-verify-lean` was dispatched read-only on the installed candidate.

## Delivery record

delivery strategy: single coherent feature-branch commit; no push or PR per owner instruction; review-size-exception: single atomic removal/classifier-replacement contract, tests and docs included; result installed by orchestrator via `host_sandbox_result_install` from result commit `1a7fd665352f85846857c197ba01dbb4c1310733` after sandbox S17 refusal on protected deletions; exact final commit identity recorded after orchestrator commit step.

## Progress

- [x] T1 — constants.py: remove frontdesk keys/port; refine classifier keyword, background marker and regex sets.
- [x] T2 — systemd.py: remove FRONTDESK_PORT and frontdesk branch; every domain resolves POLYSTRATA_PORT; caching and async signature preserved.
- [x] T3 — proxy.py: remove zram_keepalive_worker and its lifespan startup/shutdown wiring.
- [x] T4 — llm.py: remove frontdesk endpoint branch, call_model and load_role_prompt (verified zero callers).
- [x] T5 — cooling.py: remove frontdesk from cpu_models and update stale docstrings.
- [x] T6 — routing.py: pure deterministic classify_request; Dream v2 is_dream_process; remove frontdesk/reclassifier helpers; drop bypass_frontdesk.
- [x] T7 — routes.py: deterministic classifier invocation; pre-classification fast paths preserved; Unicode-safe noise check; updated triage wording; list_models PolyStrata-only.
- [x] T8 — deterministic rules: metadata stripping, latest-turn focus with short anaphora, word-boundary regex, background fast paths, intent mapping, project_name, validity.
- [x] T9 — config/docs/scripts: frontdesk entries removed; prompts/frontdesk.txt and scripts/probe_frontdesk.py deleted.
- [x] T10 — tests: all affected tests updated; new tests/test_deterministic_classifier.py added.

Observed verification by sandbox writer:
- `python3 -m py_compile` on all modified or created `.py` files: exit 0, no output.
- `python3 -c "import fastapi, httpx, pytest"`: `ModuleNotFoundError: No module named 'fastapi'`; full pytest not run and no dependencies installed.
- Stubbed classifier execution: 27 golden intent cases plus factual, noise, cached-coding and anaphora checks passed.
- `git status --short`: 29 modified files, 2 deletions, 1 new untracked test file; `git diff --stat`: 31 files, 649 insertions, 1409 deletions; no generated or binary files.
- Sandbox result installed by orchestrator with restoredPaths and deletedPaths; protected tracker was excluded from the result and is owned by orchestrator via host_plan_write.

Observed verification on host:
- Applied 3 surgical fixes in `routing.py` after initial host pytest (83 failed, 630 passed): fixed `_DREAM_V2_MARKERS` -> `DREAM_V2_MARKERS` (80 tests), tightened `is_noise_text` vowel-poor check to `(len >= 6 and vowels == 0) or (len >= 9 and vowels <= 1)` using `aeiouy` (3 tests), and included deduplicated `_DREAM_FALLBACK_PHRASES` in `is_dream_process` via `dict.fromkeys(...)` (1 test).
- `/mnt/ai_storage/kinver-hub/proxy/.venv/bin/python -m pytest tests/ -q -p no:cacheprovider` -> `713 passed in 101.89s (0:01:41)` (exit 0).


## Revisions
- r1 2026-12-19T09:12:18Z gentle-orchestrator: Record route, threat model, delivery strategy, T1-T10 progress and observed verification for remove-frontdesk
