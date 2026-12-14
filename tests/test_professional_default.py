"""Professional-as-default routing, profiles, and queue lifecycle tests.

Covers REQ-1 through REQ-8 from the Professional Default Routing spec.
"""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio

import proxy
import routes
from profile_loader import SamplingTable
from routing import RouteDecision, resolve_route_for_lane_a
from tests.conftest import as_open


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------
class _FakeSystemd:
    """Configurable fake systemd for routing tests."""

    def __init__(
        self,
        *,
        occupied: bool = False,
        active: str | None = None,
        port: int = 13001,
    ) -> None:
        self._occupied = occupied
        self.active_heavy_model = active
        self._port = port
        self.ports_requested: list[str] = []
        self.unloads: int = 0
        self.hotswaps: list[tuple[str, str]] = []

    async def get_port(self, domain: str) -> int:
        self.ports_requested.append(domain)
        return self._port

    async def is_active(self, domain: str) -> bool:
        return self.active_heavy_model == domain

    async def unload_all_heavy(self) -> None:
        self.unloads += 1
        self.active_heavy_model = None

    async def hot_swap(self, from_domain: str, to_domain: str) -> int:
        self.hotswaps.append((from_domain, to_domain))
        self.active_heavy_model = to_domain
        return self._port

    def is_gpu_occupied(self) -> bool:
        return self._occupied


def _classification(
    intent: str = "CHAT",
    *,
    complexity: str = "low",
    tools_required: bool = False,
) -> dict[str, Any]:
    return {
        "is_valid": True,
        "intent": intent,
        "priority": 2,
        "complexity": complexity,
        "project_name": "general",
        "is_factual": False,
        "tools_required": tools_required,
    }


_OFF_SAMPLING: dict[str, float] = {
    "temperature": 0.7, "top_p": 1.0, "top_k": 20, "min_p": 0.0,
    "presence_penalty": 1.5, "repetition_penalty": 1.0,
}
_THINKING_SAMPLING: dict[str, float] = {
    "temperature": 0.2, "top_p": 0.95, "top_k": 20, "min_p": 0.0,
    "presence_penalty": 0.0, "repetition_penalty": 1.0,
}


def _make_profile_table() -> SamplingTable:
    """Build the six-field rows these tests need.

    Assertions changed: the old (intent, model) profile lookup is gone. One
    hand-edited table maps a task to a mode, and the mode owns the six
    sampling fields; max_tokens now comes from the client and
    the proxy never adds thinking_budget_tokens.
    """
    return SamplingTable(
        modes={
            "off": dict(_OFF_SAMPLING),
            "low": dict(_THINKING_SAMPLING),
            "high": dict(_THINKING_SAMPLING),
        },
        task_modes={
            "CHAT": "off", "TOOL": "low", "CODE": "high", "IMAGE": "low",
            "PROFESSIONAL": "low", "SCHOLAR": "high", "CREATIVE": "off",
            "ARCHITECT": "high", "DREAM": "low", "RECLASSIFIER": "off",
            "CODING_GATE": "off", "LANE_B": "high",
        },
    )


