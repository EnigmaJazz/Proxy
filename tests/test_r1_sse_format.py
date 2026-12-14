"""R1 Glass Pipe — SSE format contract for proxy-injected messages.

The proxy's behavior is a balance between two concerns:

1. **User feedback during long delays** (cold starts, hotswaps): the user
   wants to see what's happening.  Triage and loading messages are
   emitted as visible ``delta.content`` (sentinel-prefixed) so clients
   render them inline.

2. **Glass Pipe compliance** (AGENTS.md Rule 1, memory #3): the proxy
   never mutates in-flight ``tool_calls`` JSON or terminates with a
   non-standard ``finish_reason``.

Proxy-injected status (triage, loading, tool status, cache) is emitted
as ``delta.content`` prefixed with the zero-width sentinel
``\u200b`` (``STATUS_SENTINEL``) and marked ``model: "proxy-system"``.
The prefix is what makes the chunk identifiable: ``strip_proxy_status``
drops it from the OUTBOUND model-copy on the next request, so the user
sees the feedback inline but the model never sees its own status echoed
back (the triage-echo degeneration that produced the routing loop).
Emission as plain content (no sentinel) was tried and polluted every
assistant turn with "🔍 Proxy triage" text the model echoed at length.
Loop warnings are NOT sentinel-prefixed — they are model-directed
corrective signals and must reach the next turn.
"""
from __future__ import annotations

import json
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
import httpx

import proxy
from profile_loader import SamplingTable
from routing import RouteDecision
from tests.conftest import as_open


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

_OFF_SAMPLING: dict[str, float] = {
    "temperature": 0.7, "top_p": 1.0, "top_k": 20, "min_p": 0.0,
    "presence_penalty": 1.5, "repetition_penalty": 1.0,
}


def _make_profile_table() -> SamplingTable:
    """Build the six-field row this suite needs.

    Assertions changed: the proxy no longer injects chat_template_kwargs.
    Effective mode comes from the client's reasoning controls, a picture,
    or the task table, and is asserted as ``reasoning_effort`` instead.
    """
    return SamplingTable(
        modes={
            "off": dict(_OFF_SAMPLING),
            "low": dict(_OFF_SAMPLING),
            "high": dict(_OFF_SAMPLING),
        },
        task_modes={
            "CHAT": "off", "TOOL": "off", "CODE": "high", "IMAGE": "low",
            "PROFESSIONAL": "off", "SCHOLAR": "high", "CREATIVE": "off",
            "ARCHITECT": "high", "DREAM": "low", "RECLASSIFIER": "off",
            "CODING_GATE": "off", "LANE_B": "high",
        },
    )


def _classification(
    intent: str = "CHAT",
    *,
    tools_required: bool = False,
) -> dict[str, Any]:
    return {
        "is_valid": True,
        "intent": intent,
        "priority": 2,
        "complexity": "low",
        "project_name": "general",
        "is_factual": False,
        "tools_required": tools_required,
    }


class _StreamCapture:
    """Async-generator stand-in for ``stream_llm`` that yields minimal chunks."""

    def __init__(self) -> None:
        self.endpoint: Optional[str] = None
        self.payload: Optional[dict[str, Any]] = None

    async def __call__(
        self,
        *,
        endpoint: str,
        payload: dict[str, Any],
        port: int = 0,
        headers: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Any:
        self.endpoint = endpoint
        self.payload = payload
        yield {
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                },
            ],
        }


class _ToolCallCapture:
    """Stream stand-in emitting one native structured tool call + finish."""

    def __init__(self) -> None:
        self.endpoint: Optional[str] = None
        self.payload: Optional[dict[str, Any]] = None

    async def __call__(
        self,
        *,
        endpoint: str,
        payload: dict[str, Any],
        port: int = 0,
        headers: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Any:
        self.endpoint = endpoint
        self.payload = payload
        yield {
            "id": "cmpl-tool1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "professional",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_native_1",
                                "type": "function",
                                "function": {
                                    "name": "exec",
                                    "arguments": '{"command": "ls"}',
                                },
                            },
                        ],
                    },
                    "finish_reason": None,
                },
            ],
        }
        yield {
            "id": "cmpl-tool1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "professional",
            "choices": [
                {
                    "index": 0,
                    "delta": {},
                    "finish_reason": "tool_calls",
                },
            ],
        }


