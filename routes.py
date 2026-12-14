"""
routes.py - FastAPI route handlers for the Kinver AI Proxy.

Extracted from proxy.py to keep the entry-point file clean and focused
on application assembly.  Each route handler is a standalone async
function that receives the shared dependencies (database, systemd,
cooling, hardware) via FastAPI's ``app.state``.

Routes:
- ``GET  /health``                      — Liveness probe
- ``GET  /v1/models``                   — Model discovery
- ``POST /v1/chat/completions``          — Main inference endpoint
- ``GET  /v1/system/transition-check``  — Pause queue for OS transitions
- ``GET  /v1/system/queue/resume``      — Manual queue resume

Maintainers: James Stansfield
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import sqlite3
import subprocess
import time
from datetime import datetime
import uuid
from pathlib import Path
import httpx
from typing import TYPE_CHECKING, Any, AsyncIterator, Optional

from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse, JSONResponse
from starlette.background import BackgroundTask

from constants import (
    OPENAI_FORWARD_FIELDS,
    MAX_STOP_SEQUENCES,
    PICTURE_TOKEN_COST,
    VISION_ENABLED,
    ALL_MODEL_KEYS,
    BRIDGE_MODEL_KEYS,
    POLYSTRATA_PORT,
    FRONTDESK_PORT,
    CODE_KEYWORDS,
    CPU_MODELS,
    FACTUAL_KEYWORDS,
    SCHOLAR_KEYWORDS,
    TOOL_KEYWORDS,
    _HEAVY_MODEL_KEYS,
    MODEL_LABELS,
    OPENCODE_AGENT,
    OPENCODE_BRIDGE_DIRECTORY,
    OPENCODE_SERVE_TIMEOUT,
    RUNTIME_CONTEXT_WINDOWS,
    get_logger,
)
from context_governance import (
    STATUS_SENTINEL,
    apply_context_governance,
    strip_proxy_status,
)
from search_enrichment import enrich_thin_search_results
from image_downscale import downscale_images
from profile_loader import SAMPLING_FIELDS
from llm import (
    stream_llm,
    open_chat_stream,
    openrouter_cloud_escalation,
    ChatStream,
    UpstreamHTTPError,
    UpstreamUnavailableError,
)
from opencode_bridge import (
    _BRIDGE_SYSTEM_PROMPT,
    _parse_permission_answer,
    _post_permission_response,
    opencode_chat_stream_resilient,
)
from opencode_backends import BACKEND
from routing import (
    RouteDecision,
    discriminate_caller,
    is_lane_b,
    classify_with_frontdesk,
    evaluate_coding_task,
    resolve_route_for_lane_a,
    detect_tool_loops,
    check_semantic_cache,
    extract_project_context,
    is_dream_process,
    reclassify_with_professional,
    normalize_effort,
    resolve_effective_mode,
)
from text_to_structured import ToolCallTextToStructured, _format_status

if TYPE_CHECKING:
    from proxy import AppState

logger = get_logger("proxy.routes")


def _resolve_sampling(
    body: dict[str, Any],
    sampling: dict[str, float],
    client_owns_sampling: bool,
) -> dict[str, Any]:
    """Resolve the six sampling fields for an outbound payload.

    A client-named model keeps its own values and the mode table fills only
    absent fields, on Lane B too. Auto and dream requests take the mode's set
    over any client value.
    """
    resolved: dict[str, Any] = {}
    for field in SAMPLING_FIELDS:
        client_value = body.get(field)
        if client_owns_sampling:
            if client_value is not None:
                resolved[field] = client_value
            elif field in sampling:
                resolved[field] = sampling[field]
        elif field in sampling:
            resolved[field] = sampling[field]
        elif client_value is not None:
            resolved[field] = client_value
    return resolved


# ---------------------------------------------------------------------------
# /v1/system commands (embedded in user prompts)
# ---------------------------------------------------------------------------
_PAUSE_RE = re.compile(r"(?i)\s*/pause(?:\s+(\d+))?\s*$")
_RESUME_RE = re.compile(r"(?i)\s*/resume\s*$")
_CLOUD_RE = re.compile(r"/cloud")
_OPENCODE_RE = re.compile(r"(?i)^\s*/opencode(?:\s|$)")

# Sentinel-prefixed coding-decision question.  Visible inline (like the
# triage) and stripped from the OUTBOUND model-copy by strip_proxy_status,
# so the question never reaches the model — only the user's answer does.
_CODING_QUESTION_PREFIX = STATUS_SENTINEL + "⚡ Coding decision:"

# ---------------------------------------------------------------------------
# Tool-loop detection (defense in depth against model reasoning loops)
# ---------------------------------------------------------------------------
# When a model gets stuck calling the same tool with the same arguments
# repeatedly (e.g. ``cat /proc/self/status | grep no_new_privs`` in a
# loop), we want the proxy to break the cycle.  The detection has two
# parts:
#
#   1. **Per-job, per-turn tracking** (``_loop_detection_state``): a
#      sliding window of the last N tool call signatures seen in the
#      current request.  When 3+ identical calls appear in a row, the
#      proxy intercepts the next duplicate and emits a synthetic warning
#      instead of forwarding the tool_calls chunk.
#
#   2. **Cross-request (multi-turn) tracking** (``_session_state``):
#      detects loops ACROSS requests by hashing the first user message
#      + the server-side timestamp when the proxy first saw that
#      message.  The hash is the ``session_id``; the per-session loop
#      state is keyed by session_id.  Two simultaneous sessions with
#      the same first message but started at different times get
#      different session_ids, so they don't collide.
#
# Both states are process-local and capped with an LRU eviction so
# they don't leak memory across a long-lived proxy.

_LOOP_DETECTION_WINDOW = 3  # consecutive identical calls trigger detection
_LOOP_DETECTION_MAX_JOBS = 1000  # cap on tracked sessions (LRU eviction)
_LOOP_DETECTION_SESSION_TTL = 3600  # session state expires after 1 hour of inactivity


def _loop_state(app: FastAPI) -> dict[str, dict[str, Any]]:
    """Lazy accessor for the cross-request tool-loop state.

    The state lives on ``app.state`` (Rule 6 — no module-level mutable
    globals).  ``getattr``/``setattr`` so lifespan-less test apps and the
    real app both work.
    """
    state = app.state
    if not hasattr(state, "loop_detection_state"):
        state.loop_detection_state = {}
    return state.loop_detection_state


def _session_state(app: FastAPI) -> dict[str, dict[str, Any]]:
    """Lazy accessor for the cross-request session map on ``app.state``."""
    state = app.state
    if not hasattr(state, "session_state"):
        state.session_state = {}
    return state.session_state


def _coding_decision_state(app: FastAPI) -> dict[str, str]:
    """Lazy accessor for the per-session coding decision on ``app.state``.

    Keyed by ``session_id`` → ``"opencode"`` | ``"professional"``.  The
    decision is cached so a coding session only prompts once.
    """
    state = app.state
    if not hasattr(state, "coding_decisions"):
        state.coding_decisions = {}
    return state.coding_decisions


async def _opencode_session_state(app: FastAPI) -> dict[str, str]:
    """Lazy accessor for the pinned opencode agent sessions on ``app.state``.

    Keyed by proxy ``session_id`` → opencode session id.  Pinning lets a
    follow-up request RESUME the same agent session (it keeps its tool state
    and can answer clarifying questions), instead of starting fresh each time.
    The map is disk-backed (survives proxy restarts) — without that, a proxy
    restart orphaned every pin and each request created a NEW opencode
    session, so the orchestrator lost the task context.
    """
    state = app.state
    if not hasattr(state, "opencode_sessions"):
        # Deliberate one-time lazy init (a single cold read on first
        # access — on a worker thread, Rule 3; the map is then cached on
        # app.state and all later mutations are disk-persisted off the
        # event loop).
        state.opencode_sessions = await asyncio.to_thread(
            _load_opencode_sessions,
        )
    return state.opencode_sessions


def _pending_permissions_state(app: FastAPI) -> dict[str, tuple[str, bool]]:
    """Lazy accessor for the bridge's pending-permission map on app.state.

    Rule 6: mutable cross-request state must live on ``app.state``, not at
    module scope.  Keyed by opencode session id → permission id that the
    bridge relayed to the user and is waiting for an answer on.  In-memory
    only (a proxy restart between the question and the answer orphans the
    parked tool, which the wedge detector later kills — acceptable: the
    serve parks the tool forever either way, and a restart clears the
    session).
    """
    state = app.state
    if not hasattr(state, "opencode_pending_permissions"):
        state.opencode_pending_permissions = {}
    return state.opencode_pending_permissions


async def _persist_opencode_sessions(app: FastAPI) -> None:
    """Persist the pinned-session map to disk (survives proxy restarts).

    Disk I/O runs on a worker thread (Rule 3 — the request path is async).
    """
    try:
        path = Path.home() / ".kinver-proxy" / "opencode-sessions.json"
        data = json.dumps(await _opencode_session_state(app))
        await asyncio.to_thread(_write_opencode_sessions, path, data)
    except OSError as exc:
        logger.warning("Failed to persist opencode sessions: %s", exc)


def _write_opencode_sessions(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)


def _load_opencode_sessions() -> dict[str, str]:
    try:
        path = Path.home() / ".kinver-proxy" / "opencode-sessions.json"
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _find_coding_question_index(messages: list[dict[str, Any]]) -> Optional[int]:
    """Index of the PENDING coding-decision question.

    The question is pending only when it is the last assistant message and
    the final message is the user's answer (the OpenAI turn shape:
    ``... question(assistant), answer(user)``).  Once the decision is made
    and the model responds, the question is no longer pending — later
    requests must NOT re-trigger the decision turn (which would re-route
    the old task and reprompt the model).
    """
    if not messages or messages[-1].get("role") != "user":
        return None
    question_idx = len(messages) - 2
    if question_idx < 0:
        return None
    msg = messages[question_idx]
    if (
        msg.get("role") == "assistant"
        and isinstance(msg.get("content"), str)
        and msg["content"].startswith(_CODING_QUESTION_PREFIX)
        and not msg.get("tool_calls")
    ):
        return question_idx
    return None


def _parse_coding_answer(text: str) -> str:
    """Map the user's reply to a routing decision.

    ``"opencode"`` when the reply mentions opencode; ``"cancel"`` when it
    aborts the task; anything else — including replies naming a retired
    mode — falls to the safe default ``"professional"`` (the local code
    pathway).
    """
    lowered = (text or "").strip().lower()
    if _is_cancel_answer(lowered):
        return "cancel"
    if any(k in lowered for k in ("opencode", "/opencode")):
        return "opencode"
    return "professional"


def _is_cancel_answer(text: str) -> bool:
    """True when the reply aborts the pending coding task.

    Exact-match on short abort phrases so a longer reply that merely
    contains "stop" is not treated as a cancellation.
    """
    lowered = (text or "").strip().lower().rstrip(".!")
    return lowered in (
        "cancel", "cancel it", "cancel that", "never mind",
        "nevermind", "abort", "stop", "stop it", "forget it",
    )


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    """Content of the last non-empty user message."""
    for msg in reversed(messages):
        content = msg.get("content")
        if msg.get("role") == "user" and isinstance(content, str) and content.strip():
            return content.strip()
    return ""


def _looks_like_gibberish(text: str) -> bool:
    """True when the text has fewer than two alphabetic words — the
    profile of complete nonsense (e.g. ``asdfghjkl12345!!!@@@``).  Used as
    a guard so the 2B frontdesk's ``is_valid=False`` cannot false-positive
    on short-but-meaningful multi-word queries (a lone ``help`` IS
    intercepted when the frontdesk says invalid).  The ``[role]:`` labels
    from the context dump are stripped first so they don't count as words.
    """
    stripped = re.sub(r"\[[^\]]+\]:\s*", "", text or "")
    return len(re.findall(r"[a-zA-Z]+", stripped)) < 2


# Keyboard-row substrings that almost never appear in real words — a
# reliable pure-alpha keyboard-mash signature (e.g. "asdfghjkl").
_KEYBOARD_MASH: tuple[str, ...] = ("qwerty", "asdf", "zxcv")


def _is_deterministic_noise(text: str) -> bool:
    """Strong, frontdesk-independent nonsense detection.

    Fewer than two alphabetic words WITH digits or punctuation
    (``asdfghjkl12345!!!@@@``); or a single long vowel-poor token /
    keyboard-row mash (``asdfghjkl``, ``qwertyuiop``).  Empty input is
    NOT noise — empty ``user_text`` occurs in legitimate background
    requests (e.g. nanobot status/heartbeat polls whose frontdesk call
    failed), and intercepting them with a "couldn't understand"
    clarification pollutes the client's stored history and later feeds
    garbage to the dream/memory-consolidation cycle.  Pure short alpha
    tokens (``help``, ``hi``) are NOT noise either; those fall back to
    the frontdesk's ``is_valid`` judgment.
    """
    stripped = re.sub(r"\[[^\]]+\]:\s*", "", text or "").strip()
    if not stripped:
        return False  # empty → skip interception (see docstring)
    words = re.findall(r"[a-zA-Z]+", stripped)
    if len(words) >= 2:
        return False
    if re.search(r"[0-9!@#$%^&*()_+=|~`<>?{}\[\]\\/]", stripped):
        return True
    if words:
        word = words[0].lower()
        # Keyboard-row mash ("asdfghjkl", "qwertyuiop", "zxcvbnm")
        if any(seq in word for seq in _KEYBOARD_MASH):
            return True
        # Long vowel-poor token (≤1 vowel in ≥6 letters) — keyboard mash
        # like "asdfghjkl" has no natural vowel ratio.
        if len(word) >= 6:
            vowels = sum(1 for ch in word if ch in "aeiou")
            if vowels <= 1:
                return True
    return False


async def _plain_completion(text: str, client_stream: bool) -> Response:
    """Return a plain assistant-message completion (SSE or JSON).

    Used for proxy-authored replies that ARE the model's answer (nonsense
    clarification), not proxy status — so no sentinel prefix.
    """
    if client_stream:
        async def _stream() -> AsyncIterator[str]:
            chunk = {
                "id": f"chatcmpl-{int(time.time())}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": "proxy-system",
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": text},
                    "finish_reason": None,
                }],
            }
            yield f"data: {json.dumps(chunk)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(_stream(), media_type="text/event-stream")

    return JSONResponse({
        "id": f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "proxy-system",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    })


def _tool_call_signature(tc: dict[str, Any]) -> str:
    """Build a stable signature for a tool call.

    The signature is ``f"{name}:{args}"`` so two calls with the same
    function name AND the same arguments string hash to the same
    signature.  Used to detect consecutive duplicates.
    """
    name = tc.get("function", {}).get("name", "")
    args = tc.get("function", {}).get("arguments", "")
    return f"{name}:{args}"


def _first_user_message_content(messages: list[dict[str, Any]]) -> str:
    """Return the content of the first user-role message in the
    conversation, or an empty string if there is none.  This is the
    stable identifier we use for cross-request session tracking.

    We skip system messages because every nanobot-ai request has a long
    system prompt that's identical across all requests in the same
    conversation (and across different conversations that share the
    same template).  The first USER message is what actually
    distinguishes one conversation from another.
    """
    for msg in messages:
        if msg.get("role") == "user":
            content = msg.get("content", "")
            if isinstance(content, list):
                # Some clients send content as a list of typed parts
                # (e.g. ``[{"type": "text", "text": "..."}]``).  Join the
                # text parts for a stable identifier.
                content = " ".join(
                    p.get("text", "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                )
            return str(content) if content else ""
    return ""


def _request_has_image(messages: list[dict[str, Any]]) -> bool:
    """True when the conversation carries an image part the model must see.

    Detects typed image parts (OpenAI ``{"type": "image_url"}`` and
    Anthropic ``{"type": "image"}``) and inline base64
    (``data:image/...``) in any user/tool content.  The frontdesk
    classifier only sees flattened text, so image requests must be
    classified HERE (as IMAGE → professional) before it can misroute
    them (e.g. to CODE) from the text alone.
    """
    for msg in messages:
        if msg.get("role") not in ("user", "tool"):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if "data:image/" in content:
                return True
            continue
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "")
                if ptype in ("image_url", "image"):
                    return True
                if ptype == "text" and "data:image/" in str(part.get("text") or ""):
                    return True
    return False


# A picture part is valid only when its data URL has an image MIME type and a
# non-empty base64 payload.  Malformed pictures are rejected before any
# upstream call; well-formed ones pass through unchanged (S5 / Glass Pipe).
_DATA_IMAGE_URL_RE = re.compile(
    r"^data:image/[A-Za-z0-9.+-]+;base64,\s*[A-Za-z0-9+/=][A-Za-z0-9+/=\s]*$"
)
_DATA_IMAGE_CANDIDATE_RE = re.compile(r"data:image/[^\s\"'<>]+")


def _picture_data_url_is_invalid(url: str) -> bool:
    """True when a ``data:image/`` URL is not a base64 image data URL."""
    return url.startswith("data:image/") and _DATA_IMAGE_URL_RE.fullmatch(url) is None


def _validate_pictures(messages: list[dict[str, Any]]) -> Optional[str]:
    """Return a short error for a malformed picture part, else ``None``.

    Only the shape is checked; picture content is never rewritten here.  The
    existing outbound downscale step in ``_govern_messages`` remains the only
    transformation of a well-formed picture.
    """
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            for candidate in _DATA_IMAGE_CANDIDATE_RE.findall(content):
                if _picture_data_url_is_invalid(candidate.rstrip(".,;:!?)]}")):
                    return "Invalid picture data URL"
            continue
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "image_url":
                image_url = part.get("image_url")
                if not isinstance(image_url, dict):
                    return "Malformed picture part: missing image_url"
                url = image_url.get("url")
                if not isinstance(url, str) or not url.strip():
                    return "Malformed picture part: missing image_url.url"
                if _picture_data_url_is_invalid(url.strip()):
                    return "Invalid picture data URL"
            elif ptype == "image":
                source = part.get("source")
                if not isinstance(source, dict):
                    return "Malformed picture part: missing image source"
                source_type = source.get("type")
                if source_type not in ("base64", "url"):
                    return "Malformed picture part: invalid image source.type"
                if source_type == "base64":
                    value = source.get("data")
                    if not isinstance(value, str) or not value.strip():
                        value = source.get("base64")
                    if not isinstance(value, str) or not value.strip():
                        return "Malformed picture part: missing image source.data"
                else:
                    value = source.get("url")
                    if not isinstance(value, str) or not value.strip():
                        return "Malformed picture part: missing image source.url"
                    if _picture_data_url_is_invalid(value.strip()):
                        return "Invalid picture data URL"
            elif ptype == "text":
                text = part.get("text")
                if isinstance(text, str):
                    for candidate in _DATA_IMAGE_CANDIDATE_RE.findall(text):
                        if _picture_data_url_is_invalid(candidate.rstrip(".,;:!?)]}")):
                            return "Invalid picture data URL"
    return None


def _resolve_session_id(messages: list[dict[str, Any]], app: FastAPI) -> str:
    """Return a session ID for a request, identifying the conversation.

    The session ID is the SHA-256 of the first user message combined
    with the server-side timestamp when the proxy first saw that
    first user message.  Two sessions that start with the same first
    user message but at different times get different session IDs.

    The state is cached so that subsequent requests in the same
    conversation get the same session_id (using the ORIGINAL first-
    seen timestamp, not the timestamp of the current request).
    """
    first_msg = _first_user_message_content(messages)
    if not first_msg:
        # No user message — fall back to a per-request random session.
        return f"anon:{uuid.uuid4().hex}"
    first_msg_hash = hashlib.sha256(first_msg.encode("utf-8")).hexdigest()[:16]
    session_state = _session_state(app)
    cached = session_state.get(first_msg_hash)
    now = time.time()
    if cached is not None and (now - cached["first_seen"]) < _LOOP_DETECTION_SESSION_TTL:
        # Cache hit — return the original session_id.
        cached["last_seen"] = now
        return cached["session_id"]
    # New session — first time we see this first user message (or
    # the cache expired).  Generate a fresh session_id.
    session_id = f"{first_msg_hash}:{int(now)}"
    session_state[first_msg_hash] = {
        "session_id": session_id,
        "first_seen": now,
        "last_seen": now,
    }
    # LRU-ish cap on total sessions tracked.
    if len(session_state) > _LOOP_DETECTION_MAX_JOBS:
        # Drop the session with the smallest last_seen (oldest access).
        oldest_key = min(session_state, key=lambda k: session_state[k]["last_seen"])
        session_state.pop(oldest_key, None)
    return session_id


def _check_tool_loop(
    session_id: str,
    signature: str,
    app: FastAPI,
) -> bool:
    """Record a tool call signature and return True if it's a loop.

    Returns True when the same signature has appeared at least
    ``_LOOP_DETECTION_WINDOW`` times consecutively for this session.
    Resets the window when a different signature is seen.
    """
    loop_state = _loop_state(app)
    entry = loop_state.setdefault(
        session_id, {"signatures": [], "last_seen": time.time()}
    )
    entry["last_seen"] = time.time()
    history = entry["signatures"]
    if history and history[-1] != signature:
        # Different tool call — reset the consecutive-run window.
        history.clear()
    history.append(signature)
    # Cap per-session history to the window size.
    if len(history) > _LOOP_DETECTION_WINDOW:
        del history[0 : len(history) - _LOOP_DETECTION_WINDOW]
    # LRU-ish cap on total sessions tracked.
    if len(loop_state) > _LOOP_DETECTION_MAX_JOBS:
        # Drop the session with the oldest last_seen to bound memory.
        # Each entry carries its own last_seen so the eviction is
        # self-contained: loop keys are session_ids ("hash:ts") or
        # job_ids, which do NOT match the _session_state key space
        # (bare first-message hash).
        oldest_key = min(loop_state, key=lambda k: loop_state[k]["last_seen"])
        loop_state.pop(oldest_key, None)
    return len(history) >= _LOOP_DETECTION_WINDOW and all(
        s == signature for s in history
    )


# ---------------------------------------------------------------------------
# GET /health
# ---------------------------------------------------------------------------

async def health_check(request: Request) -> JSONResponse:
    """
    Liveness probe returning proxy uptime and current status.

    Used by monitoring systems and the SystemdController health probes.
    """
    state = request.app.state
    return JSONResponse({
        "status": "ok",
        "uptime_seconds": time.time() - state.server_start_ts,
        "active_model": state.active_heavy_model or "none",
        "active_priority": state.active_priority,
        "requests_served": state.requests_served,
        "gpu_occupied": state.systemd.is_gpu_occupied()
        if state.systemd else False,
    })


# ---------------------------------------------------------------------------
# GET /v1/models
# ---------------------------------------------------------------------------

async def list_models(request: Request) -> JSONResponse:
    """
    Return the fixed OpenAI-compatible model list (S1/S9).

    The list comes from constants only: proxy-managed ``auto``, every
    client-visible model key on the one PolyStrata server (Front Desk excepted),
    and the opencode bridge keys. Installed systemd units are not discovery
    source, so ``scan_models()`` is never called here and ``app.state.systemd``
    is not needed.
    """
    models: list[dict[str, Any]] = [{
        "id": "auto",
        "object": "model",
        "owned_by": "proxy-orchestrator",
        "port": 0,
    }]

    for key in ALL_MODEL_KEYS:
        if key == "frontdesk":
            owner = "frontdesk"
            port = FRONTDESK_PORT
        else:
            owner = "polystrata"
            port = POLYSTRATA_PORT
        models.append({
            "id": key,
            "object": "model",
            "owned_by": owner,
            "port": port,
        })

    for key in sorted(BRIDGE_MODEL_KEYS):
        models.append({
            "id": key,
            "object": "model",
            "owned_by": "opencode-bridge",
            "port": 0,
        })

    return JSONResponse({"object": "list", "data": models})


# ---------------------------------------------------------------------------
# POST /v1/chat/completions
# ---------------------------------------------------------------------------


#: Module-level registry of the most recent completed opencode tasks
#: (summary + repo snapshot), consumed by the professional's repo-context
#: injection (_repo_context_block).  The capture runs from stream
#: generators (_opencode_task_response) that hold no app.state handle, so
#: threading app state through would couple the task response to the
#: FastAPI app — accepted project exception (2026-08-14, mirrors the
#: prompt_cache F6 carve-out).  Small, per-process; dies with the process.
_RECENT_OPENCODE_WORK: list[dict[str, Any]] = []
_MAX_RECENT_WORK = 2


def _capture_opencode_work(text_parts: list[str]) -> None:
    """Snapshot a completed opencode task for the local model's repo
    context: the final summary text plus the working-tree state at task
    end (the agent's files land in the repo, and a future professional
    conversation has no other way to see them — the model has no tools).
    Runs in a worker thread (git calls are blocking).  Never raises.
    """
    summary = "".join(text_parts).strip()
    if not summary:
        return
    repo = Path(OPENCODE_BRIDGE_DIRECTORY)
    status = diffstat = log = ""
    try:
        status = subprocess.check_output(
            ["git", "-C", str(repo), "status", "--short"],
            text=True, timeout=10,
        ).strip()
        diffstat = subprocess.check_output(
            ["git", "-C", str(repo), "diff", "--stat"],
            text=True, timeout=10,
        ).strip()
        log = subprocess.check_output(
            ["git", "-C", str(repo), "log", "--oneline", "-3"],
            text=True, timeout=10,
        ).strip()
    except (subprocess.SubprocessError, OSError):
        pass
    _RECENT_OPENCODE_WORK.append({
        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "summary": summary[:1200],
        "status": status,
        "diffstat": diffstat,
        "log": log,
    })
    del _RECENT_OPENCODE_WORK[_MAX_RECENT_WORK:]


def _repo_context_block() -> str:
    """Compact repo-state block for the professional's system message: the
    most recent opencode tasks (summary + files), the CONTENT of the work
    files (untracked files in full, tracked changes as diffs — the model
    has no tools, so this is its only way to read and edit them), plus the
    current working-tree/commit state.  Bounded (per-file line caps + a
    total budget); the live git/file reads are cheap and the block is
    cache-stable between repo changes.
    """
    parts: list[str] = []
    for entry in _RECENT_OPENCODE_WORK[-_MAX_RECENT_WORK:]:
        parts.append(
            f"[Recent OpenCode task ({entry['time']})]\n{entry['summary']}"
        )
        if entry["status"]:
            parts.append(f"Files it changed:\n{entry['status']}")
        if entry["diffstat"]:
            parts.append(entry["diffstat"])
    repo = Path(OPENCODE_BRIDGE_DIRECTORY)
    status = log = ""
    try:
        status = subprocess.check_output(
            ["git", "-C", str(repo), "status", "--short"],
            text=True, timeout=5,
        ).strip()
        log = subprocess.check_output(
            ["git", "-C", str(repo), "log", "--oneline", "-5"],
            text=True, timeout=5,
        ).strip()
    except (subprocess.SubprocessError, OSError):
        pass
    if status:
        content_section = _repo_content_section(status, repo=repo)
        if content_section:
            parts.append(
                "[OpenCode work files — read them to understand and edit the code]"
            )
            parts.append(content_section)
        parts.append(f"[Current working tree]\n{status}")
    if log:
        parts.append(f"[Recent commits]\n{log}")
    return "\n\n".join(parts) if parts else ""


_MAX_FILE_LINES = 400
_MAX_DIFF_LINES = 300
_MAX_CONTENT_LINES = 800

#: Nanobot-internal state dirs in the workspace — never injected into the
#: model's system prompt (noise + the conversation memory is private to
#: nanobot).  The shared context is SOUL.md/USER.md/AGENTS.md and the
#: agents' real work files.
_NANOBOT_INTERNAL_PREFIXES = (
    ".nanobot/", "memory/", "logs/", "media/", "backups/", "history/",
)


def _repo_content_section(
    status: str,
    repo: Optional[Path] = None,
) -> str:
    """Read the opencode work files into the repo-context block so the
    local model can understand and edit them: untracked files in full
    (they have no diff), tracked modifications as working-tree diffs.
    Bounded per file and by a total line budget; oversized/binary files
    and nanobot-internal state dirs are skipped.
    """
    repo = repo or Path(OPENCODE_BRIDGE_DIRECTORY)
    lines_out: list[str] = []
    budget = _MAX_CONTENT_LINES
    for line in status.splitlines():
        # Strip first: git writes worktree-only changes as " M path".
        st, _, path = line.strip().partition(" ")
        path = path.strip()
        if not path or any(path.startswith(p) for p in _NANOBOT_INTERNAL_PREFIXES):
            continue
        full = repo / path
        if st.startswith("??"):
            try:
                if not full.is_file() or full.stat().st_size > 200_000:
                    continue
                content = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            clines = content.splitlines()
            capped = clines[:_MAX_FILE_LINES]
            lines_out.append(f"[File: {path}]")
            lines_out.extend(capped)
            if len(clines) > len(capped):
                lines_out.append(
                    f"... ({len(clines) - len(capped)} more lines truncated)"
                )
            budget -= len(capped) + 2
        elif st.strip().startswith(("M", "A")):
            try:
                diff = subprocess.check_output(
                    ["git", "-C", str(repo), "diff", "--", path],
                    text=True, timeout=10,
                )
                if path not in diff:
                    diff = subprocess.check_output(
                        ["git", "-C", str(repo), "diff", "--cached", "--", path],
                        text=True, timeout=10,
                    )
            except subprocess.SubprocessError:
                diff = ""
            dl = diff.splitlines()
            if dl:
                capped = dl[:_MAX_DIFF_LINES]
                lines_out.append(f"[Diff: {path}]")
                lines_out.extend(capped)
                budget -= len(capped) + 2
        if budget <= 0:
            lines_out.append("... (file-content budget exhausted)")
            break
    return "\n".join(lines_out)



async def _inject_repo_context(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Append the repo-context block to the OUTBOUND system message.

    R1 carve-out (2026-08-14, user-requested): the local model has no
    tools and no visibility of the opencode agents' work, so a future
    conversation can't pick up the code.  The block is APPENDED to the
    system message, so a repo change re-prefills everything after it
    (the whole conversation); it is cache-stable between repo changes,
    and tool-calling requests skip it (``_govern_messages``).  Never
    touches the client's stored conversation or the DB audit copy.
    Opt out per request with ``X-Proxy-Repo-Context: off``.
    """
    block = await asyncio.to_thread(_repo_context_block)
    if not block:
        return messages
    messages = list(messages)
    for i, m in enumerate(messages):
        if m.get("role") == "system" and isinstance(m.get("content"), str):
            messages[i] = {**m, "content": m["content"] + "\n\n" + block}
            return messages
    return [{"role": "system", "content": block}] + messages


