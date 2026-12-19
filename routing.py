"""
routing.py - Lane A/B dispatch, deterministic classification & loop detection.

This module is the brain of the proxy's request routing. It decides which
model should handle a given request based on GPU availability.

Key responsibilities:
- **Lane discrimination**: IDE keys (``sk-ide-pass`` header) → Lane B,
  everything else → Lane A.
- **Deterministic classification**: Lane A requests are classified locally
  with word-boundary regexes on the cleaned latest user turn. No network
  call, file read or database write is involved. Intent, priority, project,
  factual flag and tool requirement are returned as a seven-key dict.
- **Background fast-paths**: Dream v2, compaction and scheduled cron prompts
  are recognised before intent scoring so they never fire the coding gate.
- **GPU-aware routing**: CHAT/TOOL requests route to "professional"; heavy
  intents (CODE/SCHOLAR/etc.) go to the queue.
- **Tool-loop detection**: database-backed semantic search with a difflib
  fallback detects repetitive tool calls and prevents agentic death spirals.
- **Semantic cache**: Factual queries are checked against the cache before
  waking the GPU.

Usage::

    from routing import RouteDecision, classify_request, resolve_route_for_lane_a

    classification = classify_request(messages, has_tools=False)
    decision = await resolve_route_for_lane_a(classification, systemd)

Maintainers: James Stansfield
"""
from __future__ import annotations

import difflib
import asyncio
import glob
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Optional

import httpx

from constants import (
    ARCHITECT_KEYWORDS,
    COMPACTION_MARKERS,
    CODING_VERBS,
    CODE_KEYWORDS,
    CREATIVE_KEYWORDS,
    DREAM_V2_MARKERS,
    FACTUAL_KEYWORDS,
    FRONTEND_KEYS,
    IDE_PASSTHROUGH_HEADER,
    LOOP_LIMITS,
    POLYSTRATA_PORT,
    PROFESSIONAL_KEYWORDS,
    ROUTE_MAP,
    SCHEDULED_CRON_MARKERS,
    SCHOLAR_KEYWORDS,
    TOOL_KEYWORDS,
    _machine,
    _DREAM_FALLBACK_PHRASES,
    _DREAM_SNIP_PHRASES,
    get_logger,
)

from profile_loader import SamplingTable, default_sampling_table

from database import Database
from systemd import SystemdController

logger = get_logger("proxy.routing")

# ---------------------------------------------------------------------------
# Dream/soul detection — discovers Nanobot dream template phrases
# ---------------------------------------------------------------------------

# Dream phrase reading is a lazy file cache keyed by (path, mtime) so
# dream detection survives Nanobot updates (`uv tool upgrade nanobot-ai`).
# The glob pattern uses a wildcard Python version path since uv-managed
# packages move between python3.13/, python3.14/ etc. across updates.
@lru_cache(maxsize=4)
def _read_dream_phrases(latest_path: str, mtime: float) -> list[str]:
    """Read + extract dream fingerprint phrases from a template file.

    Cached by (path, mtime) — the phrases reload automatically when the
    file changes (mtime differs), and are reused across requests when it
    hasn't.  Returns ``_DREAM_FALLBACK_PHRASES`` if the file cannot be
    read (mirrors the old lazy-cache fallback).
    """
    try:
        with open(latest_path, "r") as f:
            text = f.read().lower()
    except OSError:
        return _DREAM_FALLBACK_PHRASES

    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip("- #*▶").strip()
        if len(stripped) > 15:
            lines.append(stripped)

    logger.debug(
        "Dream phrases refreshed from %s (%d phrases)", latest_path, len(lines),
    )
    return lines


def _get_dream_phrases() -> list[str]:
    """
    Discover the latest Nanobot dream_phase1.md template and extract
    unique identifying phrases for dream/soul task detection.

    Uses a lazy file cache keyed by (path, mtime) so that the phrases
    are automatically refreshed when Nanobot is updated after proxy
    startup (``functools.lru_cache`` on ``_read_dream_phrases``).

    Returns
    -------
    list[str]
        Lowercase phrases unique to Nanobot dream prompts.
        Falls back to _DREAM_FALLBACK_PHRASES if the template is
        inaccessible.
    """
    # Glob with wildcard Python version — survives uv updates.  The nanobot
    # install lives under the user's uv tool dir; the pattern is
    # machine-specific (local_config.UV_NANOBOT_PATTERN).
    pattern = _machine(
        "UV_NANOBOT_PATTERN",
        os.path.expanduser("~/.local/share/uv/tools/nanobot-ai/lib/python*/") + "site-packages/nanobot/templates/agent/dream_phase1.md",
    )
    paths = sorted(glob.glob(pattern))
    if not paths:
        logger.debug("Dream template not found — using fallback phrases")
        return _DREAM_FALLBACK_PHRASES

    latest_path = paths[-1]
    try:
        mtime = os.path.getmtime(latest_path)
    except OSError:
        return _DREAM_FALLBACK_PHRASES

    return _read_dream_phrases(latest_path, mtime)