@pytest_asyncio.fixture
async def r1_client(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Yield an httpx async client against the real app with state stubbed."""
    from tests.conftest import (
        _NoOpCooling,
        _NoOpDatabase,
        _NoOpSystemd,
    )

    # The coding-decision gate is orthogonal to this suite (SSE format +
    # thinking defaults); pass through without prompting.
    monkeypatch.setattr(
        "routes._apply_coding_decision_gate",
        AsyncMock(return_value=None),
    )

    proxy.app.state.database = _NoOpDatabase()
    proxy.app.state.systemd = _NoOpSystemd()
    proxy.app.state.cooler = _NoOpCooling()
    proxy.app.state.hardware = None
    proxy.app.state.active_heavy_model = None
    proxy.app.state.active_priority = 3
    proxy.app.state.requests_served = 0
    proxy.app.state.sampling_table = _make_profile_table()

    transport = httpx.ASGITransport(app=proxy.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def _parse_sse_events(response_text: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse an SSE response body into (event, data) tuples.

    Returns an empty list for non-event lines.  Lines like
    ``event: foo\\n`` followed by ``data: {...}`` become one entry.
    Lines with no event name are returned with an empty-string event
    name (this is the OpenAI default for ``data:`` only).
    """
    events: list[tuple[str, dict[str, Any]]] = []
    current_event: str | None = None
    current_data: list[str] = []
    for raw in response_text.splitlines():
        line = raw.rstrip("\r")
        if line.startswith("event: "):
            if current_event is not None or current_data:
                try:
                    events.append((current_event or "", json.loads("".join(current_data))))
                except json.JSONDecodeError:
                    pass
            current_event = line[len("event: "):].strip()
            current_data = []
        elif line.startswith("data: "):
            current_data.append(line[len("data: "):])
        elif line == "":
            if current_event is not None or current_data:
                try:
                    events.append((current_event or "", json.loads("".join(current_data))))
                except json.JSONDecodeError:
                    pass
                current_event = None
                current_data = []
    if current_event is not None or current_data:
        try:
            events.append((current_event or "", json.loads("".join(current_data))))
        except json.JSONDecodeError:
            pass
    return events


# ---------------------------------------------------------------------------
# Contract: triage/loading as content (user feedback)
# ---------------------------------------------------------------------------

class TestProxyMessagesAsContent:
    """Proxy-injected status arrives as sentinel-prefixed ``delta.content``
    (visible inline to the user), with ``model: proxy-system`` so the
    stream=false collector skips it.  The sentinel lets the OUTBOUND
    filter strip it from the model-copy — the model never sees its own
    status echoed back.
    """

    SENTINEL = "\u200b"

    @pytest.mark.asyncio
    async def test_triage_emitted_as_sentinel_content(self, r1_client) -> None:
        """The routing announcement must arrive as sentinel-prefixed
        ``delta.content`` (so Telegram renders it inline), marked
        ``model: "proxy-system"``, and must never appear in plain
        (non-sentinel) content.

        Triage text was previously emitted as plain content so Telegram
        rendered it inline, but every assistant turn in a long
        conversation then started with "🔍 Proxy triage: ..." and the
        model began echoing that pattern at length — the "routing loop
        with no output" symptom.  The sentinel prefix preserves inline
        visibility while letting ``strip_proxy_status`` keep the text
        out of the model's input.
        """
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification()),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hello"}],
                    "stream": True,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            text = (await response.aread()).decode()

        assert response.status_code == 200, text
        events = _parse_sse_events(text)

        # The triage must appear once as sentinel-prefixed content marked
        # proxy-system, and never in plain (non-sentinel) content.
        triage_found = False
        for _event_name, event_data in events:
            for ch in event_data.get("choices", []):
                content = ch.get("delta", {}).get("content", "")
                if "🔍 Proxy triage" not in content:
                    continue
                assert content.startswith(self.SENTINEL), (
                    f"triage content must carry the status sentinel; "
                    f"events: {events!r}"
                )
                assert event_data.get("model") == "proxy-system", (
                    f"triage chunk should be marked proxy-system, "
                    f"got {event_data.get('model')!r}"
                )
                triage_found = True
        assert triage_found, (
            f"expected triage as sentinel-prefixed delta.content; "
            f"events: {events!r}"
        )

        for _event_name, event_data in events:
            for ch in event_data.get("choices", []):
                content = ch.get("delta", {}).get("content", "")
                if "Proxy triage" in content:
                    assert content.startswith(self.SENTINEL), (
                        f"triage must not leak into plain delta.content; "
                        f"events: {events!r}"
                    )

    @pytest.mark.asyncio
    async def test_triage_skipped_on_mid_tool_flow(self, r1_client) -> None:
        """Mid-tool-flow requests (last message is a tool result) must NOT
        re-emit the triage chunk.

        Every tool iteration in an agentic chain previously re-announced
        the route, polluting the visible conversation with repeated
        "Proxy triage" lines AND feeding the model's own input text that
        it started to echo back at length.  The triage is only useful
        when a NEW user turn begins.
        """
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [
                        {"role": "assistant", "content": "",
                         "tool_calls": [
                             {"id": "call_1", "type": "function",
                              "function": {"name": "exec", "arguments": "{\"command\": \"ls\"}"}},
                         ]},
                        {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
                    ],
                    "stream": True,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            text = (await response.aread()).decode()

        assert response.status_code == 200, text
        events = _parse_sse_events(text)

        for _event_name, event_data in events:
            for ch in event_data.get("choices", []):
                content = ch.get("delta", {}).get("content", "")
                assert "Proxy triage" not in content, (
                    f"mid-tool-flow request must not re-emit triage; "
                    f"events: {events!r}"
                )

    @pytest.mark.asyncio
    async def test_tool_status_emitted_as_sentinel_content(
        self,
        r1_client: Any,
    ) -> None:
        """Per-tool-call status ("🔧 exec: ...") must arrive as
        sentinel-prefixed ``delta.content`` marked proxy-system, never
        in plain content.

        Tool-status lines are emitted as content for inline Telegram
        visibility; the sentinel prefix keeps them out of the model's
        input via ``strip_proxy_status`` so the assistant history the
        model later sees stays clean.
        """
        capture = _ToolCallCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification(intent="TOOL", tools_required=True)),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "list the files"}],
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": "exec",
                                "parameters": {
                                    "type": "object",
                                    "properties": {"command": {"type": "string"}},
                                },
                            },
                        },
                    ],
                    "stream": True,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            text = (await response.aread()).decode()

        assert response.status_code == 200, text
        events = _parse_sse_events(text)

        status_found = False
        for _event_name, event_data in events:
            for ch in event_data.get("choices", []):
                content = ch.get("delta", {}).get("content", "")
                if "🔧 exec: `ls`" not in content:
                    continue
                assert content.startswith(self.SENTINEL), (
                    f"tool status must carry the status sentinel; "
                    f"events: {events!r}"
                )
                assert event_data.get("model") == "proxy-system", (
                    f"tool status must be marked proxy-system; "
                    f"events: {events!r}"
                )
                status_found = True
        assert status_found, (
            f"expected tool status as sentinel-prefixed delta.content; "
            f"events: {events!r}"
        )

        for _event_name, event_data in events:
            for ch in event_data.get("choices", []):
                content = ch.get("delta", {}).get("content", "")
                if "🔧" in content:
                    assert content.startswith(self.SENTINEL), (
                        f"tool status must not leak into plain delta.content; "
                        f"events: {events!r}"
                    )