# ---------------------------------------------------------------------------
# Phase 1: Routing
# ---------------------------------------------------------------------------
class TestRouting:
    """REQ-1/2/3: auto CHAT/TOOL/CODE route to Professional."""

    @pytest.mark.asyncio
    async def test_auto_chat_free_gpu_routes_to_professional(self) -> None:
        """Scenario-1: CHAT + free GPU → Professional."""
        systemd = _FakeSystemd(occupied=False)
        decision = await resolve_route_for_lane_a(
            _classification("CHAT"), systemd, has_tool_history=False,
        )
        assert decision.model_key == "professional"
        assert decision.is_cpu_fallback is False
        assert decision.hardware_path == "gpu"
        assert "professional" in decision.model_key

    @pytest.mark.asyncio
    async def test_auto_chat_occupied_gpu_routes_to_professional(self) -> None:
        """CHAT + GPU occupied by specialist → Professional (no CPU fallback)."""
        systemd = _FakeSystemd(occupied=True, active="coder")
        decision = await resolve_route_for_lane_a(
            _classification("CHAT"), systemd, has_tool_history=False,
        )
        assert decision.model_key == "professional"
        assert decision.is_cpu_fallback is False
        assert decision.hardware_path == "gpu"

    @pytest.mark.asyncio
    async def test_auto_chat_resident_professional_stays(self) -> None:
        """CHAT + GPU occupied by resident Professional → Professional."""
        systemd = _FakeSystemd(occupied=True, active="professional")
        decision = await resolve_route_for_lane_a(
            _classification("CHAT"), systemd, has_tool_history=False,
        )
        assert decision.model_key == "professional"
        assert decision.is_cpu_fallback is False

    @pytest.mark.asyncio
    async def test_auto_tool_free_gpu_routes_to_professional(self) -> None:
        """Scenario-2: TOOL + free GPU → Professional."""
        systemd = _FakeSystemd(occupied=False)
        decision = await resolve_route_for_lane_a(
            _classification("TOOL", tools_required=True), systemd, has_tool_history=False,
        )
        assert decision.model_key == "professional"
        assert decision.is_cpu_fallback is False

    @pytest.mark.asyncio
    async def test_auto_tool_mid_flow_forces_professional(self) -> None:
        """Mid-tool-flow TOOL with specialist active → Professional."""
        systemd = _FakeSystemd(occupied=True, active="coder")
        decision = await resolve_route_for_lane_a(
            _classification("TOOL", tools_required=True), systemd, has_tool_history=True,
        )
        assert decision.model_key == "professional"
        assert decision.tools_required is True

    @pytest.mark.asyncio
    async def test_auto_tool_occupied_no_history_routes_to_professional(self) -> None:
        """TOOL + GPU occupied by specialist, no history → Professional."""
        systemd = _FakeSystemd(occupied=True, active="coder")
        decision = await resolve_route_for_lane_a(
            _classification("TOOL", tools_required=True), systemd, has_tool_history=False,
        )
        assert decision.model_key == "professional"
        assert decision.is_cpu_fallback is False
        assert decision.hardware_path == "gpu"

    @pytest.mark.asyncio
    async def test_auto_code_routes_to_professional(self) -> None:
        """Scenario-3: CODE → Professional."""
        systemd = _FakeSystemd(occupied=False)
        decision = await resolve_route_for_lane_a(
            _classification("CODE"), systemd, has_tool_history=False,
        )
        assert decision.model_key == "professional"
        assert decision.is_cpu_fallback is False

    @pytest.mark.asyncio
    async def test_specialist_intents_unchanged(self) -> None:
        """SCHOLAR/CREATIVE/ARCHITECT keep their specialist destinations."""
        for intent, expected in (
            ("SCHOLAR", "scholar"),
            ("CREATIVE", "creative"),
            ("ARCHITECT", "architect"),
        ):
            systemd = _FakeSystemd(occupied=False)
            decision = await resolve_route_for_lane_a(
                _classification(intent), systemd, has_tool_history=False,
            )
            assert decision.model_key == expected, f"{intent} should route to {expected}"


# ---------------------------------------------------------------------------
# Phase 2: Profiles
# ---------------------------------------------------------------------------
class TestProfiles:
    """REQ-4: the off row and the thinking row.

    The assertions changed from profile-row resolution to mode lookup: one
    hand-edited table owns all six sampling fields, with no model key in the
    sampling decision. The 0.7/1.0 and 0.2/0.95 values are kept so the
    payload behaviour stays pinned.
    """

    def test_professional_chat_values(self) -> None:
        values = _make_profile_table().sampling_for_mode("off")
        assert values["temperature"] == 0.7
        assert values["top_p"] == 1.0

    def test_professional_code_values(self) -> None:
        table = _make_profile_table()
        for mode in ("low", "high"):
            values = table.sampling_for_mode(mode)
            assert values["temperature"] == 0.2
            assert values["top_p"] == 0.95


# ---------------------------------------------------------------------------
# Phase 4: Integration / payload tests
# ---------------------------------------------------------------------------
class _StreamCapture:
    """Async-generator stand-in for ``stream_llm`` that records its arguments."""

    def __init__(self) -> None:
        self.endpoint: str | None = None
        self.payload: dict[str, Any] | None = None
        self.port: int | None = None
        self.headers: dict[str, str] | None = None

    async def __call__(
        self,
        *,
        endpoint: str,
        payload: dict[str, Any] | None,
        port: int = 0,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        self.endpoint = endpoint
        self.payload = payload
        self.port = port
        self.headers = headers
        yield {
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": "ok"},
                    "finish_reason": "stop",
                },
            ],
        }