async def is_dream_process(raw_text: str) -> bool:
    """
    Detect whether *raw_text* originates from a Nanobot dream/autonomous
    background task by matching against fingerprint phrases from the
    dream_phase1.md template.

    Dream template phrases are unique to the autonomous memory
    consolidation prompt — they do NOT appear in regular Nanobot chat.
    Matching 2+ of these phrases in the user message provides a
    high-confidence signal that this is an autonomous background task
    that should be routed at BACKGROUND priority.

    The phrase lookup (glob + mtime + file read) is offloaded to a worker
    thread so the dream check never blocks the event loop in the request
    path (AGENTS.md rule 3). The lru-cached file read is preserved. Dream v2
    marker phrases are included in the match set.

    Parameters
    ----------
    raw_text : str
        Lowercased concatenation of all user message content.

    Returns
    -------
    bool
        True if the text matches dream-specific template phrases.
    """
    if not raw_text:
        return False

    phrases = await asyncio.to_thread(_get_dream_phrases)
    # Match against BOTH the phase1 template phrases and the in-repo SNIP
    # variant set, so newer nanobot memory-consolidation formats (which
    # annotate SNIP attributes instead of FILE/SKIP lines) are also routed
    # as autonomous dreams instead of misrouted to the coding gate.
    # Dream v2 uses a different prompt shape ("You are running Dream.
    # Review the complete Conversation History range below and update
    # existing memory."). Include its fingerprint phrases so the newer
    # template is not missed by the phase1/SNIP phrase sets.
    phrases = list(dict.fromkeys(
        list(phrases)
        + list(_DREAM_FALLBACK_PHRASES)
        + list(_DREAM_SNIP_PHRASES)
        + list(DREAM_V2_MARKERS)
    ))
    matches = 0
    for phrase in phrases:
        if phrase in raw_text:
            matches += 1
            if matches >= 2:
                logger.info(
                    "Dream process detected: matched %d template phrases", matches,
                )
                return True

    return False


# ---------------------------------------------------------------------------
# Tool keyword sets live in constants.py and are consumed by classify_request.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# RouteDecision dataclass
# ---------------------------------------------------------------------------


@dataclass
class RouteDecision:
    """
    The result of the routing decision for a single request.

    Attributes
    ----------
    model_key : str
        The endpoint key passed to ``stream_llm()`` (resolved via
        ``LLAMA_ENDPOINTS`` in llm.py for the actual HTTP URL).
    port : int
        The TCP port the model listens on.
    is_cpu_fallback : bool
        Always False in the current routing model.  Kept as a field
        for API stability; no path sets it to True.
    hardware_path : str
        ``"cpu"``, ``"gpu"``, or ``"none"`` (for cloud) — used by the
        cooling state machine.
    priority : int
        1=HIGH, 2=NORMAL, 3=BACKGROUND.
    intent : str
        Classified intent (CHAT, CODE, TOOL, etc.).
    project_id : str
        Slugified project name.
    is_factual : bool
        True if the query is a simple factual question (cacheable).
    is_lane_b : bool
        True if this is an IDE passthrough request.
    tools_required : bool
        True if the task requires web search, file I/O, or shell commands.
    """
    model_key: str = "chatter"
    port: int = POLYSTRATA_PORT
    is_cpu_fallback: bool = False
    hardware_path: str = "gpu"
    priority: int = 2
    intent: str = "CHAT"
    project_id: str = "general"
    is_factual: bool = False
    is_lane_b: bool = False
    tools_required: bool = False


# ---------------------------------------------------------------------------
# Caller type discrimination
# ---------------------------------------------------------------------------