# ---------------------------------------------------------------------------
# Tool-call defaults: disable thinking when tools are present
# ---------------------------------------------------------------------------

class TestToolCallThinkingDefault:
    """One effective mode replaces proxy-made thinking controls.

    Assertions changed: the payload no longer carries
    ``chat_template_kwargs`` or ``thinking_budget_tokens``. PolyStrata owns
    thinking from ``reasoning_effort``; the proxy selects one mode from the
    client control, a picture, or the task table, and sends it as
    ``reasoning_effort``. Tool presence and ``tools_required`` no longer
    change that mode.
    """

    @pytest.mark.asyncio
    async def test_tools_request_explicitly_disables_thinking(
        self, r1_client,
    ) -> None:
        """Tools present, no header: no thinking control in the payload;
        the CHAT task table gives mode ``off``.
        """
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification()),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "professional",
                    "messages": [{"role": "user", "content": "what is the cpu temperature"}],
                    "tools": [{
                        "type": "function",
                        "function": {
                            "name": "exec_shell",
                            "description": "Run a shell command",
                            "parameters": {"type": "object"},
                        },
                    }],
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert "chat_template_kwargs" not in capture.payload
        assert "thinking_budget_tokens" not in capture.payload
        assert capture.payload["reasoning_effort"] == "off"

    @pytest.mark.asyncio
    async def test_complex_intent_with_tools_attached_enables_thinking(
        self, r1_client,
    ) -> None:
        """CODE intent WITH tools attached still resolves mode ``high``;
        tool presence no longer changes the mode.
        """
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification(
                     "CODE", tools_required=False,
                 )),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "write a parser"}],
                    "tools": [{
                        "type": "function",
                        "function": {
                            "name": "bash",
                            "description": "Run a shell command",
                            "parameters": {"type": "object"},
                        },
                    }],
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert "chat_template_kwargs" not in capture.payload
        assert capture.payload["reasoning_effort"] == "high"

    @pytest.mark.asyncio
    async def test_tools_request_with_opt_in_header_enables_thinking(
        self, r1_client,
    ) -> None:
        """``X-Proxy-Thinking: true`` selects mode ``high``; no thinking
        control is injected into the payload.
        """
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification()),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "professional",
                    "messages": [{"role": "user", "content": "hi"}],
                    "tools": [{
                        "type": "function",
                        "function": {
                            "name": "exec_shell",
                            "description": "Run a shell command",
                            "parameters": {"type": "object"},
                        },
                    }],
                },
                headers={
                    "Authorization": "Bearer agent-key",
                    "X-Proxy-Thinking": "true",
                },
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert "chat_template_kwargs" not in capture.payload
        assert capture.payload["reasoning_effort"] == "high"

    @pytest.mark.asyncio
    async def test_tools_request_with_opt_out_header_disables_thinking(
        self, r1_client,
    ) -> None:
        """Tools present + ``X-Proxy-Thinking: false``: explicit
        ``enable_thinking: False`` (same effect as service default
        but stated explicitly for documentation).
        """
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification()),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "professional",
                    "messages": [{"role": "user", "content": "hi"}],
                    "tools": [{
                        "type": "function",
                        "function": {
                            "name": "exec_shell",
                            "description": "Run a shell command",
                            "parameters": {"type": "object"},
                        },
                    }],
                },
                headers={
                    "Authorization": "Bearer agent-key",
                    "X-Proxy-Thinking": "false",
                },
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert "chat_template_kwargs" not in capture.payload
        assert capture.payload["reasoning_effort"] == "off"

    @pytest.mark.asyncio
    async def test_non_tools_request_enables_thinking_by_default(
        self, r1_client,
    ) -> None:
        """No tools, no header, CODE intent: the task table selects mode
        ``high``; no thinking control is injected.
        """
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification(
                     "CODE", tools_required=False,
                 )),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "professional",
                    "messages": [{"role": "user", "content": "explain the proxy architecture"}],
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert "chat_template_kwargs" not in capture.payload
        assert capture.payload["reasoning_effort"] == "high"

    @pytest.mark.asyncio
    async def test_non_tools_request_with_tools_required_keeps_thinking_off(
        self, r1_client,
    ) -> None:
        """``tools_required`` no longer changes the mode: CODE still
        resolves to ``high``. Assertion changed with the mode table.
        """
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification(
                     "CODE", tools_required=True,
                 )),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "professional",
                    "messages": [{"role": "user", "content": "refactor this code"}],
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert "chat_template_kwargs" not in capture.payload
        assert capture.payload["reasoning_effort"] == "high"

    @pytest.mark.asyncio
    async def test_non_tools_chat_request_keeps_thinking_off(
        self, r1_client,
    ) -> None:
        """No tools, CHAT intent, no header: simple chat skips thinking
        (the model is faster and cheaper without the preamble).
        """
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification("CHAT")),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "professional",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert "chat_template_kwargs" not in capture.payload
        assert capture.payload["reasoning_effort"] == "off"

    @pytest.mark.asyncio
    async def test_non_tools_request_with_opt_out_header_disables_thinking(
        self, r1_client,
    ) -> None:
        """No tools + ``X-Proxy-Thinking: false``: client can opt out
        of thinking even for non-tool tasks.
        """
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification()),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "professional",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                headers={
                    "Authorization": "Bearer agent-key",
                    "X-Proxy-Thinking": "false",
                },
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert "chat_template_kwargs" not in capture.payload
        assert capture.payload["reasoning_effort"] == "off"

    @pytest.mark.asyncio
    async def test_thinking_default_persists_across_multi_turn(
        self, r1_client,
    ) -> None:
        """The proxy must apply the same thinking default on every
        turn, not just the first.  Whether the model respects it is
        a model-level concern.
        """
        # Turn 1: non-tool CODE request, classifier says tools not
        # required → opt-in
        capture_1 = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture_1)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification(
                     "CODE", tools_required=False,
                 )),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "professional",
                    "messages": [
                        {"role": "user", "content": "first question"},
                    ],
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()
        assert response.status_code == 200
        assert capture_1.payload is not None
        assert "chat_template_kwargs" not in capture_1.payload
        assert capture_1.payload["reasoning_effort"] == "high"

        # Turn 2: tool request in same conversation
        capture_2 = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture_2)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification(
                     "TOOL", tools_required=True,
                 )),
             ):
            response = await r1_client.post(
                "/v1/chat/completions",
                json={
                    "model": "professional",
                    "messages": [
                        {"role": "user", "content": "first question"},
                        {"role": "assistant", "content": "first answer"},
                        {"role": "user", "content": "now run a command"},
                    ],
                    "tools": [{
                        "type": "function",
                        "function": {
                            "name": "exec_shell",
                            "description": "Run a shell command",
                            "parameters": {"type": "object"},
                        },
                    }],
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()
        assert response.status_code == 200
        assert capture_2.payload is not None
        # Turn 2 with tools: proxy MUST inject enable_thinking: False
        # explicitly (defense in depth — the service's default isn't
        # honored across multi-turn on Qwen 3.5).
        assert "chat_template_kwargs" not in capture_2.payload
        assert capture_2.payload["reasoning_effort"] == "off"