@pytest_asyncio.fixture
async def pd_client(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Yield an httpx async client against the real app with state stubbed."""
    from tests.conftest import (
        _NoOpCooling,
        _NoOpDatabase,
        _NoOpSystemd,
    )

    # The coding-decision gate is orthogonal to this suite (payload + route
    # pinning); pass through without prompting.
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


class TestIntegration:
    """End-to-end payload and regression tests for Scenarios 1-6."""

    @pytest.mark.asyncio
    async def test_auto_chat_applies_professional_chat_profile(self, pd_client) -> None:
        """Scenario-1: auto CHAT → Professional with chat profile values."""
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification("CHAT")),
             ):
            response = await pd_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hello"}],
                    "temperature": 0.5,
                    "top_p": 0.7,
                    "max_tokens": 1234,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.endpoint == "professional"
        assert capture.payload["temperature"] == 0.7
        assert capture.payload["top_p"] == 1.0
        assert capture.payload["max_tokens"] == 1234
        assert "thinking_budget_tokens" not in capture.payload

    @pytest.mark.asyncio
    async def test_auto_tool_applies_professional_code_profile(self, pd_client) -> None:
        """Scenario-2: auto TOOL → Professional with code profile values."""
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification("TOOL", tools_required=True)),
             ):
            response = await pd_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "search the web"}],
                    "tools": [{"type": "function", "function": {"name": "web_search"}}],
                    "temperature": 0.5,
                    "top_p": 0.7,
                    "max_tokens": 1234,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.endpoint == "professional"
        assert capture.payload["temperature"] == 0.2
        assert capture.payload["top_p"] == 0.95
        assert capture.payload["max_tokens"] == 1234
        assert "thinking_budget_tokens" not in capture.payload

    @pytest.mark.asyncio
    async def test_auto_code_applies_professional_code_profile(self, pd_client) -> None:
        """Scenario-3: auto CODE → Professional with code profile values."""
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification("CODE")),
             ):
            response = await pd_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "write a python function"}],
                    "temperature": 0.5,
                    "top_p": 0.7,
                    "max_tokens": 1234,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.endpoint == "professional"
        assert capture.payload["temperature"] == 0.2
        assert capture.payload["top_p"] == 0.95
        assert capture.payload["max_tokens"] == 1234
        assert "thinking_budget_tokens" not in capture.payload

    @pytest.mark.asyncio
    async def test_explicit_professional_client_wins(self, pd_client) -> None:
        """Scenario-4: client names Professional and supplies sampling values."""
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification("CHAT")),
             ):
            response = await pd_client.post(
                "/v1/chat/completions",
                json={
                    "model": "professional",
                    "messages": [{"role": "user", "content": "hello"}],
                    "temperature": 0.11,
                    "top_p": 0.22,
                    "max_tokens": 3333,
                    "thinking_budget_tokens": 4444,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.endpoint == "professional"
        assert capture.payload["temperature"] == 0.11
        assert capture.payload["top_p"] == 0.22
        assert capture.payload["max_tokens"] == 3333
        assert capture.payload["thinking_budget_tokens"] == 4444

    @pytest.mark.asyncio
    async def test_explicit_chatter_opt_in(self, pd_client) -> None:
        """Scenario-5: client names chatter → chatter is used."""
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification("CHAT")),
             ):
            response = await pd_client.post(
                "/v1/chat/completions",
                json={
                    "model": "chatter",
                    "messages": [{"role": "user", "content": "hello"}],
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.endpoint == "chatter"

    @pytest.mark.asyncio
    async def test_explicit_coder_opt_in(self, pd_client) -> None:
        """Scenario-5: client names coder → coder is used."""
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification("TOOL", tools_required=True)),
             ):
            response = await pd_client.post(
                "/v1/chat/completions",
                json={
                    "model": "coder",
                    "messages": [{"role": "user", "content": "run a tool"}],
                    "tools": [{"type": "function", "function": {"name": "web_search"}}],
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.endpoint == "coder"

    @pytest.mark.asyncio
    async def test_explicit_specialist_opt_in(self, pd_client) -> None:
        """Scenario-6: client names coder with sampling values."""
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification("CODE")),
             ):
            response = await pd_client.post(
                "/v1/chat/completions",
                json={
                    "model": "coder",
                    "messages": [{"role": "user", "content": "refactor"}],
                    "temperature": 0.33,
                    "top_p": 0.66,
                    "max_tokens": 5555,
                    "thinking_budget_tokens": 6666,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.endpoint == "coder"
        assert capture.payload["temperature"] == 0.33
        assert capture.payload["top_p"] == 0.66
        assert capture.payload["max_tokens"] == 5555
        assert capture.payload["thinking_budget_tokens"] == 6666


# ---------------------------------------------------------------------------
# Phase 3: Queue lifecycle
# ---------------------------------------------------------------------------
class TestQueueLifecycle:
    """REQ-7/8: Professional resident preservation and specialist cleanup."""

    @pytest.mark.asyncio
    async def test_cleanup_preserves_professional(self) -> None:
        """Scenario-7: empty queue with Professional active skips unload."""
        from proxy import _cleanup_idle_heavy

        systemd = _FakeSystemd(active="professional")
        state = proxy.AppState()
        state.active_heavy_model = None
        await _cleanup_idle_heavy(systemd, state)
        assert systemd.unloads == 0
        assert state.active_heavy_model == "professional"

    @pytest.mark.asyncio
    async def test_cleanup_unloads_specialist(self) -> None:
        """Specialist active when queue empties → unload and clear state."""
        from proxy import _cleanup_idle_heavy

        systemd = _FakeSystemd(active="coder")
        state = proxy.AppState()
        state.active_heavy_model = "coder"
        await _cleanup_idle_heavy(systemd, state)
        assert systemd.unloads == 1
        assert state.active_heavy_model is None

    @pytest.mark.asyncio
    async def test_cleanup_reconciles_externally_active_professional(self) -> None:
        """Controller state stale; probe finds Professional active."""
        from proxy import _cleanup_idle_heavy

        systemd = _FakeSystemd(active=None)
        systemd.is_active = AsyncMock(return_value=True)
        state = proxy.AppState()
        state.active_heavy_model = None
        await _cleanup_idle_heavy(systemd, state)
        assert state.active_heavy_model == "professional"
        assert systemd.unloads == 0

    @pytest.mark.asyncio
    async def test_cleanup_failsafe_on_probe_error(self) -> None:
        """OSError probing Professional is logged; destructive cleanup skipped."""
        from proxy import _cleanup_idle_heavy

        systemd = _FakeSystemd(active=None)
        systemd.is_active = AsyncMock(side_effect=OSError("probe failed"))
        state = proxy.AppState()
        state.active_heavy_model = None
        await _cleanup_idle_heavy(systemd, state)
        assert state.active_heavy_model is None
        assert systemd.unloads == 0

    @pytest.mark.asyncio
    async def test_specialist_hotswap_not_blocked(self) -> None:
        """Scenario-8 (unit): hotswap from Professional to coder via the fake.

        This unit test only exercises the fake's own method.  The real
        production-path regression test is below (test_specialist_override_clears_cpu_fallback).
        """
        systemd = _FakeSystemd(active="professional")
        await systemd.hot_swap("professional", "coder")
        assert systemd.hotswaps == [("professional", "coder")]
        assert systemd.active_heavy_model == "coder"

    @pytest.mark.asyncio
    async def test_specialist_override_clears_cpu_fallback(self, pd_client) -> None:
        """Scenario-8 (production path): the R19 client override must clear
        ``is_cpu_fallback`` so the hotswap wrapper at routes.py:871 fires.

        The GPU-occupied fallback no longer sets ``is_cpu_fallback`` (CPU
        Lifeboat was removed), but the override path keeps the defensive
        clear: if a route ever arrives carrying the flag, the client-named
        specialist (e.g. Scholar) must not inherit it, or the hotswap
        wrapper would suppress the cold-start and the stream would end in
        'All connection attempts failed'.  This is the live bug the verify
        report caught (2026-07-19, REQ-8).
        """
        # Manual fixture simulating a base route that carries a stale CPU
        # flag.  The production fallback path never produces this anymore,
        # but the override must still defensively clear it.
        initial_route = RouteDecision(
            model_key="professional",
            port=13001,
            is_cpu_fallback=True,
            hardware_path="gpu",
            priority=2,
            intent="CHAT",
            project_id="general",
            is_factual=False,
            is_lane_b=False,
        )
        captured: dict[str, Any] = {}

        async def _capture_hotswap_entry(*args: Any, **kwargs: Any) -> Any:
            """Stand-in for ``_event_stream_with_model_startup`` that
            records the route state and yields minimal SSE chunks.

            Yields properly-formatted SSE strings so StreamingResponse
            can encode them; the test only inspects the captured route
            state, not the streamed body.
            """
            route: RouteDecision = kwargs["route"]
            captured["model_key"] = route.model_key
            captured["is_cpu_fallback"] = route.is_cpu_fallback
            captured["is_lane_b"] = route.is_lane_b
            yield "data: {\"choices\":[{\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\n"
            yield "data: [DONE]\n\n"

        with patch(
            "routes.open_chat_stream", new=as_open(_StreamCapture()),
        ), patch(
            "routes.classify_with_frontdesk",
            new=AsyncMock(return_value=_classification("CHAT")),
        ), patch(
            "routes.resolve_route_for_lane_a",
            new=AsyncMock(return_value=initial_route),
        ), patch(
            "routes._event_stream_with_model_startup",
            side_effect=_capture_hotswap_entry,
        ):
            response = await pd_client.post(
                "/v1/chat/completions",
                json={
                    "model": "scholar",
                    "messages": [{"role": "user", "content": "research this"}],
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        # The override should have redirected to scholar (client's choice).
        assert captured["model_key"] == "scholar"
        # CRITICAL: the override must have cleared the inherited
        # is_cpu_fallback so the hotswap wrapper actually fires.
        assert captured["is_cpu_fallback"] is False, (
            "R19 override must clear is_cpu_fallback; otherwise the "
            "hotswap wrapper at routes.py:871 skips the cold-start "
            "and the stream ends in 'All connection attempts failed'."
        )
        assert captured["is_lane_b"] is False


class TestReclassificationGate:
    """The professional reclassification runs only when the frontdesk
    flags medium/high complexity — the simple-request fast path must not
    pay the ~12s professional generation (whose KV-cache the answering
    pass cannot reuse: the system prompts diverge at the first token)."""

    @pytest.mark.asyncio
    async def test_low_complexity_skips_reclass(self) -> None:
        from unittest.mock import AsyncMock

        called = AsyncMock(return_value={"intent": "CODE"})
        classification = {
            "intent": "CHAT", "priority": 3, "complexity": "low",
            "project_name": "general", "is_factual": False,
        }
        with patch("routes.reclassify_with_professional", called):
            await routes._reclassify_gated(classification, "hi")
        called.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_medium_complexity_runs_reclass(self) -> None:
        from unittest.mock import AsyncMock

        called = AsyncMock(return_value={"intent": "CODE"})
        classification = {
            "intent": "CHAT", "priority": 2, "complexity": "medium",
            "project_name": "general", "is_factual": False,
        }
        with patch("routes.reclassify_with_professional", called):
            await routes._reclassify_gated(classification, "refactor the routing")
        called.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_high_complexity_runs_reclass(self) -> None:
        from unittest.mock import AsyncMock

        called = AsyncMock(return_value={"intent": "CODE", "priority": 1})
        classification = {
            "intent": "CHAT", "priority": 3, "complexity": "high",
            "project_name": "general", "is_factual": False,
        }
        with patch("routes.reclassify_with_professional", called):
            await routes._reclassify_gated(classification, "rearchitect the router")
        called.assert_awaited_once()
        assert classification["intent"] == "CODE"
        assert classification["priority"] == 1

    @pytest.mark.asyncio
    async def test_gated_failure_preserves_frontdesk(self) -> None:
        from unittest.mock import AsyncMock

        called = AsyncMock(side_effect=httpx.ConnectError("boom"))
        classification = {
            "intent": "CHAT", "priority": 2, "complexity": "high",
            "project_name": "general", "is_factual": False,
        }
        with patch("routes.reclassify_with_professional", called):
            await routes._reclassify_gated(classification, "complex request")
        called.assert_awaited_once()
        assert classification["intent"] == "CHAT"  # frontdesk kept


class TestReclassificationGateCodeTasks:
    """Coding tasks always get the professional reclassification — the
    frontdesk's complexity rating under-judges them (2026-08-11: a
    medium-complexity coding task rated low skipped the reclass)."""

    @pytest.mark.asyncio
    async def test_code_intent_reclassifies_even_when_frontdesk_says_low(
        self,
    ) -> None:
        from unittest.mock import AsyncMock

        called = AsyncMock(return_value={"intent": "CODE"})
        classification = {
            "intent": "CODE", "priority": 2, "complexity": "low",
            "project_name": "general", "is_factual": False,
        }
        with patch("routes.reclassify_with_professional", called):
            await routes._reclassify_gated(classification, "refactor the router")
        called.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_low_chat_still_skips(self) -> None:
        from unittest.mock import AsyncMock

        called = AsyncMock(return_value={"intent": "CHAT"})
        classification = {
            "intent": "CHAT", "priority": 2, "complexity": "low",
            "project_name": "general", "is_factual": False,
        }
        with patch("routes.reclassify_with_professional", called):
            await routes._reclassify_gated(classification, "hi there")
        called.assert_not_awaited()


class _ProbeFakeSystemd:
    """Configurable systemd fake with liveness probing (queue worker tests)."""

    def __init__(self, *, active: str | None = None, port_alive: bool = True) -> None:
        self.active_heavy_model = active
        self.port_alive = port_alive
        self._port_cache: dict[str, int] = {"professional": 13109}
        self.hotswaps: list[tuple[str, str]] = []

    async def get_port(self, domain: str) -> int:
        return self._port_cache.get(domain, 13109)

    async def probe_model_port(self, port: int) -> bool:
        return self.port_alive

    async def hot_swap(self, from_domain: str, to_domain: str) -> int:
        self.hotswaps.append((from_domain, to_domain))
        self.active_heavy_model = to_domain
        return self._port_cache.get(to_domain, 13109)

    async def get_pending_jobs(self) -> list[dict[str, Any]]:
        return []

    async def is_active(self, domain: str) -> bool:
        return self.active_heavy_model == domain


class TestQueueHotSwapLiveness:
    """The queue worker probes recorded state before skipping the hot-swap.

    2026-08-12 incident: an external stop (``systemctl isolate`` from
    unlock.sh) killed llama-professional while ``active_heavy_model`` still
    said "professional" — the queue worker skipped the hot-swap because
    ``current_heavy == target_model``, and the service stayed dead 1.5h.
    """

    @pytest.mark.asyncio
    async def test_stale_recorded_model_dead_port_triggers_start(self) -> None:
        """Recorded professional is dead (external stop) → start path runs."""
        from proxy import _ensure_heavy_model_serving, AppState

        systemd = _ProbeFakeSystemd(active="professional", port_alive=False)
        state = AppState()
        await _ensure_heavy_model_serving(systemd, "professional", state)
        # from_domain "" → hot_swap runs the pure start path (no stop)
        assert systemd.hotswaps == [("", "professional")]
        assert state.active_heavy_model == "professional"

    @pytest.mark.asyncio
    async def test_stale_recorded_model_live_port_idempotent(self) -> None:
        """Recorded professional is genuinely serving → no restart."""
        from proxy import _ensure_heavy_model_serving, AppState

        systemd = _ProbeFakeSystemd(active="professional", port_alive=True)
        state = AppState()
        await _ensure_heavy_model_serving(systemd, "professional", state)
        assert systemd.hotswaps == []

    @pytest.mark.asyncio
    async def test_different_target_swaps_without_probe(self) -> None:
        """Unchanged behavior: a different target still hot-swaps directly."""
        from proxy import _ensure_heavy_model_serving, AppState

        systemd = _ProbeFakeSystemd(active="professional", port_alive=False)
        state = AppState()
        await _ensure_heavy_model_serving(systemd, "coder", state)
        assert systemd.hotswaps == [("professional", "coder")]
        assert state.active_heavy_model == "coder"

    @pytest.mark.asyncio
    async def test_lightweight_target_untouched(self) -> None:
        """Lightweight models (chatter) are never probed or swapped."""
        from proxy import _ensure_heavy_model_serving, AppState

        systemd = _ProbeFakeSystemd(active=None, port_alive=False)
        state = AppState()
        await _ensure_heavy_model_serving(systemd, "chatter", state)
        assert systemd.hotswaps == []
        assert state.active_heavy_model is None

    @pytest.mark.asyncio
    async def test_queue_worker_runs_helper_for_heavy_target(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The queue worker calls the liveness helper before streaming."""

        class _OneShotDb:
            def __init__(self) -> None:
                self.job = {
                    "id": "j1", "intent": "professional", "priority": 2,
                    "failure_count": 0, "messages_json": "[]",
                    "partial_content": "",
                }
                self.done = False

            async def dequeue_next(self, max_priority: int) -> Any:
                if not self.done:
                    self.done = True
                    return self.job
                return None

            async def complete_job(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def get_pending_jobs(self) -> list[dict[str, Any]]:
                return []

        from proxy import queue_worker, AppState

        systemd = _ProbeFakeSystemd(active="professional", port_alive=False)
        state = AppState()
        state.database = _OneShotDb()
        state.systemd = systemd

        called: list[str] = []

        async def _helper(systemd: Any, target_model: str, state: Any) -> None:
            called.append(target_model)

        monkeypatch.setattr("proxy._ensure_heavy_model_serving", _helper)
        task = asyncio.create_task(queue_worker(state))
        for _ in range(200):
            if called:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert called == ["professional"]