def discriminate_caller(headers: dict[str, str]) -> str:
    """
    Categorize the incoming request as IDE or AGENTIC based on auth
    headers and user-agent.

    Parameters
    ----------
    headers : dict
        The HTTP request headers.

    Returns
    -------
    str
        ``"IDE"`` or ``"AGENTIC"``.
    """
    # Check authorization header for known API tokens
    auth_header = headers.get("authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header.split(" ")[1]
        if token in FRONTEND_KEYS:
            return FRONTEND_KEYS[token]

    # Check user-agent for known IDE/agent signatures
    user_agent = headers.get("user-agent", "").lower()
    # Nanobot is intentionally NOT in ide_agents — it is AGENTIC so that
    # dream/soul background task detection works correctly inside the
    # AGENTIC-only branch.  Classifying it as IDE would cause every
    # Nanobot request (which always references soul.md/memory.md/user.md
    # in its memory bank) to be misdetected as a dream process.
    ide_agents = {"aider", "cline", "vscode", "opencode"}
    for agent in ide_agents:
        if agent in user_agent:
            return "IDE"

    return "AGENTIC"


# ---------------------------------------------------------------------------
# Lane detection
# ---------------------------------------------------------------------------

def is_lane_b(headers: dict[str, str]) -> bool:
    """
    Return True if the ``sk-ide-pass`` header is present and matches
    the expected value — this triggers Lane B (IDE coding, bypasses
    classification, routes directly to 35B MoE).
    """
    ide_header = headers.get(IDE_PASSTHROUGH_HEADER, "")
    return ide_header == IDE_PASSTHROUGH_HEADER


# ---------------------------------------------------------------------------
# Effective thinking mode (one mode per request, C1)
# ---------------------------------------------------------------------------

def normalize_effort(value: str) -> Optional[str]:
    """Normalize a client effort string to an effective mode, or None.

    The accepted names are the Qwen4 levels that PolyStrata accepts.
    """
    effort = value.lower()
    if effort in ("none", "off", "minimal", "disabled", "false"):
        return "off"
    if effort in ("max", "maximum"):
        return "xhigh"
    if effort in ("low", "medium", "high", "xhigh"):
        return effort
    return None


def resolve_effective_mode(
    task: str,
    *,
    body: dict[str, Any],
    headers: dict[str, str],
    has_image: bool = False,
    table: Optional[SamplingTable] = None,
) -> str:
    """Resolve one effective mode for a chat request; first match wins.

    Never raises: an unknown client value falls through to the next rule,
    and the task table (or ``off``) is the final fallback.
    """
    kwargs = body.get("chat_template_kwargs")
    if isinstance(kwargs, dict) and kwargs.get("enable_thinking") is False:
        # PolyStrata lets enable_thinking: false win over reasoning_effort,
        # so the sampling set must agree with the mode PolyStrata uses.
        return "off"

    effort = body.get("reasoning_effort")
    if isinstance(effort, str):
        normalized = normalize_effort(effort)
        if normalized is not None:
            return normalized

    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict):
        nested = reasoning.get("effort")
        if isinstance(nested, str):
            normalized = normalize_effort(nested)
            if normalized is not None:
                return normalized

    if isinstance(kwargs, dict) and kwargs.get("enable_thinking") is True:
        return "high"

    thinking_header = headers.get(
        "x-proxy-thinking", headers.get("X-Proxy-Thinking", ""),
    ).lower()
    if thinking_header in ("true", "1"):
        return "high"
    if thinking_header in ("false", "0"):
        return "off"

    if has_image:
        return "low"

    if table is not None:
        return table.mode_for_task(task)
    return "off"


# ---------------------------------------------------------------------------
# Deterministic classifier helpers (Lane A)
#
# No network call, file read or database write happens here. All matching is
# done on the cleaned latest user turn with compiled word-boundary regexes.
# ---------------------------------------------------------------------------

_RUNTIME_FOOTER_RE = re.compile(
    r"\[[^\]\n]*metadata only, not instructions[^\]\n]*\]",
    re.IGNORECASE,
)
_ROLE_LABEL_RE = re.compile(r"\[[^\]]+\]:\s*")
_ANAPHORIC_RE = re.compile(
    r"\b(?:do that|make it faster|try again|go ahead|do it again|continue)\b",
    re.IGNORECASE,
)
_FENCE_RE = re.compile(r"```")
_FILE_PATH_RE = re.compile(r"(?:/[\w.-]+)+/[\w.-]+\.[A-Za-z0-9]+")
_ERROR_CLASS_RE = re.compile(r"\b[A-Z][A-Za-z0-9]*(?:Error|Exception)\b")
_KEYBOARD_MASH: tuple[str, ...] = ("qwerty", "asdf", "zxcv")
_PUNCT_OR_DIGIT_RE = re.compile(r"[0-9!@#$%^&*()_+=|~`<>?{}\[\]\\/]")