def _inject_current_datetime(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Append the current DATE to the OUTBOUND copy's system message
    (date-only — the clock time broke the KV-cache prefix every request).

    Frontends (nanobot, OpenWebUI) never send the date, so the models
    they drive run date-blind; the opencode app's own sessions do get a
    date-only stamp.  This mirrors that on the proxy path, date-only as
    well.  R1 carve-out: only the outbound model-copy is
    touched; the client's stored conversation and the DB audit copy are
    never mutated.  Opt out per request with ``X-Proxy-Date-Time: off``.
    """
    now = datetime.now()
    # DATE-ONLY (2026-08-11): the clock time changed the cache-visible
    # system content EVERY request — the llama-server's prefix matching
    # diverged at the stamp's position and invalidated every checkpoint,
    # forcing full ~14k-token prefills on session follow-ups (the
    # checkpoints' "erased invalidated" evidence).  The date changes once
    # per day, so the system stays cache-stable within the day; the
    # opencode app itself injects only the date.
    stamp = f"Today's date: {now.strftime('%A, %B %d, %Y')}."
    # Copy the list, never mutate: the client's stored conversation is
    # preserved verbatim (the outbound copy gets the stamp).
    messages = list(messages)
    for i, m in enumerate(messages):
        if m.get("role") == "system" and isinstance(m.get("content"), str):
            # KV-CACHE POSITION (2026-08-11): the stamp goes at the END
            # of the system message, NOT the start.  Prepended, the time
            # changed the cache-visible prefix every request and the
            # professional re-prefilled the FULL ~20k-token prompt each
            # time (~45s/request — the measured slowdown).  Appended,
            # the stable system content + growing history stay cache-
            # visible and only the ~20-token stamp delta re-prefills.
            messages[i] = {**m, "content": m["content"] + "\n\n" + stamp}
            return messages
    return [{"role": "system", "content": stamp}] + messages


def _dump_wire_system(system_msg: str) -> None:
    """Write the wire system message to a local file (worker thread)."""
    with open("/tmp/wire-system.txt", "w", encoding="utf-8") as fh:
        fh.write(system_msg)


async def _govern_messages(
    request: Request,
    messages: list[dict[str, Any]],
    model_key: str,
    max_tokens: int,
    has_tools: bool = False,
) -> list[dict[str, Any]]:
    """Apply frontend-agnostic context governance to the OUTBOUND copy.

    Governed messages replace the model-copy only; the client's stored
    conversation and the DB audit copy are never touched.  Opt out per
    request with ``X-Proxy-Context-Governance: off`` (the opt-out applies
    to the budget transforms only — the proxy-status strip below is the
    echo fix and always runs).

    The budget transform may offload oversized tool results to disk, so
    it runs in a worker thread (async-safe; never blocks the event loop).
    """
    # Always strip proxy-owned status content (sentinel-prefixed) so the
    # model never sees its own triage/loading/tool-status echoed back.
    messages = strip_proxy_status(messages)
    # Current date + time injection (R1 carve-out): frontends never send
    # the date, so the models run date-blind; stamp the OUTBOUND system
    # message.  Opt out per request with ``X-Proxy-Date-Time: off``.
    if request.headers.get("x-proxy-date-time", "").strip().lower() != "off":
        messages = _inject_current_datetime(messages)
    # Repo-context injection (R1 carve-out, user-requested 2026-08-14):
    # the local model has no tools and no visibility of the opencode
    # agents' work; append the recent-task summaries + working-tree state
    # to the OUTBOUND system message.  Opt out per request with
    # ``X-Proxy-Repo-Context: off``.  Skipped when the request carries
    # tools (2026-10-16): the client reads the files itself, and its own
    # writes changed the block mid tool loop, so every following round
    # re-prefilled the whole conversation behind the system message
    # (10.9k tokens / 17s measured on professional).
    if (
        not has_tools
        and request.headers.get("x-proxy-repo-context", "").strip().lower() != "off"
    ):
        messages = await _inject_repo_context(messages)
    # Search-result enrichment (explicit user-approved R1 carve-out
    # extension): frontends execute search_web themselves and often return
    # thin SEO snippets; when that happens, append the proxy's own rich
    # search (SearXNG + FlashRank + article scrape) to the thin tool result
    # on the OUTBOUND copy so the model can answer from live data.  Opt out
    # per request with ``X-Proxy-Search-Enrichment: off``.
    if request.headers.get("x-proxy-search-enrichment", "").strip().lower() != "off":
        messages = await enrich_thin_search_results(messages)
    # Outbound image downscaling (R1 carve-out): a 3000×4000 image crashed
    # llama-professional with a Vulkan device-lost core dump (2026-08-12).
    # Oversized images are downscaled on the OUTBOUND copy only; the
    # client's stored conversation and the DB audit copy are never touched.
    # Opt out per request with ``X-Proxy-Image-Downscale: off``.
    if request.headers.get("x-proxy-image-downscale", "").strip().lower() != "off":
        messages = await downscale_images(messages)
    header = request.headers.get("x-proxy-context-governance", "")
    if header.strip().lower() == "off":
        return messages
    context_window = RUNTIME_CONTEXT_WINDOWS.get(model_key)
    if not context_window:
        return messages
    return await asyncio.to_thread(
        apply_context_governance,
        messages,
        model_key=model_key,
        context_window=context_window,
        max_output_tokens=max_tokens,
    )


def _priming_caller_for(headers: dict[str, str], caller_type: str) -> str:
    """The priming registration key for a request: the nanobot's
    user-agent gets the stable "nanobot" key (its apiKey is the shared
    AGENTIC token — the generic caller would thrash the observed
    registration); everyone else uses the discriminated caller type.
    """
    ua = headers.get("user-agent", "").lower()
    if "nanobot" in ua:
        return "nanobot"
    return caller_type or "unknown"


async def _reclassify_gated(
    classification: dict[str, Any],
    user_text: str,
    *,
    port: int = 0,
) -> dict[str, Any]:
    """Professional reclassification (user-approved 2026-08-09; gated
    2026-08-11): the 2B frontdesk under-judges complex work, so ask the
    professional to reclassify BEFORE answering — but ONLY when the
    frontdesk flags medium/high complexity.  The gate restores the fast
    path for simple requests: the reclass costs a full ~12s professional
    generation and its KV-cache is NOT reusable by the answering pass
    (the system prompts diverge at the first token).  The reclassified
    intent/priority/complexity replace the frontdesk's values and the
    proxy assigns the reclass-recommended sampling parameters to the
    answering call.  Best-effort: any failure keeps the frontdesk's
    classification.  Returns the reclass dict (empty when gated off or
    failed).
    """
    # The gate runs the professional second opinion when the frontdesk
    # flags medium/high complexity OR the request is a coding task
    # (intent CODE).  The frontdesk UNDER-JUDGES complex work — its
    # complexity rating is the unreliable signal — so coding tasks
    # always reclassify (2026-08-11: a medium-complexity coding task
    # rated low by the frontdesk skipped the reclass entirely).
    intent = classification.get("intent", "")
    if (
        intent != "CODE"
        and classification.get("complexity", "low") not in ("medium", "high")
    ):
        return {}
    try:
        reclass = await reclassify_with_professional(
            user_text, model_port=port,
        )
    except (httpx.HTTPError, OSError, ValueError):
        return {}
    if reclass.get("intent"):
        classification["intent"] = reclass["intent"]
        classification["priority"] = reclass.get(
            "priority", classification.get("priority", 2),
        )
        classification["complexity"] = reclass.get(
            "complexity", classification.get("complexity", "low"),
        )
        logger.info(
            "Professional reclassified: intent=%s priority=%s complexity=%s",
            classification["intent"], classification["priority"],
            classification["complexity"],
        )
    return reclass


async def chat_completions(request: Request) -> Response:
    """
    OpenAI-compatible chat completions endpoint.

    Routing logic:

    1. Parse request body (messages, model, temperature, top_p, max_tokens, tools).
    2. Determine lane from headers (``sk-ide-pass`` → Lane B).
    3. Lane A: classify with 2B Front Desk → intent, priority, project, is_factual.
    4. Lane B: bypass frontdesk, intent=CODE, priority=1.
    5. Semantic cache check for factual queries.
    6. Resolve route (CHAT/TOOL → professional; heavy intents enqueued).
    7. Handle embedded commands (/pause, /resume, /cloud).
    8. Stream response via SSE, with cooling lifecycle.
    """
    state = request.app.state
    db = state.database
    systemd = state.systemd
    cooler = state.cooler
    hw = state.hardware

    # ---- Parse request body -----------------------------------------------
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    messages: list[dict[str, Any]] = body.get("messages", [])
    if not messages:
        return JSONResponse({"error": "messages array required"}, status_code=400)

    # ---- Picture validation, before stop checks or any classification ------
    # A picture request is either rejected here (support off, or a malformed
    # part) or passed on unchanged apart from the outbound downscale step.
    if _request_has_image(messages):
        if not VISION_ENABLED:
            return JSONResponse(
                {"error": {
                    "message": "Picture input is disabled on this proxy",
                    "type": "invalid_request_error",
                }},
                status_code=400,
            )
        picture_error = _validate_pictures(messages)
        if picture_error is not None:
            return JSONResponse(
                {"error": {
                    "message": picture_error,
                    "type": "invalid_request_error",
                }},
                status_code=400,
            )

    # ---- Stop validation, before classification, enqueue or upstream call --
    # PolyStrata accepts one string or a list of at most four strings. Keep
    # the client's value unchanged; never send proxy default stops here.
    stop_value = body.get("stop")
    stop_payload: Any = None
    if stop_value is not None:
        if isinstance(stop_value, str):
            stop_payload = stop_value
        elif isinstance(stop_value, list) and all(
            isinstance(seq, str) for seq in stop_value
        ):
            if len(stop_value) > MAX_STOP_SEQUENCES:
                return JSONResponse(
                    {"error": {
                        "message": "stop accepts at most 4 sequences",
                        "type": "invalid_request_error",
                    }},
                    status_code=400,
                )
            stop_payload = stop_value
        else:
            return JSONResponse(
                {"error": {
                    "message": "stop accepts at most 4 sequences",
                    "type": "invalid_request_error",
                }},
                status_code=400,
            )

    requested_model = body.get("model", "auto").lower()
    tools = body.get("tools", None)
    # The proxy always streams to llama.cpp internally, but a client that
    # did NOT request streaming expects a JSON ChatCompletion body back
    # (OpenAI non-streaming semantics — the default when ``stream`` is
    # omitted or false).  nanobot's dream/heartbeat cron calls the
    # provider non-streaming, and the OpenAI SDK only sends
    # ``"stream": true`` when streaming is requested, so the request
    # body arrives WITHOUT the field.  Without this default the proxy
    # returned raw SSE text, the SDK stored it as the assistant message,
    # and zero tool_calls were parsed.  See ``_collect_chat_completion``.
    client_stream = bool(body.get("stream", False))
    max_tokens = body.get("max_tokens")
    if max_tokens is None:
        max_tokens = 4096

    # ---- Discriminate caller type ------------------------------------------
    headers = dict(request.headers)
    caller_type = discriminate_caller(headers)
    lane_b = is_lane_b(headers)
    is_dream = False

    # ---- Prepare messages (Glass Pipe Rule: NO text alteration) ------------
    processed_messages: list[dict[str, Any]] = list(messages)  # Shallow copy

    # ---- Lane B (IDE passthrough): bypass frontdesk ----------------------
    if caller_type == "IDE" or lane_b:
        # Classic IDE clients (aider/cline/vscode) get no tools — they
        # handle text-only model responses.  opencode is different: it is
        # an agent framework that sends its OWN tool definitions and
        # executes the model's tool calls itself, so its tools must be
        # forwarded or its agent loop degrades to text-only answers.
        if "opencode" not in request.headers.get("user-agent", "").lower():
            tools = None
        # Messages pass through unchanged
        logger.info("Lane B (IDE passthrough) — bypassing frontdesk")
    elif caller_type == "AGENTIC":
        # ---- AGENTIC: handle tool loops and inject native tools -------------
        # Strip "llama-" prefix if present for domain matching
        model_domain = requested_model
        if model_domain.startswith("llama-"):
            model_domain = model_domain.replace("llama-", "")

        # Dream detection via Nanobot template phrases (see routing.py).
        # Template phrases like "extract new facts from conversation history"
        # only appear in Nanobot's autonomous dream tasks — they do NOT
        # appear in regular chat, making them a reliable fingerprint.
        raw_text = " ".join(
            m.get("content", "") for m in processed_messages
            if isinstance(m.get("content"), str)
        ).lower()
        is_dream = await is_dream_process(raw_text)

        effective_domain = model_domain if model_domain in (
            "coder", "architect", "professional", "creative", "scholar",
        ) else "standard"

        # Tool loop detection — strip tools on detected loops to prevent
        # agentic death spirals.  No prompt content is injected (Glass Pipe).
        # Frontends own tool execution; the proxy only strips access to halt
        # runaway loops.  Native tool injection (web_search) and tool usage
        # instructions will be provided via MCP server in a future iteration.
        is_looping, loop_reason = await detect_tool_loops(
            processed_messages,
            domain=effective_domain,
            database=db,
        )

        if is_looping:
            logger.warning(
                "Tool loop detected for domain '%s': %s — stripping tools",
                effective_domain, loop_reason,
            )
            tools = None

    # ---- Build full conversation context for frontdesk classification ------
    # Uses newest-first truncation: the latest user message is ALWAYS
    # fully preserved.  Older messages are dropped first when the
    # 2000-char budget is exceeded.  This ensures the 2B model sees
    # the complete current request with recent context for references.
    MAX_CONTEXT_CHARS = 2000

    context_messages = []
    total_chars = 0

    for m in reversed(processed_messages):
        role = m.get("role", "")
        content = m.get("content", "")
        if not isinstance(content, str) or not content.strip():
            continue
        line = f"[{role}]: {content}\n"
        if total_chars + len(line) > MAX_CONTEXT_CHARS:
            if not context_messages:
                # The newest message alone exceeds the budget.  Keep its
                # head instead of returning an EMPTY dump: classification
                # and the keyword heuristics must still see the real input
                # (an empty dump was classified CHAT, skipping the coding
                # gate and sending coding tasks to the chat model).
                line = line[:MAX_CONTEXT_CHARS]
            else:
                break
        context_messages.insert(0, line)  # Prepend for chronological order
        total_chars += len(line)

    user_text = "".join(context_messages).strip()

    # ---- Handle embedded commands -------------------------------------------
    # Embedded commands (/pause, /resume, /cloud, /opencode) are only
    # meaningful when the USER typed them in their LATEST message.  The
    # context dump carries full conversation history, so matching against
    # it would mis-route whenever history merely MENTIONS a command — e.g.
    # a tool result containing file paths like ``.../.git/opencode`` or
    # ``<home>/.opencode/bin/opencode`` matched the unanchored
    # /opencode regex and routed every follow-up to the opencode bridge.
    last_user = _last_user_text(processed_messages)
    pause_match = _PAUSE_RE.search(last_user) if last_user else None
    if pause_match:
        duration_mins = int(pause_match.group(1)) if pause_match.group(1) else 60
        return await _handle_pause_command(duration_mins, state)

    # /resume
    if last_user and _RESUME_RE.search(last_user):
        return await _handle_resume_command(state)

    # /cloud
    if last_user and _CLOUD_RE.search(last_user.lower()):
        return await _handle_cloud_command(last_user)

    # /opencode — direct the request to the opencode agent instead of a
    # local model (the programmatic escape hatch for coding tasks).
    if last_user and _OPENCODE_RE.search(last_user.lower()):
        return await _handle_opencode_command(last_user, request.app)

    # model: "opencode" — client picked the opencode bridge model.  This
    # bypasses llama routing entirely: the task goes to the headless
    # opencode serve backend (the gentle-orchestrator agent).
    session_key = _resolve_session_id(processed_messages, request.app)
    if requested_model in BRIDGE_MODEL_KEYS:
        resp = await _handle_opencode_request(
            processed_messages,
            client_stream,
            session_map=await _opencode_session_state(request.app),
            session_key=session_key,
            pending_permissions=_pending_permissions_state(request.app),
        )
        await _persist_opencode_sessions(request.app)
        return resp

    # Pinned opencode session continuation: a previous opencode task in
    # THIS conversation ended with a clarifying question (or is still
    # active).  Route the follow-up to the SAME agent session so it can
    # answer the question / continue with the new instruction.  Skip when
    # the last assistant message is the pending coding-decision question
    # — that turn is owned by the gate (the user's "opencode"/"local"
    # answer must resolve the routing, never become the agent's task).
    pinned = (await _opencode_session_state(request.app)).get(session_key)
    if pinned and _find_coding_question_index(processed_messages) is None:
        answer = _last_user_text(processed_messages)
        # Pending external_directory WRITE permission from the previous
        # stream: the agent is paused waiting on the gate.  Parse the user's
        # reply into a permission response and POST it so the tool resumes.
        # A non-answering backend (the secure server, whose own
        # opencode-perm resolves prompts out-of-band) never stores a pending
        # entry, and must never POST an answer even if one somehow lingers —
        # the flag guard keeps that path impossible.
        pending_permission = _pending_permissions_state(request.app).get(pinned)
        if pending_permission and BACKEND.answers_permissions:
            pid, is_write = pending_permission
            permission_response = _parse_permission_answer(
                answer or "continue", write=is_write,
            )
            await _post_permission_response(pinned, pid, permission_response)
            _pending_permissions_state(request.app).pop(pinned, None)
            logger.info(
                "Answered pending permission %s for session %s (%s)",
                pid[:16], pinned[:16], permission_response,
            )
        logger.info(
            "Resuming pinned opencode session for %s (answer=%r)",
            session_key[:16], answer[:60],
        )
        resp = await _opencode_task_response(
            answer or "continue",
            client_stream,
            session_map=await _opencode_session_state(request.app),
            session_key=session_key,
            pending_permissions=_pending_permissions_state(request.app),
        )
        await _persist_opencode_sessions(request.app)
        return resp

    # ---- Dream/soul fast-path: bypass frontdesk, route to professional ----
    if is_dream:
        logger.info("Dream/soul process detected — routing to professional (priority 3)")
        port = await systemd.get_port("professional")
        route = RouteDecision(
            model_key="professional",
            port=port,
            is_cpu_fallback=False,
            hardware_path="hybrid",
            priority=3,
            intent="ARCHITECT",
            project_id="soul",
            is_factual=False,
            is_lane_b=False,
            bypass_frontdesk=True,
            tools_required=False,
        )
        # Jump straight to payload building, skipping frontdesk + cache.
        # One effective mode for the dream path; its sampling set wins over
        # any client value for the six sampling fields.
        mode = resolve_effective_mode(
            "DREAM",
            body=body,
            headers=headers,
            has_image=_request_has_image(processed_messages),
            table=state.sampling_table,
        )
        sampling = state.sampling_table.sampling_for_mode(mode) if state.sampling_table else {}
        resolved = _resolve_sampling(body, sampling, client_owns_sampling=False)
        parameters = {**resolved, "max_tokens": max_tokens}
        supplied = [field for field in resolved if field in sampling]

        job_id = str(uuid.uuid4())
        if db:
            job_id = await db.enqueue_job(
                messages_json=json.dumps(processed_messages),
                priority=3,
                intent="ARCHITECT",
                project_id="soul",
                tools_json=json.dumps(tools) if tools else None,
                parameters_json=json.dumps(parameters),
                lane="lane_a",
                is_lane_b=False,
                caller_type="AGENTIC",
            )
        payload = {
            "messages": await _govern_messages(
                request,
                processed_messages,
                model_key="professional",
                max_tokens=int(max_tokens),
                has_tools=bool(tools),
            ),
            **resolved,
            "max_tokens": max_tokens,
            "stream": True,
            "reasoning_effort": mode,
        }
        if stop_value is not None:
            payload["stop"] = stop_payload
        if tools:
            payload["tools"] = tools

        proxy_preamble: list[str] = []
        if supplied:
            params_replaced_payload = {
                "kind": "params_replaced",
                "ts": int(time.time()),
                "data": {
                    "model": "professional",
                    "mode": mode,
                    "replaced": supplied,
                    "values": {field: resolved[field] for field in supplied},
                },
            }
            proxy_preamble.append(
                _make_proxy_event("kinver.proxy.params_replaced", params_replaced_payload)
            )

        from cooling import CoolingStateMachine
        hardware_path = CoolingStateMachine.hardware_path_for_model("professional")
        session_id = _resolve_session_id(processed_messages, request.app)
        chat_stream, err = await _open_upstream(
            endpoint=route.model_key, payload=payload, port=route.port, headers={},
        )
        if err is not None:
            if db:
                try:
                    await db.fail_job(job_id)
                except (OSError, ValueError):
                    logger.exception("Failed to mark job %s failed", job_id)
            return err
        stream_gen = _event_stream_with_model_startup(
            state=state, app=request.app, route=route, payload=payload, fwd_headers={},
            job_id=job_id, project_id="soul",
            processed_messages=processed_messages,
            requested_model="professional",
            hardware_path=hardware_path,
            proxy_preamble=proxy_preamble,
            session_id=session_id,
            chat_stream=chat_stream,
        )
        if not client_stream:
            # Non-streaming client (e.g. nanobot dream/heartbeat): return
            # a JSON ChatCompletion assembled from the SSE stream.
            try:
                body, status = await _collect_chat_completion(stream_gen)
            finally:
                # aclose is idempotent, so the generator's own close is safe.
                await chat_stream.aclose()
            return JSONResponse(body, status_code=status)
        return StreamingResponse(
            stream_gen,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
            # Close the opened upstream stream even if the client disconnects
            # before the SSE generator starts and its finally can run.
            background=BackgroundTask(chat_stream.aclose),
        )

    # ---- Lane A: classify intent via 2B Front Desk --------------------------
    # Check if the conversation already has tool calls in progress (from
    # a previous tool-calling interaction in this session).  If so, skip
    # frontdesk classification entirely and preserve the classified route —
    # reclassifying mid-tool-flow causes wrongful model switches that break
    # the tool execution chain.
    # Check if the LAST message in the conversation is a tool_call or tool
    # result (mid-tool-flow).  Only skip frontdesk when the model is actively
    # executing tools — NOT when the user sends a new message after a
    # previous tool-calling interaction.  This prevents "Tell me a joke"
    # from being misclassified as TOOL simply because the conversation
    # history contains old tool_calls.
    last_msg = processed_messages[-1] if processed_messages else {}
    has_tool_calls = (
        last_msg.get("role") == "assistant" and "tool_calls" in last_msg
    ) or (
        last_msg.get("role") == "tool"
    )

    classification: dict[str, Any] = {
        "is_valid": True,
        "intent": "CHAT",
        "priority": 2,
        "complexity": "low",
        "project_name": "general",
        "is_factual": False,
        "tools_required": False,
    }

    # The professional's reclassification result (populated in the
    # frontdesk branch below; empty for mid-tool-flow so the parameters
    # section below never sees an unbound name).
    reclass: dict[str, Any] = {}

    if has_tool_calls:
        # Conversation already has tool calls — preserve the classified
        # route, don't let frontdesk reclassify and switch models
        classification["intent"] = "TOOL"
        classification["tools_required"] = True
        logger.info(
            "Mid-tool-flow detected (%d messages with tool_calls) — "
            "skipping frontdesk, preserving classified route",
            sum(1 for m in processed_messages
                if m.get("role") in ("assistant", "tool")
                and ("tool_calls" in m or m.get("role") == "tool")),
        )
    elif _request_has_image(processed_messages):
        # Image requests: the frontdesk classifier cannot see images and
        # misroutes them (e.g. to CODE) from the text alone.  Force the
        # IMAGE intent — always professional, with the image profile's
        # sampling parameters (R17 lookup via the "image" bucket).
        classification["intent"] = "IMAGE"
        classification["priority"] = 2
        logger.info(
            "Image request detected — frontdesk bypassed, intent forced to IMAGE",
        )
    elif not lane_b and caller_type != "IDE":
        # Resolve the frontdesk port live from the systemd unit file so
        # that ``call_llm()`` connects to the correct port.  Falls back
        # to 0 (hard-coded dict) if systemd resolution fails.
        frontdesk_port = await systemd.get_port("frontdesk")

        # Extract tool names from the client-provided tools array so the
        # frontdesk knows what tools are available when deciding
        # tools_required.  Example: {"type":"function","function":{"name":"web_search"}} → "web_search"
        available_tool_names = None
        if tools:
            available_tool_names = [
                t.get("function", {}).get("name", "")
                for t in tools
                if isinstance(t, dict)
            ]

        classification = await classify_with_frontdesk(
            user_text,
            frontdesk_port=frontdesk_port,
            available_tool_names=available_tool_names,
        )
        logger.info(
            "Frontdesk classified: intent=%s priority=%s project=%s factual=%s",
            classification.get("intent"),
            classification.get("priority"),
            classification.get("project_name"),
            classification.get("is_factual"),
        )

        systemd_state = getattr(request.app.state, "systemd", None)
        reclass_port = 0
        if systemd_state is not None:
            reclass_port = await systemd_state.get_port("professional")
        reclass = await _reclassify_gated(
            classification, user_text, port=reclass_port,
        )
    else:
        classification["intent"] = "CODE"
        classification["priority"] = 1
        logger.info("Lane B — frontdesk bypassed, intent forced to CODE")

    # ---- Code keyword heuristic FIRST (dominates tool keywords) ----------
    # The 2B frontdesk sometimes misses explicit coding requests ("write a
    # python script") and classifies them as CHAT, which would skip the
    # coding-decision gate and the code profile.  Force CHAT → CODE when
    # the query carries a strong coding signal.  Over-detection is safe:
    # CODE and CHAT both route to Professional.
    #
    # CRITICAL ORDERING: this runs BEFORE the tool-keyword heuristic.  A
    # coding request whose description happens to mention live-data words
    # ("write a script that checks tomorrow's forecast") matches BOTH
    # keyword sets; the coding instruction is the user's intent and must
    # win, or the request silently skips the coding gate and the task is
    # never routed to OpenCode.
    if classification.get("intent") == "CHAT":
        user_lower = user_text.lower()
        for kw in CODE_KEYWORDS:
            if kw in user_lower:
                logger.info(
                    "Code keyword '%s' matched — overriding CHAT → CODE", kw,
                )
                classification["intent"] = "CODE"
                break
        else:
            # A conversation that already made a coding decision is a
            # coding conversation — follow-ups reference "the script" /
            # "make it run on login" and rarely repeat explicit code
            # keywords.  Treat them as CODE so they continue on the
            # cached pathway (opencode or local) instead of dropping to
            # the plain chat model.
            session_id = _resolve_session_id(processed_messages, request.app)
            if session_id and session_id in _coding_decision_state(request.app):
                logger.info(
                    "Cached coding decision — treating follow-up as CODE",
                )
                classification["intent"] = "CODE"

    # ---- Tool keyword heuristic: safety net for 2B frontdesk limitations ---
    # If the 2B frontdesk classified as CHAT but the query contains obvious
    # tool-triggering keywords (weather, file I/O, web search, exec), force
    # intent to TOOL.  Over-detection is safe because TOOL-routed requests
    # reach a capable model (professional) that handles plain chat too.
    # Runs AFTER the code heuristic so a coding instruction with incidental
    # tool words ("write a script that checks tomorrow's forecast") is not
    # hijacked into TOOL.
    if classification.get("intent") == "CHAT":
        user_lower = user_text.lower()
        for kw in TOOL_KEYWORDS:
            if kw in user_lower:
                logger.info(
                    "Tool keyword '%s' matched — overriding CHAT → TOOL", kw,
                )
                classification["intent"] = "TOOL"
                classification["tools_required"] = True
                break

    # ---- Scholar keyword heuristic: safety net for 2B frontdesk limits ----
    # The 2B frontdesk misses deep-research phrasings ("compare transformer
    # architectures BERT vs GPT vs T5" came back CHAT), and SCHOLAR routes
    # to a DIFFERENT model (scholar) — unlike CHAT/TOOL/CODE which all
    # collapse onto professional.  This net is the only guard between a
    # research request and the wrong specialist.  Runs after CODE (a coding
    # instruction with research words is still code) but before factual, and
    # is intentionally broad: over-detection to scholar is bounded by the
    # comparison/research vocabulary being rare in plain chat.
    if classification.get("intent") == "CHAT":
        user_lower = user_text.lower()
        for kw in SCHOLAR_KEYWORDS:
            if kw in user_lower:
                logger.info(
                    "Scholar keyword '%s' matched — overriding CHAT → SCHOLAR", kw,
                )
                classification["intent"] = "SCHOLAR"
                break

    # ---- Factual keyword heuristic: make the semantic cache useful --------
    # The 2B frontdesk's is_factual is unreliable (it marked "what is the
    # capital of france" as non-factual), starving the semantic cache.
    # Force it for obvious factual phrasings so repeat factual questions
    # are served from cache without waking the GPU.
    if not classification.get("is_factual"):
        user_lower = user_text.lower()
        for kw in FACTUAL_KEYWORDS:
            if kw in user_lower:
                classification["is_factual"] = True
                break

    # ---- Invalid-input interception (frontdesk is_valid + noise guard) ------
    # The 2B frontdesk's ``is_valid`` signal was computed but never acted
    # on: complete nonsense still burned the professional model.  Intercept
    # it here.  The deterministic noise guard fires on its own (the 2B's
    # is_valid is inconsistent); the ``is_valid`` signal additionally
    # catches pure-alpha mash like ``asdfghjkl``, guarded by the word-count
    # check so short-but-meaningful queries ("help") are never blocked.
    #
    # Mid-tool-flow requests (last message is a tool call or tool result)
    # are NEVER intercepted: their context dump includes tool results that
    # can legitimately look like noise (short numbers, JSON, "True"), and
    # intercepting would break an in-flight tool chain mid-stream.
    if not has_tool_calls and (_is_deterministic_noise(user_text) or (
        classification.get("is_valid") is False
        and _looks_like_gibberish(user_text)
    )):
        logger.info(
            "Intercepting nonsense input (%r)",
            user_text[:60],
        )
        return await _plain_completion(
            "⚡ I couldn't understand that message — it looks like it may "
            "have been garbled. Could you rephrase it?",
            client_stream,
        )

    # ---- Semantic cache check for factual queries ---------------------------
    if classification.get("is_factual"):
        cached = await check_semantic_cache(user_text, True, db)
        if cached:
            logger.info("Returning cached response for factual query")
            return await _stream_cached_response(
                cached, requested_model, client_stream=client_stream,
            )

    # ---- Resolve route (GPU-aware) ------------------------------------------
    route: RouteDecision
    if lane_b or caller_type == "IDE":
        # Lane B: always route to professional (35B MoE)
        port = await systemd.get_port("professional")
        route = RouteDecision(
            model_key="professional",
            port=port,
            is_cpu_fallback=False,
            hardware_path="gpu",
            priority=1,
            intent="CODE",
            project_id="general",
            is_factual=False,
            is_lane_b=True,
            bypass_frontdesk=True,
        )
    else:
        # Lane A: GPU-aware routing.  CHAT/TOOL contention with a
        # specialist routes to Professional unconditionally.
        route = await resolve_route_for_lane_a(
            classification, systemd,
            has_tool_history=has_tool_calls,
        )

    # ---- Client-named-model override (R19) ---------------------------------
    # When the client picks a specific model (not "auto"), use it directly
    # instead of the frontdesk-classified one. Lane B / IDE passthrough is
    # exempt — it always pins "professional" by design.  intent is preserved
    # so it still feeds classification.
    #
    # Also clears route.is_cpu_fallback: the override is an explicit client
    # request, not a fallback — the hotswap wrapper at routes.py:871
    # suppresses the cold-start when this flag is True, which would break
    # transitions like "GPU busy with coder → explicit
    # Scholar request".  Without this line, the specialist port is never
    # started and the stream ends in 'All connection attempts failed'.
    client_named_model = False
    if (
        not route.is_lane_b
        and requested_model != "auto"
        and requested_model in ALL_MODEL_KEYS
        and route.model_key != requested_model
    ):
        route.model_key = requested_model
        route.port = await systemd.get_port(requested_model)
        route.hardware_path = "cpu" if requested_model in CPU_MODELS else "gpu"
        route.is_cpu_fallback = False
        client_named_model = True
        logger.info(
            "Client-named model override: %s → %s",
            route.model_key, requested_model,
        )

    # ---- Coding-task decision gate -------------------------------------------
    # Coding requests from non-opencode clients get a one-turn choice:
    # route to OpenCode (the bridge) or the local code pathway (Professional).
    # Requests from opencode itself (Lane B / IDE) skip the gate and go
    # straight to the local model (loop-prevention requirement).
    # ``session_id`` is only resolved inside the AGENTIC branch above; the
    # accessor is idempotent (cached by first-user-message hash) so resolving
    # it here is safe for every caller.
    gate_session_id = _resolve_session_id(processed_messages, request.app)
    gate_response = await _apply_coding_decision_gate(
        app=request.app,
        messages=processed_messages,
        session_id=gate_session_id,
        client_stream=client_stream,
        route=route,
        has_tool_calls=has_tool_calls,
    )
    if gate_response is not None:
        return gate_response

    # ---- Extract project context for database ---------------------------------
    ctx = extract_project_context(user_text)
    project_name = ctx["project"] if ctx["project"] != "general" else classification.get("project_name", "general")

    # ---- Create project in database ------------------------------------------
    project_id = "general"
    if db:
        project_id = await db.get_or_create_project(project_name, ctx.get("root", ""))

    # ---- Update application state -------------------------------------------
    state.active_priority = route.priority
    # Only update active_heavy_model for GPU routes — never clear to None
    # when routing to a CPU-only model, because a heavy GPU model may still
    # be actively streaming for an ongoing generation.  Clearing it would
    # trigger cleanup logic that kills the in-progress stream.
    if route.hardware_path == "gpu":
        state.active_heavy_model = route.model_key
    state.requests_served += 1

    # ---- Resolve one effective mode and its sampling set -------------------
    # A client-named model keeps its own values, on Lane B too (Glass Pipe);
    # auto takes the mode's set. The reclassifier's suggested sampling values
    # are ignored.
    client_owns_sampling = requested_model != "auto"
    task_key = "LANE_B" if route.is_lane_b else route.intent
    mode = resolve_effective_mode(
        task_key,
        body=body,
        headers=headers,
        has_image=_request_has_image(processed_messages),
        table=state.sampling_table,
    )
    sampling = state.sampling_table.sampling_for_mode(mode) if state.sampling_table else {}
    resolved = _resolve_sampling(body, sampling, client_owns_sampling)
    parameters = {**resolved, "max_tokens": max_tokens}
    # A direct call replaces nothing, so it must not announce a replacement.
    supplied = [] if client_owns_sampling else [
        field for field in resolved if field in sampling
    ]

    # ---- Register job in database -------------------------------------------
    job_id = str(uuid.uuid4())
    if db:
        job_id = await db.enqueue_job(
            messages_json=json.dumps(processed_messages),
            priority=route.priority,
            intent=route.intent,
            project_id=project_id,
            tools_json=json.dumps(tools) if tools else None,
            parameters_json=json.dumps(parameters),
            lane="lane_b" if route.is_lane_b else "lane_a",
            is_lane_b=route.is_lane_b,
            caller_type=caller_type,
            model_override=requested_model if requested_model != "auto" else None,
        )

    # ---- Build payload for target model ------------------------------------
    payload = {
        "messages": await _govern_messages(
            request,
            processed_messages,
            model_key=route.model_key,
            max_tokens=int(max_tokens),
            has_tools=bool(tools),
        ),
        **resolved,
        "max_tokens": max_tokens,
        "stream": True,
        "reasoning_effort": mode,
    }
    if stop_value is not None:
        payload["stop"] = stop_payload
    if tools:
        payload["tools"] = tools

    # Forward the remaining OpenAI fields. The six sampling fields and
    # reasoning_effort are owned by the resolved mode, never by this loop.
    for field in OPENAI_FORWARD_FIELDS:
        if field in SAMPLING_FIELDS or field == "reasoning_effort":
            continue
        if body.get(field) is not None:
            payload[field] = body[field]

    # Glass Pipe on a direct call: the client's thinking budget passes through,
    # and an unknown effort reaches PolyStrata, which answers with a 400.
    if client_owns_sampling:
        if body.get("thinking_budget_tokens") is not None:
            payload["thinking_budget_tokens"] = body["thinking_budget_tokens"]
        client_effort = body.get("reasoning_effort")
        if isinstance(client_effort, str) and client_effort and normalize_effort(client_effort) is None:
            payload["reasoning_effort"] = client_effort

    # ---- Forward headers for Lane B ----------------------------------------
    fwd_headers: dict[str, str] = {}
    if route.is_lane_b:
        fwd_headers["X-IDE-Mode"] = "true"

    # ---- Determine cooling hardware path -----------------------------------
    # Resolve from the cooling module's classification.  This ensures
    # hybrid models (architect, coder, creative, professional, scholar)
    # write to BOTH CPU and GPU IPC files, CPU-only models (frontdesk)
    # write only to CPU, and GPU-only models (chatter) write
    # only to GPU.
    from cooling import CoolingStateMachine
    hardware_path = CoolingStateMachine.hardware_path_for_model(route.model_key)

    # Announce the sampling values the proxy supplied on an auto request.
    proxy_preamble: list[str] = []
    if supplied:
        params_replaced_payload = {
            "kind": "params_replaced",
            "ts": int(time.time()),
            "data": {
                "model": route.model_key,
                "mode": mode,
                "replaced": supplied,
                "values": {field: resolved[field] for field in supplied},
            },
        }
        proxy_preamble.append(
            _make_proxy_event("kinver.proxy.params_replaced", params_replaced_payload)
        )

    # ---- Build & return the SSE stream --------------------------------------
    logger.info(
        "Routing to %s (lane=%s intent=%s priority=%d cpu_fallback=%s)",
        route.model_key,
        "lane_b" if route.is_lane_b else "lane_a",
        route.intent,
        route.priority,
        route.is_cpu_fallback,
    )

    chat_stream, err = await _open_upstream(
        endpoint=route.model_key, payload=payload, port=route.port, headers=fwd_headers,
    )
    if err is not None:
        if db:
            try:
                await db.fail_job(job_id)
            except (OSError, ValueError):
                logger.exception("Failed to mark job %s failed", job_id)
        return err
    stream_gen = _event_stream_with_model_startup(
        state=state,
        app=request.app,
        route=route,
        payload=payload,
        fwd_headers=fwd_headers,
        job_id=job_id,
        project_id=project_id,
        processed_messages=processed_messages,
        requested_model=requested_model,
        hardware_path=hardware_path,
        proxy_preamble=proxy_preamble,
        client_named_model=client_named_model,
        session_id=_resolve_session_id(processed_messages, request.app),
        cache_query=user_text if classification.get("is_factual") else "",
        chat_stream=chat_stream,
    )
    if not client_stream:
        # Non-streaming client: return a JSON ChatCompletion assembled
        # from the SSE stream (see ``_collect_chat_completion``).
        try:
            body, status = await _collect_chat_completion(stream_gen)
        finally:
            # aclose is idempotent, so the generator's own close is safe.
            await chat_stream.aclose()
        return JSONResponse(body, status_code=status)
    return StreamingResponse(
        stream_gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
        # Close the opened upstream stream even if the client disconnects
        # before the SSE generator starts and its finally can run.
        background=BackgroundTask(chat_stream.aclose),
    )


# ---------------------------------------------------------------------------
# Upstream preflight — know the status before building any downstream response
# ---------------------------------------------------------------------------

async def _open_upstream(
    *,
    endpoint: str,
    payload: dict[str, Any],
    port: int,
    headers: dict[str, str],
) -> tuple[Optional[ChatStream], Optional[JSONResponse]]:
    """Open the upstream stream, or return the error response to send instead.

    ``asyncio.CancelledError`` is deliberately not caught: a caller that is
    cancelled must stay cancelled.
    """
    try:
        chat_stream = await open_chat_stream(
            endpoint=endpoint,
            payload=payload,
            port=port,
            headers=headers,
        )
        return chat_stream, None
    except UpstreamHTTPError as exc:
        upstream_name = "PolyStrata" if endpoint != "cloud" else "Upstream service"
        message = f"{upstream_name} returned HTTP {exc.status_code}"
        if exc.body:
            message += f": {exc.body}"
        error_body: dict[str, Any] = {
            "error": {
                "message": message,
                "type": "rate_limited" if exc.status_code == 429 else "upstream_error",
            },
        }
        response_headers: dict[str, str] = {}
        if exc.retry_after is not None:
            response_headers["Retry-After"] = str(max(1, int(exc.retry_after)))
        return None, JSONResponse(
            error_body,
            status_code=exc.status_code,
            headers=response_headers or None,
        )
    except UpstreamUnavailableError:
        return None, JSONResponse(
            {
                "error": {
                    "message": f"PolyStrata is not available on port {port}",
                    "type": "service_unavailable",
                },
            },
            status_code=503,
        )


# ---------------------------------------------------------------------------
# SSE event stream generator
# ---------------------------------------------------------------------------

async def _event_stream(
    state: "AppState",
    app: FastAPI,
    route: RouteDecision,
    payload: dict[str, Any],
    fwd_headers: dict[str, str],
    job_id: str,
    project_id: str,
    processed_messages: list[dict[str, Any]],
    requested_model: str,
    hardware_path: str,
    proxy_preamble: Optional[list[str]] = None,
    client_named_model: bool = False,
    session_id: str = "",  # SHA-256[:16]:<first_seen_unix> for cross-request loop detection
    cache_query: str = "",  # user_text for semantic-cache storage (factual queries)
    chat_stream: Optional[ChatStream] = None,
) -> AsyncIterator[str]:
    """
    Core SSE streaming generator.

    1. Prefill burst cooling.
    2. Stream chunks from the LLM via ``stream_llm``.
    3. On first chunk: step down cooling to GENERATION.
    4. On [DONE]: complete job in DB, baseline cooling.
    """
    db = state.database
    systemd = state.systemd
    cooler = state.cooler
    # Use the per-conversation session_id (if provided) for tool-loop
    # detection so multi-turn loops (across requests) are caught.  Fall
    # back to job_id for backwards compatibility with callers that
    # don't pass a session_id yet.
    loop_key = session_id or job_id

    # ---- Prefill burst cooling ---------------------------------------------
    if cooler:
        await cooler.prefill_burst(hardware_path)

    first_chunk_seen = False
    full_content: list[str] = []
    chunk_seq = 0
    accumulated = ""
    # State machine for converting Qwen-style text tool calls in
    # delta.content to OpenAI structured delta.tool_calls.  The fixed
    # chat template (froggeric v21) instructs the model to emit
    # <tool_call>...</tool_call> blocks in content, but OpenAI-compatible
    # clients expect delta.tool_calls JSON.  This state machine bridges
    # the two formats.  See proxy/text_to_structured.py.
    text_to_structured = ToolCallTextToStructured()
    # Buffer for accumulating tool call chunks by index, so we can
    # emit a status message with the FULL arguments once the tool call
    # is complete (not per-chunk with partial args).  Each entry is
    # an accumulated tool call dict.
    pending_tool_calls: dict[int, dict[str, Any]] = {}
    # Indices whose native structured tool_calls were already relayed to
    # the client verbatim (llama.cpp parsed them itself).  Re-emitting the
    # accumulated copy at finish would concatenate duplicate arguments at
    # the client (e.g. '{"query":...}{"query":...}') which breaks JSON
    # parsing in OpenAI-compatible clients (nanobot-ai "got str" error).
    # Text-converted calls (the state machine) are NOT in this set: their
    # delivery happens at conversion time in one chunk (see
    # tts_tool_call_indices below), so they need no finish-time emission.
    streamed_tool_call_indices: set[int] = set()
    # Indices of text-converted tool calls (ToolCallTextToStructured).
    # The state machine emits the complete tool_call in one chunk at
    # conversion time (with a unique per-call index), so the finish-time
    # status/emission below must NOT repeat them: a second copy would be
    # concatenated onto the first by per-index-accumulating clients and
    # break JSON parsing, and a duplicate status line would confuse the
    # user.
    tts_tool_call_indices: set[int] = set()

    # Terminal outcome of this stream: completed | failed | cancelled.
    # Stays "unknown" if the generator is closed early (client disconnect
    # delivered as GeneratorExit) so the finally block can mark the job.
    outcome = "unknown"
    stream_source: Optional[AsyncIterator[dict[str, Any]]] = None
    try:
        # ---- Yield proxy-injected preamble events -------------------------
        # These events (e.g. params_replaced) are emitted before the
        # triage status chunk so consumers see substitution signals
        # first.  INSIDE the try: a client disconnect during ANY yield
        # (preamble, triage, stream) reaches the finally and marks the
        # job (2026-08-11).
        if proxy_preamble:
            for event_line in proxy_preamble:
                yield event_line
        # ---- Yield triage metadata as first SSE chunk ---------------------
        # Let the frontend know which model was selected and why, so
        # users see the routing announcement during the model-loading
        # gap.  Skipped mid-tool-flow entirely: the model is continuing
        # a chain it already started, so re-announcing the route adds
        # noise AND feeds the model's own input with repeated "Proxy
        # triage" text.
        last_msg = processed_messages[-1] if processed_messages else {}
        mid_tool_flow = (
            last_msg.get("role") == "assistant" and "tool_calls" in last_msg
        ) or last_msg.get("role") == "tool"
        triage_msg = _build_triage_message(
            route, client_named_model=client_named_model,
        )
        if not mid_tool_flow:
            # Trailing newline: the triage must not run straight into
            # the model's response (2026-08-08).
            yield _make_status_chunk(triage_msg + "\n", kind="triage")
        if chat_stream is not None:
            stream_source = chat_stream
        else:
            # Queue path: no preflighted stream was supplied.
            stream_source = stream_llm(
                endpoint=route.model_key,
                payload=payload,
                port=route.port,
                headers=fwd_headers,
            )
        async for chunk in stream_source:
            # ---- First chunk: step down cooling ------------------------------
            if not first_chunk_seen:
                first_chunk_seen = True
                if cooler:
                    cooler.generation_hold(hardware_path)

            chunk_seq += 1

            # ---- Extract content delta ---------------------------------------
            choices = chunk.get("choices", [])
            delta_content = ""
            if choices:
                delta = choices[0].get("delta", {})
                delta_content = delta.get("content", "")
                if delta_content:
                    full_content.append(delta_content)
                    accumulated += delta_content

            # ---- Persist chunk to database ------------------------------------
            if db and delta_content:
                # Update partial content for crash recovery
                await db.update_partial_content(job_id, accumulated)
                # Record individual chunk
                await db.record_stream_chunk(
                    job_id, chunk_seq, json.dumps(chunk),
                )

            # ---- Convert text tool calls to structured delta.tool_calls ----
            # The Qwen 3.5 chat template instructs the model to emit
            # <tool_call>...</tool_call> blocks as text in delta.content.
            # OpenAI-compatible clients (nanobot-ai) expect structured
            # delta.tool_calls JSON.  The state machine below buffers
            # content across chunks, detects the text-based tool call
            # blocks, parses them, and emits structured chunks while
            # stripping the XML text from delta.content.
            if delta_content:
                tts_emits = text_to_structured.feed(delta_content)
                # When tts_emits is empty, the state machine held the
                # content back because a tool call started but hasn't
                # closed yet: emit nothing for this chunk, and the next
                # chunk will produce the emit when the tool call
                # completes.
                # Emit each tts_emit as a separate SSE chunk, preserving
                # the original chunk's other fields (id, model, role,
                # reasoning_content, finish_reason).
                for tts in tts_emits:
                    # If this is a tool_calls emit, accumulate the tool
                    # call chunks by index so we can emit a status
                    # message with the FULL arguments once complete.
                    if "tool_calls" in tts and tts["tool_calls"]:
                        for tc in tts["tool_calls"]:
                            idx = tc.get("index", 0)
                            tts_tool_call_indices.add(idx)
                            if idx not in pending_tool_calls:
                                pending_tool_calls[idx] = {
                                    "id": tc.get("id", ""),
                                    "type": tc.get("type", "function"),
                                    "function": {
                                        "name": "",
                                        "arguments": "",
                                    },
                                }
                            acc = pending_tool_calls[idx]
                            if "id" in tc and tc["id"]:
                                acc["id"] = tc["id"]
                            if "type" in tc and tc["type"]:
                                acc["type"] = tc["type"]
                            if "function" in tc:
                                func = tc["function"]
                                if "name" in func and func["name"]:
                                    acc["function"]["name"] = func["name"]
                                if "arguments" in func and func["arguments"]:
                                    acc["function"]["arguments"] += func["arguments"]
                    tts_chunk = {
                        "id": chunk.get("id"),
                        "object": "chat.completion.chunk",
                        "created": chunk.get("created"),
                        "model": chunk.get("model"),
                        "system_fingerprint": chunk.get("system_fingerprint"),
                        "choices": [{
                            "index": choices[0].get("index", 0),
                            "delta": tts,
                            "finish_reason": None,
                        }],
                    }
                    yield f"data: {json.dumps(tts_chunk)}\n\n"
            elif not delta_content:
                # No content in this chunk.  Check if it has tool_calls
                # (model produced structured tool calls directly) and
                # accumulate them by index.
                delta_tool_calls = (
                    choices[0].get("delta", {}).get("tool_calls")
                    if choices else None
                )
                if delta_tool_calls:
                    for tc in delta_tool_calls:
                        idx = tc.get("index", 0)
                        streamed_tool_call_indices.add(idx)
                        if idx not in pending_tool_calls:
                            pending_tool_calls[idx] = {
                                "id": tc.get("id", ""),
                                "type": tc.get("type", "function"),
                                "function": {
                                    "name": "",
                                    "arguments": "",
                                },
                            }
                        acc = pending_tool_calls[idx]
                        if "id" in tc and tc["id"]:
                            acc["id"] = tc["id"]
                        if "type" in tc and tc["type"]:
                            acc["type"] = tc["type"]
                        if "function" in tc:
                            func = tc["function"]
                            if "name" in func and func["name"]:
                                acc["function"]["name"] = func["name"]
                            if "arguments" in func and func["arguments"]:
                                acc["function"]["arguments"] += func["arguments"]
                # Emit the original chunk verbatim (it has tool_calls
                # or other fields that need to pass through).
                yield f"data: {json.dumps(chunk)}\n\n"

            # ---- Emit status messages for completed tool calls -----------
            # When the model sets finish_reason (any non-null value), all
            # accumulated tool calls are complete.  NOTE: the verbatim
            # finish_reason chunk is already yielded above (in the elif
            # branch), so the status messages below arrive AFTER it in
            # the native structured-tool_calls path.  Also check for
            # tool loops here (consecutive identical tool calls): if
            # detected, emit a synthetic content warning INSTEAD of the
            # tool_call chunk, so nanobot-ai does not re-execute the
            # same tool.  The model sees the warning in its next turn
            # and is expected to use the previous result or take a
            # fundamentally different approach.
            finish_reason = (
                choices[0].get("finish_reason")
                if choices else None
            )
            if finish_reason and pending_tool_calls:
                looped_indices: set[int] = set()
                for idx, tc in pending_tool_calls.items():
                    sig = _tool_call_signature(tc)
                    if _check_tool_loop(loop_key, sig, app):
                        looped_indices.add(idx)
                # Emit status for non-looped tool calls (the loop warning
                # is emitted by the loop-detection branch below).
                # Text-converted calls got their status line at conversion
                # time, so skip them here to avoid duplicate lines.
                for idx, tc in pending_tool_calls.items():
                    if idx in looped_indices:
                        continue
                    if idx in tts_tool_call_indices:
                        continue
                    status_msg = _format_status(tc)
                    if status_msg:
                        yield _make_status_chunk(
                            status_msg + "\n",
                            kind="tool_status",
                        )
                # Emit the actual tool_calls chunks for non-looped calls.
                # Looped calls are intentionally NOT emitted as
                # tool_calls so nanobot-ai does not re-execute the same
                # tool; instead the warning content chunk below is the
                # sole signal to the client.  Calls already relayed
                # verbatim (native structured tool_calls) are also not
                # re-emitted here: doing so would duplicate the arguments
                # at the client.  Text-converted calls are already fully
                # delivered by the state machine in one chunk, so they are
                # not re-emitted either.
                for idx, tc in pending_tool_calls.items():
                    if idx in looped_indices:
                        continue
                    if idx in streamed_tool_call_indices:
                        continue
                    if idx in tts_tool_call_indices:
                        continue
                    tc_chunk = {
                        "id": chunk.get("id"),
                        "object": "chat.completion.chunk",
                        "created": chunk.get("created"),
                        "model": chunk.get("model"),
                        "system_fingerprint": chunk.get("system_fingerprint"),
                        "choices": [{
                            "index": choices[0].get("index", 0),
                            "delta": {
                                "role": "assistant",
                                "tool_calls": [tc],
                            },
                            "finish_reason": None,
                        }],
                    }
                    yield f"data: {json.dumps(tc_chunk)}\n\n"
                # Emit a synthetic content warning for looped calls.
                # nanobot-ai sees this as the model's response, not as
                # a tool_call to execute.  The model sees this in its
                # next turn and (hopefully) stops calling the same tool.
                for idx, tc in pending_tool_calls.items():
                    if idx not in looped_indices:
                        continue
                    name = tc.get("function", {}).get("name", "?")
                    args_str = tc.get("function", {}).get("arguments", "{}")
                    try:
                        args = json.loads(args_str)
                        args_repr = json.dumps(args, ensure_ascii=False)
                    except (json.JSONDecodeError, ValueError):
                        args_repr = args_str
                    warning = (
                        f"⚠️ Tool loop detected: `{name}` was called "
                        f"{_LOOP_DETECTION_WINDOW}+ times with the same "
                        f"arguments. The proxy has stopped re-executing "
                        f"this call. The previous result is still in the "
                        f"conversation history above. Use that result or "
                        f"take a fundamentally different approach. "
                        f"(Arguments: {args_repr})"
                    )
                    # Emit the loop warning as plain content (NO sentinel)
                    # so it reaches the model's next turn as a corrective
                    # signal — and the user sees why the tool did not run.
                    # The structured event below carries the machine-
                    # readable facts for observability.
                    yield f"data: {json.dumps(_make_system_chunk(warning + '\n'))}\n\n"
                    # Also emit a custom event for observability (the
                    # user's tools, log shippers, etc. can pick this up
                    # without parsing content).
                    yield _make_proxy_event("kinver.proxy.tool_loop_detected", {
                        "job_id": job_id,
                        "tool": name,
                        "arguments": args_str,
                        "ts": int(time.time()),
                    })
                pending_tool_calls = {}

        # ---- Stream completed successfully ----------------------------------
        outcome = "completed"
        if db:
            await db.complete_job(
                job_id,
                finish_reason="stop",
                full_content="".join(full_content),
            )
            # Populate the semantic cache for factual queries so a repeated
            # question is answered from cache without waking the GPU — the
            # frontdesk's ``is_factual`` signal finally pays for itself.
            if cache_query and route.is_factual and full_content:
                try:
                    await db.cache_store(cache_query, "".join(full_content))
                except (sqlite3.Error, OSError, ValueError):
                    logger.debug("Semantic cache store failed (non-critical)")
        yield "data: [DONE]\n\n"

    # AGENTS.md rule 10 permits `except Exception` at the terminal SSE
    # stream boundary: every stream error must be converted to a
    # client-visible SSE error chunk below. Narrowing this would silently
    # truncate client streams on unexpected bugs.
    except asyncio.CancelledError:
        # Client aborted the request (Stop button / task cancellation).
        # Clean up the job so it is not left 'active' and re-processed on
        # restart, then re-raise so the cancellation propagates and the
        # stream actually stops.  The finally block resets cooling.
        # NOTE: awaiting inside a CancelledError handler is interrupted by
        # a re-delivered CancelledError, so the DB write must be shielded
        # and its re-raised cancellation suppressed — otherwise the job is
        # left in whatever state the queue worker's skip-mark set.
        outcome = "cancelled"
        logger.info("Job %s cancelled by client", job_id)
        if db:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(
                    db.cancel_job(job_id, reason="client_cancelled")
                )
        raise
    except Exception as exc:
        outcome = "failed"
        logger.exception("Stream error for job %s: %s", job_id, exc)
        if db:
            await db.fail_job(job_id)
        # C2: the terminal chunk carries an upstream status when one exists,
        # so a non-streaming client gets the same status via the collector.
        if isinstance(exc, UpstreamHTTPError):
            message = str(exc)
            error_type = "upstream_error"
            status: int = exc.status_code
        elif isinstance(exc, UpstreamUnavailableError):
            message = str(exc)
            error_type = "upstream_error"
            status = 503
        else:
            message = f"Proxy stream error: {str(exc)}"
            error_type = "proxy_error"
            status = 502
        error_chunk = json.dumps({
            "error": {
                "message": message,
                "type": error_type,
                "status": status,
            },
        })
        yield f"data: {error_chunk}\n\n"
        yield "data: [DONE]\n\n"

    finally:
        # ---- Close the upstream stream (given or opened here) ---------------
        to_close = chat_stream if chat_stream is not None else stream_source
        if to_close is not None:
            with contextlib.suppress(Exception):
                await to_close.aclose()

        # ---- Client-disconnect fallback -------------------------------------
        # Some frameworks deliver a disconnect as GeneratorExit (the
        # generator is closed) instead of task cancellation.  Neither the
        # CancelledError nor the generic handler catches GeneratorExit, so
        # detect it here: if the stream never reached a terminal outcome,
        # the client went away mid-flight — mark the job cancelled.
        if outcome == "unknown" and db:
            logger.info("Job %s aborted (stream closed early)", job_id)
            await db.cancel_job(job_id, reason="client_cancelled")

        # ---- Baseline cooling -----------------------------------------------
        if cooler:
            cooler.baseline_idle()

        # ---- Update state ---------------------------------------------------
        state.active_priority = 3  # IDLE
        if db:
            await db.purge_stream_chunks(job_id)


# ---------------------------------------------------------------------------
# Model startup wrapper — starts heavy GPU models before streaming
# ---------------------------------------------------------------------------

async def _event_stream_with_model_startup(
    state: "AppState",
    app: FastAPI,
    route: RouteDecision,
    payload: dict[str, Any],
    fwd_headers: dict[str, str],
    job_id: str,
    project_id: str,
    processed_messages: list[dict[str, Any]],
    requested_model: str,
    hardware_path: str,
    proxy_preamble: Optional[list[str]] = None,
    client_named_model: bool = False,
    session_id: str = "",
    cache_query: str = "",
    chat_stream: Optional[ChatStream] = None,
) -> AsyncIterator[str]:
    """
    Wrapper around ``_event_stream`` that ensures heavy GPU models are
    started and ready before attempting to stream.

    For lightweight / CPU-resident models (chatter, frontdesk)
    this is a passthrough — the model should already be running.  For
    heavy GPU models (professional, coder, creative, scholar,
    architect), this performs a hot-swap if the model is not already
    the active heavy model, and streams a "loading" feedback message
    to keep the frontend connection alive during cold start.

    The backup version handled this inside queue_worker → manage_heavy_model
    which ran systemd start + wait_for_port_readiness BEFORE streaming.
    This wrapper brings the same behaviour to the direct-streaming path.
    """
    systemd = state.systemd
    db = state.database
    model_key = route.model_key

    # Only intervene for heavy GPU models that may need cold-starting.
    # CPU-resident and lightweight GPU models should already be running.
    if model_key in _HEAVY_MODEL_KEYS and not route.is_cpu_fallback:
        active_heavy = systemd.active_heavy_model
        if active_heavy != model_key:
            # ---- Model not running — start it with loading feedback ----------
            label = MODEL_LABELS.get(model_key, model_key)

            # Send loading feedback so the frontend doesn't timeout.
            # Emitted as sentinel-prefixed delta.content (visible inline,
            # stripped from the model-copy by strip_proxy_status).
            loading_msg = (
                f"🔃 [Proxy: Loading {label}, please wait..."
                f"(cold start may take 30-120 seconds)]"
            )
            yield _make_status_chunk(loading_msg, kind="loading")

            try:
                # Before loading a heavy GPU model, stop any lightweight
                # GPU models (chatter) that may occupy VRAM.
                # The systemd.hot_swap() only stops the previous *heavy*
                # model — chatter runs alongside and must be
                # explicitly stopped to free VRAM for the heavy model.
                gpu_lightweights = ["chatter"]
                for lw in gpu_lightweights:
                    if await systemd.is_active(lw):
                        logger.info(
                            "Stopping lightweight GPU model '%s' "
                            "to free VRAM for heavy model '%s'", lw, model_key,
                        )
                        await systemd.stop_service(lw)
                        # Wait for VRAM to actually be released
                        await asyncio.sleep(3)

                # Now hot-swap to the target heavy model with VRAM freed.
                # systemd.hot_swap() calls systemctl stop on the previous
                # heavy model (if any), waits VRAM_RELEASE_DELAY, starts
                # the new model, and waits for port readiness.
                logger.info(
                    "Starting heavy model '%s' before streaming (was: %s)",
                    model_key, active_heavy,
                )
                await systemd.hot_swap(
                    from_domain=active_heavy or "",
                    to_domain=model_key,
                )
                # Port may have changed — update the route
                new_port = await systemd.get_port(model_key)
                route.port = new_port
                logger.info(
                    "Model '%s' ready on port %d — proceeding with stream",
                    model_key, new_port,
                )
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                logger.exception("Failed to start heavy model '%s': %s", model_key, exc)
                # Emit the error and bail — don't try to stream to a dead port
                error_chunk = json.dumps({
                    "error": {
                        "message": (
                            f"Proxy error: Failed to load {label}. "
                            f"Please try again later or use a lighter model."
                        ),
                        "type": "proxy_model_load_error",
                    },
                })
                yield f"data: {error_chunk}\n\n"
                yield "data: [DONE]\n\n"
                # The job was already enqueued — mark it failed so it
                # never lingers active and re-processes on restart
                # (2026-08-11).
                if db is not None:
                    try:
                        await db.fail_job(job_id)
                    except (OSError, ValueError):
                        logger.exception("Failed to mark job %s failed", job_id)
                return

            # ---- Restore project-specific KV cache if available --------------
            # This dramatically speeds up warm starts for project sessions
            # by loading a pre-saved KV cache from NVMe.  Mirrors the
            # manage_slot_cache behaviour from the backup's queue_worker.
            if project_id and project_id != "general":
                from llm import manage_slot_cache
                cache_filename = f"{project_id}_{model_key}.bin"
                try:
                    await manage_slot_cache(route.port, "restore", cache_filename)
                    cache_msg = (
                        f"💾 [Proxy: Restored project cache "
                        f"'{project_id}' for {label}]"
                    )
                    yield _make_status_chunk(cache_msg, kind="cache")
                except httpx.HTTPError:
                    logger.debug(
                        "Cache restore skipped for %s (non-critical)",
                        cache_filename,
                    )

    # ---- Delegate to the core streaming generator ---------------------------
    async for chunk in _event_stream(
        state=state,
        app=app,
        route=route,
        payload=payload,
        fwd_headers=fwd_headers,
        job_id=job_id,
        project_id=project_id,
        processed_messages=processed_messages,
        requested_model=requested_model,
        hardware_path=hardware_path,
        proxy_preamble=proxy_preamble,
        client_named_model=client_named_model,
        session_id=session_id,
        cache_query=cache_query,
        chat_stream=chat_stream,
    ):
        yield chunk

    # ---- Save project-specific KV cache if heavy model ----------------------
    if model_key in _HEAVY_MODEL_KEYS and project_id and project_id != "general":
        from llm import manage_slot_cache
        cache_filename = f"{project_id}_{model_key}.bin"
        try:
            await manage_slot_cache(route.port, "save", cache_filename)
            logger.debug("Saved KV cache for project '%s' model '%s'", project_id, model_key)
        except httpx.HTTPError:
            logger.debug("Cache save failed for %s (non-critical)", cache_filename)


async def _collect_chat_completion(
    stream: AsyncIterator[str],
) -> tuple[dict[str, Any], int]:
    """
    Collect the proxy's SSE event stream into a JSON ChatCompletion.

    The proxy always streams internally (SSE), but a client that
    requested ``stream: false`` expects one JSON body with OpenAI
    non-streaming semantics.  Without this wrapper, the OpenAI SDK
    receives the raw SSE text as a plain string, parses zero
    tool_calls, and the agent loop executes nothing (the nanobot
    dream/heartbeat failure).

    Model content deltas are concatenated into ``message.content``,
    streamed tool_calls are accumulated per index into
    ``message.tool_calls``, and proxy-injected status chunks
    (triage/loading/system) plus ``kinver.proxy.*`` preamble events are
    filtered out — they are streaming UX, not model output.  An error
    chunk in the stream is surfaced as an OpenAI-shaped error body.
    """
    content_parts: list[str] = []
    tool_calls: dict[int, dict[str, Any]] = {}
    finish_reason: Optional[str] = None
    usage: Optional[dict[str, Any]] = None
    model_name = "proxy"
    error: Optional[dict[str, Any]] = None

    async for raw in stream:
        for line in raw.splitlines():
            if not line.startswith("data: "):
                continue
            try:
                obj = json.loads(line[len("data: "):])
            except (ValueError, TypeError):
                continue
            if not isinstance(obj, dict):
                continue
            if "error" in obj:
                error = obj["error"]
                continue
            # Accept any chunk carrying a ``choices`` list.  Native model
            # chunks are relayed verbatim and may omit the ``object``
            # field, so keying on ``object == "chat.completion.chunk"``
            # would silently drop their tool_calls.
            if not isinstance(obj.get("choices"), list):
                continue
            if obj.get("model") == "proxy-system":
                continue
            model_name = obj.get("model", model_name)
            for choice in obj.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content_parts.append(delta["content"])
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = tool_calls.setdefault(idx, {
                        "id": "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    })
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
            if "usage" in obj:
                usage = obj["usage"]

    if error is not None:
        status = 200
        if isinstance(error, dict):
            try:
                candidate = int(error.get("status", 0))
            except (TypeError, ValueError):
                candidate = 0
            if 400 <= candidate <= 599:
                status = candidate
        return {"error": error}, status

    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(content_parts),
    }
    if tool_calls:
        message["tool_calls"] = [
            tool_calls[idx] for idx in sorted(tool_calls)
        ]

    body: dict[str, Any] = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model_name,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason or "stop",
        }],
    }
    if usage is not None:
        body["usage"] = usage
    return body, 200


# ---------------------------------------------------------------------------
# Embedded command handlers
# ---------------------------------------------------------------------------

async def _handle_pause_command(
    duration_mins: int,
    state: "AppState",
) -> StreamingResponse:
    """
    Handle the /pause [minutes] command embedded in a user prompt.

    Pauses the queue for the specified duration.  Returns a streaming
    response with status updates.
    """
    async def _stream() -> AsyncIterator[str]:
        pause_msg = (
            f"_⏸️ [Proxy: Attempting to pause queue for "
            f"{duration_mins} minutes...]_\n\n"
        )
        yield f"data: {json.dumps(_make_system_chunk(pause_msg))}\n\n"

        # Execute the pause logic via the state's transition management
        success, msg = await state.try_pause_queue(duration_mins * 60)
        if not success:
            yield f"data: {json.dumps(_make_system_chunk(f'⚠️ **Failed:** {msg}'))}\n\n"
        else:
            yield f"data: {json.dumps(_make_system_chunk('✅ **Success:** Queue paused.'))}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(_stream(), media_type="text/event-stream")


async def _handle_resume_command(state: "AppState") -> StreamingResponse:
    """
    Handle the /resume command embedded in a user prompt.

    Manually unpauses the queue.
    """
    async def _stream() -> AsyncIterator[str]:
        state.try_resume_queue()
        msg = "_▶️ [Proxy: Queue resumed manually.]_\n\n"
        yield f"data: {json.dumps(_make_system_chunk(msg))}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(_stream(), media_type="text/event-stream")


async def _handle_cloud_command(user_text: str) -> StreamingResponse:
    """
    Handle the /cloud command embedded in a user prompt.

    Routes the request directly to OpenRouter.
    """
    async def _stream() -> AsyncIterator[str]:
        status_msg = "_⏳ [Proxy: Routing concurrently to OpenRouter...]_\n\n"
        yield f"data: {json.dumps(_make_system_chunk(status_msg))}\n\n"

        cloud_resp = await openrouter_cloud_escalation(1, user_text)
        chunk = {
            "id": f"chatcmpl-{int(time.time())}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": "cloud",
            "choices": [{
                "index": 0,
                "delta": {"content": cloud_resp},
                "finish_reason": None,
            }],
        }
        yield f"data: {json.dumps(chunk)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(_stream(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# OpenCode bridge handlers
# ---------------------------------------------------------------------------

async def _opencode_task_response(
    task_text: str,
    client_stream: bool,
    session_map: Optional[dict[str, str]] = None,
    session_key: Optional[str] = None,
    pending_permissions: Optional[dict[str, tuple[str, bool]]] = None,
    system_prompt: str = _BRIDGE_SYSTEM_PROMPT,
    timeout: float = OPENCODE_SERVE_TIMEOUT,
    directory: Optional[str] = None,
) -> Response:
    """Run a task through the opencode bridge and return the response.

    Streams an SSE response (or a JSON ChatCompletion for non-streaming
    clients, mirroring the proxy's stream-omitted default).  Shared by the
    ``model: "opencode"`` route, the ``/opencode`` command, the
    coding-decision gate, and pinned-session continuations.

    When ``session_map``/``session_key`` are given the opencode agent session
    is pinned per conversation so follow-ups resume the same agent (it keeps
    its state and can answer clarifying questions).
    """
    if not task_text:
        return JSONResponse(
            {"error": "opencode model requires a user message"},
            status_code=400,
        )

    async def _stream() -> AsyncIterator[str]:
        # Default the session directory to the bridge workspace when the
        # caller did not provide one.
        stream_directory = directory
        if stream_directory is None:
            stream_directory = OPENCODE_BRIDGE_DIRECTORY
        # The status line carries the TASK's identity so the stream can be
        # discriminated from any other task asked in the meantime: the SDD
        # change name (when the task text declares one) plus the task's
        # first line.
        _task_first = (task_text.strip().splitlines() or [""])[0]
        _task_label = _task_first[:90] if _task_first else ""
        _chg = re.search(r"CHANGE NAME:\s*([^\s]+)", task_text)
        _chg_label = f" for {_chg.group(1)}" if _chg else ""
        status_msg = (
            f"_⏳ [Proxy: Directing to OpenCode ({OPENCODE_AGENT} agent)"
            f"{_chg_label}: {_task_label}]_\n\n"
        )
        yield f"data: {json.dumps(_make_system_chunk(status_msg))}\n\n"
        _resp_text: list[str] = []
        async for kind, text_delta in opencode_chat_stream_resilient(
            task_text,
            session_map=session_map,
            session_key=session_key,
            pending_permissions=pending_permissions,
            system_prompt=system_prompt,
            timeout=timeout,
            directory=stream_directory,
        ):
            if kind == "text" and text_delta:
                _resp_text.append(text_delta)
            stop_after = False
            if not text_delta:
                continue
            if kind == "text":
                delta = {"content": text_delta}
            elif kind == "reasoning":
                # Thinking goes in the dedicated reasoning_content field so
                # frontends distinguish it from the actual answer instead of
                # mixing it into the visible message.
                delta = {"reasoning_content": text_delta}
            elif kind == "question":
                # The agent is asking a clarifying question: emit it as the
                # visible content and END the stream.  The opencode session
                # stays pinned, so the user's next reply resumes the same
                # agent (see the pinned-session continuation routing).
                delta = {"content": text_delta}
                stop_after = True
            else:
                # Status feedback (tool progress, keepalive): sentinel-
                # prefixed content — visible inline, stripped from future
                # model copies.
                delta = {"content": f"{STATUS_SENTINEL}{text_delta}"}
            chunk = {
                "id": f"chatcmpl-{int(time.time())}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": "opencode",
                "choices": [{
                    "index": 0,
                    "delta": delta,
                    "finish_reason": None,
                }],
            }
            yield f"data: {json.dumps(chunk)}\n\n"
            if stop_after:
                break
        yield "data: [DONE]\n\n"
        # Record the completed opencode task for the local model's repo
        # context (2026-08-14): a future professional conversation has no
        # visibility of the agent's work unless it is captured here — the
        # session text is out of reach and the model has no tools.
        # Best-effort: capture failures must never break the stream.
        if _resp_text:
            try:
                await asyncio.to_thread(_capture_opencode_work, _resp_text)
            # AGENTS.md rule 10 permits `except Exception` at this process
            # boundary: the capture runs in a worker thread and is
            # best-effort, so a failure after [DONE] must never propagate
            # into the SSE generator. Narrowing this would let an
            # unexpected capture bug escape into the stream.
            except Exception:
                logger.exception("capturing opencode work failed")

    if client_stream:
        return StreamingResponse(_stream(), media_type="text/event-stream")

    # Non-streaming path MUST reuse the same pinned streaming generator so
    # session continuity, permission relay, and multi-group question
    # handling behave identically (a plain opencode_chat here would create a
    # fresh session and orphan the pin / parked permission).
    resp_parts: list[str] = []
    stream_directory = directory
    if stream_directory is None:
        stream_directory = OPENCODE_BRIDGE_DIRECTORY
    async for kind, text_delta in opencode_chat_stream_resilient(
        task_text,
        session_map=session_map,
        session_key=session_key,
        pending_permissions=pending_permissions,
        system_prompt=system_prompt,
        timeout=timeout,
        directory=stream_directory,
    ):
        if kind == "text" and text_delta:
            resp_parts.append(text_delta)
    resp_text = "".join(resp_parts)
    return JSONResponse({
        "id": f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "opencode",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": resp_text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    })


async def _handle_opencode_request(
    messages: list[dict[str, Any]],
    client_stream: bool,
    session_map: Optional[dict[str, str]] = None,
    session_key: Optional[str] = None,
    pending_permissions: Optional[dict[str, tuple[str, bool]]] = None,
) -> Response:
    """Handle ``model: "opencode"`` — direct the task to the opencode agent.

    Extracts the latest user message as the task text and runs it through
    the headless opencode serve backend (``opencode_bridge.opencode_chat``).
    Returns a streamed SSE response (or a JSON ChatCompletion for
    non-streaming clients, mirroring the proxy's stream-omitted default).
    """
    task_text = _last_user_text(messages)
    logger.info(
        "opencode bridge request: task=%r msgs=%d",
        task_text[:160], len(messages),
    )
    resp = await _opencode_task_response(
        task_text,
        client_stream,
        session_map=session_map,
        session_key=session_key,
        pending_permissions=pending_permissions,
    )
    return resp


# ---------------------------------------------------------------------------
# Coding-task decision gate
# ---------------------------------------------------------------------------

async def _coding_decision_response(question: str, client_stream: bool) -> Response:
    """Return the coding-decision question as a chat completion.

    The question is sentinel-prefixed so it renders inline in the frontend
    AND is stripped from the OUTBOUND model-copy on the next turn.  The
    stream chunk is built as a raw dict (NOT via ``_make_status_chunk``,
    which returns a full SSE line and would double-encode here).
    """
    if client_stream:
        async def _stream() -> AsyncIterator[str]:
            chunk = {
                "id": f"chatcmpl-{int(time.time())}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": "proxy-system",
                "choices": [{
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "content": question,  # already sentinel-prefixed
                    },
                    "finish_reason": None,
                }],
            }
            yield f"data: {json.dumps(chunk)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(_stream(), media_type="text/event-stream")

    return JSONResponse({
        "id": f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "proxy-system",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": question},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    })


async def _apply_coding_decision_gate(
    app: FastAPI,
    messages: list[dict[str, Any]],
    session_id: str,
    client_stream: bool,
    route: RouteDecision,
    has_tool_calls: bool,
) -> Optional[Response]:
    """Prompt the user for the coding route, or apply a cached decision.

    Coding requests from non-opencode clients get a one-turn choice:
    route to OpenCode (the bridge) or the local code pathway (Professional).
    Requests from opencode itself (Lane B / IDE) skip the gate entirely and
    go straight to the local model — the loop-prevention requirement.

    Returns a ``Response`` when the gate must take over (question emission,
    opencode routing, or the professional decision turn), or ``None`` to
    continue the normal flow.
    """
    if route.is_lane_b or route.bypass_frontdesk:
        return None  # opencode caller → direct, never prompt

    decisions = _coding_decision_state(app)

    # ---- Decision turn: the user answered the coding question ----------
    question_idx = _find_coding_question_index(messages)
    if question_idx is not None:
        answer_text = _last_user_text(messages)
        decision = _parse_coding_answer(answer_text)
        if decision == "cancel":
            # The user aborted the coding task without choosing a route.
            # Do NOT cache a decision — the next coding task prompts again.
            logger.info("Coding decision for session %s: cancelled", session_id)
            return await _plain_completion(
                "⚡ Task cancelled.", client_stream,
            )
        decisions[session_id] = decision
        logger.info("Coding decision for session %s: %s", session_id, decision)
        task_messages = messages[:question_idx]  # task = convo up to the question
        if decision == "opencode":
            resp = await _opencode_task_response(
                _last_user_text(task_messages),
                client_stream,
                session_map=await _opencode_session_state(app),
                session_key=session_id,
                pending_permissions=_pending_permissions_state(app),
            )
            await _persist_opencode_sessions(app)
            return resp
        # professional: drop the question + answer; the flow continues to
        # the local code pathway with the original task as the last turn.
        messages[:] = task_messages
        route.intent = "CODE"
        return None

    # ---- Fresh coding request: prompt once, then cache the choice ------
    if route.intent == "CODE" and not has_tool_calls:
        # MICRO-INPUT GUARD (2026-08-12): a single-word ping ("test",
        # "hello") is not a coding task — the frontdesk over-classifies
        # short CODE intents, and the coding machinery (assessment +
        # prompt + recommendation) must not fire for them.  The normal
        # flow answers directly.
        if _looks_like_gibberish(_last_user_text(messages)):
            return None
        decision = decisions.get(session_id)
        if decision == "opencode":
            resp = await _opencode_task_response(
                _last_user_text(messages),
                client_stream,
                session_map=await _opencode_session_state(app),
                session_key=session_id,
                pending_permissions=_pending_permissions_state(app),
            )
            await _persist_opencode_sessions(app)
            return resp
        if decision is None:
            question = (
                f"{_CODING_QUESTION_PREFIX} Coding task detected — route to OpenCode, "
                f"the local code pathway (Professional)? "
                f"Reply `opencode` or `local`."
            )
            # Advisory local-model difficulty assessment shown in the question.
            # Best-effort: any failure here must never block the gate, so the
            # bare question stands as the fallback.
            try:
                systemd = getattr(app.state, "systemd", None)
                assessment_port = 0
                if systemd is not None:
                    # Use the professional model (the capable local code
                    # model) for the difficulty judgment — the 2B frontdesk
                    # under-judges complex multi-file work.
                    assessment_port = await systemd.get_port("professional")
                assessment = await evaluate_coding_task(
                    _last_user_text(messages),
                    model_port=assessment_port,
                )
                difficulty = assessment.get("difficulty", "")
                recommendation = assessment.get("recommendation", "")
                reason = assessment.get("reason", "")
                if difficulty and recommendation:
                    reason_suffix = f" ({reason})" if reason else ""
                    if difficulty == "low" and recommendation == "opencode":
                        # SECURITY GUARD (2026-09-12): a raw-model completion
                        # must never be silently diverted into the agent
                        # bridge.  An agentic route requires the user's
                        # explicit answer — fall through to the question
                        # below instead of auto-launching opencode.
                        logger.info(
                            "Coding decision for session %s: low difficulty "
                            "but agentic recommendation %r — prompting "
                            "instead of auto-routing",
                            session_id, recommendation,
                        )
                    elif difficulty == "low":
                        # Simple coding task — the user asked for no prompt:
                        # apply the recommendation's route immediately and
                        # skip the question (the bare question must never
                        # appear for simple tasks).
                        logger.info(
                            "Coding decision for session %s: low difficulty — "
                            "applying recommendation %r without prompting",
                            session_id, recommendation,
                        )
                        decisions[session_id] = recommendation
                        # "local"/"professional" recommendation: the normal
                        # flow continues to the local code pathway.
                        return None
                    question = (
                        f"{_CODING_QUESTION_PREFIX} Coding task detected — route to OpenCode, "
                        f"the local code pathway (Professional)?\n\n"
                        f"🔍 Local model assessment: {difficulty} difficulty — "
                        f"recommends `{recommendation}`{reason_suffix}\n\n"
                        f"Reply `opencode` or `local`."
                    )
            except (httpx.HTTPError, OSError, AttributeError, ValueError):
                logger.exception(
                    "Coding difficulty assessment failed — falling back to bare question"
                )
            logger.info("Prompting coding decision for session %s", session_id)
            return await _coding_decision_response(question, client_stream)
    return None


async def _handle_opencode_command(user_text: str, app: FastAPI) -> Response:
    """Handle the /opencode command embedded in a user prompt.

    Routes the remaining text through the opencode bridge STREAM path
    (``_opencode_task_response``), giving /opencode the SAME relay/
    auto-allow policy as ``model: "opencode"`` (REQ-3): write/edit
    permission gates surface as questions instead of being silently
    dropped by the old bare ``opencode_chat`` blocking call.  ``app`` is
    required to resolve the pending-permission map on ``app.state`` (Rule
    6 — mirrors ``_apply_coding_decision_gate``); the call site passes
    ``request.app``.
    """
    logger.info(
        "opencode /opencode command: task=%r source_len=%d",
        user_text[:160], len(user_text),
    )
    task_text = _OPENCODE_RE.sub("", user_text, count=1).strip()
    if not task_text:
        task_text = user_text.strip()

    return await _opencode_task_response(
        task_text,
        client_stream=True,
        pending_permissions=_pending_permissions_state(app),
    )


# ---------------------------------------------------------------------------
# Semantic cache response streamer
# ---------------------------------------------------------------------------

async def _stream_cached_response(
    cached_text: str,
    model_name: str,
    client_stream: bool = True,
) -> Response:
    """Serve a cached response for a factual query cache hit.

    Streams the entire cached text as a single content delta followed by
    [DONE] for streaming clients; returns a JSON ChatCompletion for
    non-streaming clients (mirroring the proxy's stream-omitted default).
    """
    async def _stream() -> AsyncIterator[str]:
        chunk = {
            "id": f"chatcmpl-cached-{int(time.time())}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model_name if model_name != "auto" else "cache",
            "choices": [{
                "index": 0,
                "delta": {"content": cached_text},
                "finish_reason": "stop",
            }],
        }
        yield f"data: {json.dumps(chunk)}\n\n"
        yield "data: [DONE]\n\n"

    if client_stream:
        return StreamingResponse(_stream(), media_type="text/event-stream")

    return JSONResponse({
        "id": f"chatcmpl-cached-{int(time.time())}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model_name if model_name != "auto" else "cache",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": cached_text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    })


# ---------------------------------------------------------------------------
# Helper: make a system-styled chunk for proxy messages
# ---------------------------------------------------------------------------

def _make_system_chunk(content: str) -> dict[str, Any]:
    """Create an SSE chunk dict styled as a system message for proxy
    status updates used by the command endpoints (pause, resume,
    cloud status) and the model-directed tool-loop warning.  Streaming
    conversation status (triage, loading, tool status, cache) uses
    _make_status_chunk instead — sentinel-prefixed content that is
    visible inline but stripped from the OUTBOUND model-copy.
    """
    return {
        "id": f"sys-{int(time.time())}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": "proxy-system",
        "choices": [{
            "index": 0,
            "delta": {"content": content},
            "finish_reason": None,
        }],
    }


def _make_proxy_event(event: str, payload: dict[str, Any]) -> str:
    """
    Build a top-level SSE event line for proxy-injected signals.

    Returns the full ``event:`` + ``data:`` frame so consumers can
    distinguish params_replaced/status/tool_stripped events from
    ordinary model chunks.
    """
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


def _make_status_chunk(content: str, kind: str = "status") -> str:
    """Render proxy-injected UX (triage, loading, tool status, cache) as
    visible ``delta.content`` with the ``STATUS_SENTINEL`` prefix.

    Status is emitted as regular content so frontends render it inline
    during loading and tool gaps (the original UX requirement), but it
    carries two markers that keep it out of the model's input:

    - the sentinel prefix lets ``strip_proxy_status`` drop the chunk from
      the OUTBOUND model-copy on the next request, so the model never
      sees its own status echoed back (the triage-echo degeneration that
      produced the "routing loop with no output" symptom);
    - ``model: "proxy-system"`` keeps the stream=false collector from
      gluing status into the JSON ChatCompletion (the dream path).

    Loop warnings are NOT sent through this helper — they are
    model-directed corrective signals and must reach the next turn, so
    they are emitted as plain content via ``_make_system_chunk``.
    """
    return f"data: {json.dumps({
        'id': f'chatcmpl-status-{int(time.time())}',
        'object': 'chat.completion.chunk',
        'created': int(time.time()),
        'model': 'proxy-system',
        'choices': [{
            'index': 0,
            'delta': {
                'role': 'assistant',
                'content': f'{STATUS_SENTINEL}{content}',
            },
            'finish_reason': None,
        }],
    })}\n\n"


# ---------------------------------------------------------------------------
# Triage message builder — transparent first SSE chunk
# ---------------------------------------------------------------------------

def _build_triage_message(
    route: RouteDecision,
    client_named_model: bool = False,
) -> str:
    """
    Build a human-readable triage message that informs the user which
    model was selected and why, without altering the conversation.

    Example output (auto-routed, classifier picked the model):
        🔍 Proxy triage: classified as CODE (priority 1).
        Routing to professional on port 13103.

    Example output (R19 client override — client specified the model):
        🔀 Client specified Professional (35B MoE). Routing on port 13103.
        (frontdesk suggested CHAT, client model wins.)

    Parameters
    ----------
    route : RouteDecision
        The resolved routing decision.
    client_named_model : bool
        True when the R19 client-named-model override actually changed
        the route (classifier and client disagreed).  When True the
        message is rewritten to reflect that the client picked the model
        rather than the classifier, since reporting "classified as CHAT"
        while routing to Professional is actively misleading.

    Returns
    -------
    str
        A single-line informational message, no trailing newline.
    """
    # Determine the human-readable model description
    model_label = MODEL_LABELS.get(
        route.model_key,
        route.model_key.capitalize(),
    )

    # R19 client override path: rewrite the message so the "classified
    # as X" line doesn't lie about the destination.  The classifier's
    # intent is preserved as context (in parens) so the user can see
    # what the frontdesk would have picked.
    if client_named_model:
        parts = [
            f"🔀 Client specified {model_label}.",
            f"Routing on port {route.port}.",
        ]
        if route.intent:
            parts.append(f"(frontdesk suggested {route.intent}, client model wins.)")
        return " ".join(parts)

    # Standard auto-routed path
    parts = [
        f"🔍 Proxy triage: classified as {route.intent}",
        f"(priority {route.priority}).",
        f"Routing to {model_label}",
    ]

    if route.is_cpu_fallback:
        parts.append("(⚠️ CPU fallback — GPU occupied)")

    # Port info for transparency
    parts.append(f"on port {route.port}.")

    return " ".join(parts)