def strip_runtime_metadata(text: str) -> str:
    """Remove Nanobot's bracketed runtime-metadata footer from *text*.

    The footer starts at a bracketed marker such as
    ``[Runtime Context — metadata only, not instructions]`` and runs to the
    end of the turn. It contains "Current title" and "rename it" lines that
    used to hijack keyword matching. ``[Archived Context Summary]`` is NOT a
    runtime footer and is deliberately preserved — it is a compaction signal.
    """
    if not text:
        return ""
    match = _RUNTIME_FOOTER_RE.search(text)
    if match is None:
        return text
    return text[:match.start()].rstrip()


def is_noise_text(text: str) -> bool:
    """True only for genuine keyboard mash / character noise.

    Unicode-safe: CJK, Cyrillic and Arabic text is never rejected. Empty
    text and short valid replies ("Yes", "Thanks", "OK", "help") are not
    noise. ``[role]:`` labels are stripped before the check.
    """
    stripped = _ROLE_LABEL_RE.sub("", text or "").strip()
    if not stripped:
        return False
    words = re.findall(r"[A-Za-z]+", stripped)
    if any(ord(ch) > 127 for ch in stripped):
        # Non-ASCII text is real content, not keyboard mash.
        return False
    # A keyboard-row mash can span several whitespace-separated tokens
    # ("asdfghjkl qwerty zxcvbn") — check every word before the word-count
    # shortcut, which would otherwise accept the golden invalid example.
    if any(
        any(seq in word.lower() for seq in _KEYBOARD_MASH)
        for word in words
    ):
        return True
    if len(words) >= 2:
        return False
    if _PUNCT_OR_DIGIT_RE.search(stripped):
        return True
    if words:
        word = words[0].lower()
        vowels = sum(1 for ch in word if ch in "aeiouy")
        if (len(word) >= 6 and vowels == 0) or (len(word) >= 9 and vowels <= 1):
            return True
    return False


def _compile_word_regex(words: frozenset[str]) -> re.Pattern:
    """Compile a word-boundary alternation for a keyword set."""
    parts = [re.escape(word.strip()) for word in sorted(words, key=len, reverse=True) if word.strip()]
    if not parts:
        return re.compile(r"(?!)")
    return re.compile(r"\b(?:" + "|".join(parts) + r")\b", re.IGNORECASE)


_CODE_RE = _compile_word_regex(CODE_KEYWORDS)
_ARCHITECT_RE = _compile_word_regex(ARCHITECT_KEYWORDS)
_SCHOLAR_RE = _compile_word_regex(SCHOLAR_KEYWORDS)
_CREATIVE_RE = _compile_word_regex(CREATIVE_KEYWORDS)
_PROFESSIONAL_RE = _compile_word_regex(PROFESSIONAL_KEYWORDS)
_TOOL_RE = _compile_word_regex(TOOL_KEYWORDS)
_FACTUAL_RE = _compile_word_regex(FACTUAL_KEYWORDS)
_CODING_VERB_RE = _compile_word_regex(CODING_VERBS)


def _has_marker(text: str, markers: frozenset[str]) -> bool:
    """True when any distinctive background marker phrase is present."""
    return any(marker in text for marker in markers)


def _latest_user_text(messages: list[dict[str, Any]] | str) -> str:
    """Return the latest user text from a message list or a raw string."""
    if isinstance(messages, str):
        return messages
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if content.strip():
                return content.strip()
            continue
        if isinstance(content, list):
            parts = [
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            joined = " ".join(p.strip() for p in parts if p.strip())
            if joined:
                return joined
        if isinstance(content, dict) and content.get("type") == "text":
            text = str(content.get("text", "")).strip()
            if text:
                return text
    return ""


def _earlier_user_text(messages: list[dict[str, Any]] | str) -> str:
    """Return the most recent user turn BEFORE the latest one."""
    if isinstance(messages, str):
        return ""
    user_texts: list[str] = []
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "user":
            text = msg.get("content")
            if isinstance(text, str) and text.strip():
                user_texts.append(strip_runtime_metadata(text.strip()))
    return user_texts[-2] if len(user_texts) >= 2 else ""


_COMPLEXITY_SIGNAL_RE = re.compile(
    r"\b(?:refactor|refactoring|multi-file|across|entire module|whole codebase|"
    r"architecture|all files|test suite|migration)\b",
    re.IGNORECASE,
)


def _score_intent(text: str, *, has_tools: bool = False) -> tuple[str, int, str, bool]:
    """Return (intent, priority, complexity, tools_required) for *text*."""
    lowered = text.lower()

    # Background fast-paths run ahead of intent scoring so a cron or
    # compaction prompt can never fire the coding gate.
    if _has_marker(lowered, DREAM_V2_MARKERS):
        return "DREAM", 3, "low", False
    if _has_marker(lowered, COMPACTION_MARKERS):
        return "CHAT", 3, "low", False
    if _has_marker(lowered, SCHEDULED_CRON_MARKERS):
        return "TOOL", 2, "low", True

    # Strong architecture anchors outrank coding verbs for monolith
    # refactoring and distributed-design requests.
    if _ARCHITECT_RE.search(lowered):
        return "ARCHITECT", 2, "high", False
    if _SCHOLAR_RE.search(lowered):
        return "SCHOLAR", 2, "high", False
    if _CREATIVE_RE.search(lowered):
        return "CREATIVE", 2, "low", False
    if _PROFESSIONAL_RE.search(lowered):
        return "PROFESSIONAL", 2, "low", False

    code_signal = (
        _FENCE_RE.search(text) is not None
        or _ERROR_CLASS_RE.search(text) is not None
        or _CODE_RE.search(lowered) is not None
        or (
            _FILE_PATH_RE.search(text) is not None
            and _CODING_VERB_RE.search(lowered) is not None
        )
    )
    if code_signal:
        if _COMPLEXITY_SIGNAL_RE.search(lowered):
            complexity = "high"
        elif len(_CODE_RE.findall(lowered)) > 1 or _FENCE_RE.search(text):
            complexity = "medium"
        else:
            complexity = "low"
        return "CODE", 2, complexity, False

    if _TOOL_RE.search(lowered):
        return "TOOL", 2, "low", True

    # has_tools sharpens an otherwise ambiguous lookup, but never turns a
    # plain Q&A into a tool request on its own.
    if has_tools and _CODING_VERB_RE.search(lowered) and _FILE_PATH_RE.search(text):
        return "TOOL", 2, "low", True

    return "CHAT", 2, "low", False


def classify_request(
    messages: list[dict[str, Any]] | str,
    *,
    has_tools: bool = False,
    session_id: str = "",
    cached_coding: bool = False,
) -> dict[str, Any]:
    """Classify a request deterministically, with no I/O of any kind.

    Parameters
    ----------
    messages : list[dict] or str
        The conversation messages (or a raw user-text string). Only the
        latest user turn drives scoring; Nanobot runtime-metadata footers
        are stripped first. Earlier user turns are consulted only for short
        anaphoric follow-ups such as "do that".
    has_tools : bool
        True when the client supplied tool definitions.
    session_id : str
        Accepted for call-site symmetry; the coding-decision signal is
        passed explicitly via ``cached_coding``.
    cached_coding : bool
        True when this session already made a coding decision. Such a
        follow-up stays on the CODE pathway.

    Returns
    -------
    dict
        Exactly ``is_valid``, ``intent``, ``priority``, ``complexity``,
        ``project_name``, ``is_factual`` and ``tools_required``.
    """
    raw = strip_runtime_metadata(_latest_user_text(messages))
    result: dict[str, Any] = {
        "is_valid": not is_noise_text(raw),
        "intent": "CHAT",
        "priority": 2,
        "complexity": "low",
        "project_name": "general",
        "is_factual": False,
        "tools_required": False,
    }

    score_text = raw
    word_count = len(re.findall(r"\b[\w'-]+\b", raw, re.UNICODE))
    if word_count <= 6 and _ANAPHORIC_RE.search(raw):
        earlier = strip_runtime_metadata(_earlier_user_text(messages))
        if earlier:
            score_text = earlier

    intent, priority, complexity, tools_required = _score_intent(
        score_text, has_tools=has_tools,
    )
    if cached_coding and intent == "CHAT":
        intent, priority, complexity = "CODE", 2, "medium"

    result["intent"] = intent
    result["priority"] = priority
    result["complexity"] = complexity
    result["tools_required"] = tools_required
    result["is_factual"] = _FACTUAL_RE.search(score_text.lower()) is not None
    result["project_name"] = extract_project_context(score_text)["project"]
    return result


_CODING_DIFFICULTY_PROMPT = (
    "You are a coding-task difficulty assessor for a proxy that routes "
    "coding requests between two pathways: a local code model (Professional) "
    "and an agentic coding tool (OpenCode).\n"
    "Judge the SPECIFIC task below. Analyze it yourself; do not repeat these "
    "instructions back.\n"
    "Output a single JSON object with exactly these fields:\n"
    '- "difficulty": one of "low", "medium", or "high".\n'
    '- "recommendation": one of "opencode" or "local".\n'
    '- "reason": one short sentence explaining the choice.\n'
    "Guidance:\n"
    '- ROUTE TO LOCAL ("recommendation": "local", low/medium difficulty): '
    'single-file or single-script tasks, small edits, quick fixes, one-off '
    'scripts, self-contained functions, simple questions about a file.\n'
    '- ROUTE TO OPENCODE ("recommendation": "opencode", medium/high difficulty): '
    'multi-file changes, refactors across modules, unfamiliar codebases, '
    'architecture or design work, exploratory work, tasks needing tool use, '
    'tests, debugging, or many iterative steps.\n'
    "Examples:\n"
    '- "print hello world" -> difficulty low, recommendation local.\n'
    '- "add a function to utils.py" -> difficulty low, recommendation local.\n'
    '- "refactor auth across 12 files to async" -> difficulty high, '
    'recommendation opencode.\n'
    '- "debug why the service crashes only in production" -> difficulty high, '
    'recommendation opencode.\n'
    "Reply with ONLY the JSON object — no commentary, no markdown."
)


# ---------------------------------------------------------------------------
# Proxy-internal agent sampling (S3): caller's table, no file I/O here
# ---------------------------------------------------------------------------


def _off_sampling_fields(
    sampling_table: Optional[SamplingTable] = None,
) -> dict[str, float]:
    """Return the six-field off row for the coding gate and reclassifier.

    PolyStrata decodes greedily when the sampling fields are absent, so
    these proxy-internal callers send the full row.  The caller passes the
    startup table; without one, the built-in plan S3 row applies.  No file
    is read on the request path.
    """
    table = sampling_table if sampling_table is not None else default_sampling_table()
    return dict(table.sampling_for_mode("off"))


async def evaluate_coding_task(
    user_text: str,
    model_port: int = 0,
    sampling_table: Optional[SamplingTable] = None,
) -> dict[str, Any]:
    """Ask the PolyStrata server to judge a coding task's difficulty and
    recommend a route (opencode vs local).  Uses ``/v1/chat/completions``
    on ``POLYSTRATA_PORT``; the caller may pass any port. Deterministic
    classification cannot judge task difficulty, so the gate feeds
    professional. ``sampling_table`` is
    the caller's startup table; without it the built-in plan S3 off row
    applies.  No file is read here.  Best-effort: on any failure or a
    missed 15 s deadline it returns safe defaults (difficulty medium,
    recommendation "local", reason "") so the gate still works.
    """
    defaults: dict[str, Any] = {
        "difficulty": "medium",
        "recommendation": "local",
        "reason": "",
    }

    try:
        # PolyStrata only serves /v1/chat/completions (S7).  The gate keeps
        # its JSON contract through response_format, the prompt and the
        # raw_decode below.
        from llm import UpstreamHTTPError, UpstreamUnavailableError, call_llm

        full_prompt = _CODING_DIFFICULTY_PROMPT + "\n\nTask: " + user_text
        body = {
            "messages": [{"role": "user", "content": full_prompt}],
            "max_tokens": 256,
            "reasoning_effort": "off",
            **_off_sampling_fields(sampling_table),
            "response_format": {"type": "json_object"},
        }
        port = model_port or POLYSTRATA_PORT
        result = await asyncio.wait_for(
            call_llm("professional", body, port=port), timeout=15.0,
        )
        content = str(result["choices"][0]["message"]["content"]).strip()

        # Strip markdown fences if present before extracting JSON.
        if content.startswith("```"):
            content = content.split("\n", 1)[-1].rsplit("```", 1)[0]

        # raw_decode extracts ONLY the first complete JSON object, ignoring
        # any trailing garbage the small model may append.
        decoder = json.JSONDecoder()
        assessment, _ = decoder.raw_decode(content)

        # Merge with defaults so all three keys are always present.
        assessment = {**defaults, **assessment}

    except TimeoutError:
        logger.warning(
            "Coding task difficulty evaluation timed out — using defaults",
        )
        assessment = dict(defaults)
    except (
        httpx.HTTPError,
        json.JSONDecodeError,
        OSError,
        ValueError,
        AttributeError,
        KeyError,
        IndexError,
        UpstreamHTTPError,
        UpstreamUnavailableError,
    ):
        logger.exception(
            "Coding task difficulty evaluation failed — using defaults"
        )
        assessment = dict(defaults)

    # Deterministic complexity escalation (safety net over the model's
    # own difficulty judgment, mirroring the routing-layer keyword sets).
    # The 2B model under-judges complex multi-file work as "local" — a
    # 12-file refactor came back low/local.  Strong complexity signals in
    # the task text force an opencode recommendation so the user never
    # gets a misleading "run it locally" for genuinely hard work.
    lowered = (user_text or "").lower()
    complexity_signals = (
        "refactor", "refactoring", "across ", "multi-file", "multiple files",
        "entire module", "whole codebase", "architecture", "unfamiliar code",
        "production", "debug", "debugging", "migrate", "migration",
        "12 files", "10 files", "20 files", "all files", "test suite",
        "full test coverage", "design document", "microservice", "plugin",
        "rewrite", "restructure", "integrate", "integration",
    )
    if (
        any(sig in lowered for sig in complexity_signals)
        and assessment.get("recommendation") == "local"
    ):
        logger.info(
            "Complexity signal in coding task — escalating recommendation "
            "local → opencode",
        )
        assessment["recommendation"] = "opencode"
        if assessment.get("difficulty") == "low":
            assessment["difficulty"] = "medium"
        if not assessment.get("reason"):
            assessment["reason"] = "Task shows multi-file or complex signals."

    return assessment


# ---------------------------------------------------------------------------
# Model resolution
# ---------------------------------------------------------------------------


def resolve_model(intent: str, is_lane_b: bool = False) -> str:
    """
    Given a classified intent and lane, return the llama.cpp service key.

    Lane B always uses the 35B MoE (professional) regardless of intent.
    Lane A uses the ROUTE_MAP.
    """
    if is_lane_b:
        return "professional"
    return ROUTE_MAP.get(intent, "professional")


# ---------------------------------------------------------------------------
# GPU-aware routing for Lane A (contention → Professional)
# ---------------------------------------------------------------------------

async def resolve_route_for_lane_a(
    classification: dict[str, Any],
    systemd: SystemdController,
    has_tool_history: bool = False,  # True if conversation has tool_calls
) -> RouteDecision:
    """
    Determine the target model for a Lane A request, taking GPU
    occupancy into account.

    **CHAT / TOOL with GPU busy**: Routes to "professional"
    unconditionally.  Lightweight requests never fall back to a CPU
    model and are never enqueued — they are handled synchronously
    against the GPU.

    **Heavy intents (CODE/SCHOLAR/PROFESSIONAL/CREATIVE/ARCHITECT)**
    require the GPU and are enqueued.  The queue worker handles
    ordering and escalation.

    Parameters
    ----------
    classification : dict
        Deterministic classification result (intent, priority, project, etc.).
    systemd : SystemdController
        Used for port resolution and GPU occupancy checks.

    Returns
    -------
    RouteDecision
        The resolved routing decision.
    """
    intent = classification.get("intent", "CHAT")
    priority = classification.get("priority", 2)
    project_name = classification.get("project_name", "general")
    tools_required = classification.get("tools_required", False)
    is_factual = classification.get("is_factual", False)

    # CHAT/TOOL always route to professional (ROUTE_MAP encodes this);
    # lightweight requests are handled synchronously, never fall back to a
    # CPU model, and are never enqueued.
    model_key = ROUTE_MAP.get(intent, "professional")
    port = await systemd.get_port(model_key)
    is_cpu_fallback = False
    hardware_path = "gpu"
    tools_required = tools_required or (intent == "TOOL" and has_tool_history)

    if intent in ("CHAT", "TOOL"):
        logger.info(
            "Routing %s → professional (port %d)",
            intent, port,
        )
        return RouteDecision(
            model_key=model_key,
            port=port,
            is_cpu_fallback=is_cpu_fallback,
            hardware_path=hardware_path,
            priority=priority,
            intent=intent,
            project_id=_slugify(project_name),
            is_factual=is_factual,
            tools_required=tools_required,
        )

    # ---- Heavy intents — route to GPU model, enqueue ----
    port = await systemd.get_port(model_key)
    logger.info(
        "Routing %s → %s (heavy model, port %d)",
        intent, model_key, port,
    )
    return RouteDecision(
        model_key=model_key,
        port=port,
        is_cpu_fallback=False,
        hardware_path="gpu",
        priority=priority,
        intent=intent,
        project_id=_slugify(project_name),
        is_factual=is_factual,
        tools_required=tools_required,
    )


# ---------------------------------------------------------------------------
# Semantic loop detection (sqlite-vec with difflib fallback)
# ---------------------------------------------------------------------------


async def detect_tool_loops(
    messages: list[dict],
    domain: str = "standard",
    database: Optional[Database] = None,  # Optional Database for semantic search
) -> tuple[bool, str]:
    """
    Detect repetitive tool call patterns that indicate an agentic death
    spiral (the model calling the same tool with near-identical args
    repeatedly).

    Uses database-backed semantic search if available, falling back to
    difflib string similarity.

    Parameters
    ----------
    messages : list[dict]
        The full message history.
    domain : str
        The classified domain (determines repetition thresholds).
    database : Database or None
        Optional database handle for sqlite-vec semantic search.

    Returns
    -------
    tuple[bool, str]
        ``(is_looping, reason_string)``.  Reason is empty if not looping.
    """
    max_loops = LOOP_LIMITS.get(domain, LOOP_LIMITS["standard"])

    # ---- Extract tool call history ------------------------------------------
    historical_calls: list[dict] = []
    for m in messages:
        if m.get("role") == "assistant" and "tool_calls" in m:
            for tc in m["tool_calls"]:
                if tc.get("type") == "function":
                    historical_calls.append({
                        "name": tc["function"]["name"],
                        "args": tc["function"]["arguments"],
                    })

    if len(historical_calls) < 2:
        return False, ""

    # ---- Check for consecutive repetitive calls (death spiral) -------------
    # A loop is the model repeating the SAME tool with near-identical args
    # back-to-back.  Count the trailing run of matching calls.  A long
    # conversation that used many DIFFERENT tools is legitimate and must not
    # trip the detector — the old absolute role-limit check (total call
    # count >= limit) stripped tools from every request once the conversation
    # crossed N calls, which broke every long agentic session (the model
    # could no longer call tools and degenerated into text stubs / empty
    # output, producing exactly the "loops with no output" symptom).
    latest_call = historical_calls[-1]
    run = 1
    for prev_call in reversed(historical_calls[:-1]):
        if prev_call["name"] != latest_call["name"]:
            break
        ratio = difflib.SequenceMatcher(
            None,
            latest_call["args"],
            prev_call["args"],
        ).ratio()
        if ratio < 0.85:
            break
        run += 1
        if run >= max_loops:
            reason = (
                f"Repetitive tool call detected: "
                f"'{latest_call['name']}' called {run} times in a row "
                f"with {ratio:.0%} similar args"
            )
            logger.warning("Tool loop detected: %s", reason)

            # If database is available, record the loop pattern
            if database is not None:
                try:
                    await database.store_lesson(
                        project_id="system",
                        pattern_text=f"{latest_call['name']}: {latest_call['args'][:200]}",
                        source="loop_detection",
                    )
                except (sqlite3.Error, OSError, ValueError):
                    pass

            return True, reason

    return False, ""


# ---------------------------------------------------------------------------
# Semantic cache check
# ---------------------------------------------------------------------------

async def check_semantic_cache(
    query_text: str,
    is_factual: bool,
    database: Optional[Database],  # Database
) -> Optional[str]:
    """
    If the query is marked as factual, check the semantic cache for a
    recent matching response.  Returns the cached text on a hit, or
    None on a miss.

    This allows factual queries to be answered instantly without waking
    the GPU.
    """
    if not is_factual or database is None:
        return None

    try:
        cached = await database.cache_lookup(query_text)
        if cached:
            logger.info("Semantic cache HIT for factual query")
        return cached
    except (sqlite3.Error, OSError, ValueError):
        logger.debug("Semantic cache lookup failed (non-critical)")
        return None


# ---------------------------------------------------------------------------
# Project context extraction (file paths from prompt)
# ---------------------------------------------------------------------------

def extract_project_context(prompt: str) -> dict[str, Any]:
    """
    Extract file paths from the prompt text and infer a project name
    from the directory structure.

    Parameters
    ----------
    prompt : str
        The user prompt text.

    Returns
    -------
    dict
        ``{"project": str, "file_paths": list[str]}``.
    """
    # Regex for Unix-style absolute or relative file paths
    path_pattern = r"(?:/[a-zA-Z0-9_.-]+)+/[a-zA-Z0-9_.-]+\.[a-zA-Z0-9]+"
    file_paths = list(set(re.findall(path_pattern, prompt)))

    project_name = "general"
    if file_paths:
        parts = file_paths[0].split("/")
        if len(parts) >= 3:
            project_name = parts[-3] if len(parts) > 3 else parts[-2]

    return {"project": project_name, "file_paths": file_paths}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _slugify(name: str) -> str:
    """Convert a project name to a safe slug for database use."""
    slug = name.lower().strip().replace(" ", "-")
    return slug if slug else "general"
