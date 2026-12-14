"""R19 tests: client-named-model override + R1/R7 client-wins contract.

These regression tests pin three contracts:

1. Client model selection is honored — ``stream_llm()`` is called with the
   client's model even when the frontdesk classifier would have picked a
   different one.
2. Client sampling parameters (temperature/top_p/max_tokens) are forwarded
   verbatim when the client picks the model — no proxy override.
3. The auto-routing path applies the mode's sampling set to the payload.
"""
from __future__ import annotations

from typing import Any, AsyncIterator, Optional
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio

import proxy
from profile_loader import SamplingTable
from routing import RouteDecision
from tests.conftest import as_open


# ---------------------------------------------------------------------------
# Self-contained async test client fixture
# ---------------------------------------------------------------------------
# conftest.py now declares ``app_client`` as a proper ``@pytest_asyncio.fixture``
# (async generator). This file still declares its own equivalent so it stays
# independent of conftest.

@pytest_asyncio.fixture
async def r19_client() -> Any:
    """Yield an httpx async client against the real app with state stubbed."""
    from tests.conftest import (
        _NoOpCooling,
        _NoOpDatabase,
        _NoOpSystemd,
    )

    proxy.app.state.database = _NoOpDatabase()
    proxy.app.state.systemd = _NoOpSystemd()
    proxy.app.state.cooler = _NoOpCooling()
    proxy.app.state.hardware = None
    proxy.app.state.active_heavy_model = None
    proxy.app.state.active_priority = 3
    proxy.app.state.requests_served = 0

    transport = httpx.ASGITransport(app=proxy.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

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

    Assertion changed: the profile lookup is replaced by one mode table.
    Auto requests take the CHAT mode's 0.7/1.0 set and max_tokens comes
    from the client (4096 when absent); thinking_budget_tokens is gone.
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


def _classification() -> dict[str, Any]:
    """Return a deterministic CHAT classification from the frontdesk."""
    return {
        "is_valid": True,
        "intent": "CHAT",
        "priority": 2,
        "complexity": "low",
        "project_name": "general",
        "is_factual": False,
        "tools_required": False,
    }


def _route_decision() -> RouteDecision:
    """Return a deterministic Lane-A RouteDecision (model=chatter)."""
    return RouteDecision(
        model_key="chatter",
        port=13001,
        is_cpu_fallback=False,
        hardware_path="gpu",
        priority=2,
        intent="CHAT",
        project_id="general",
        is_factual=False,
        is_lane_b=False,
    )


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
        payload: dict[str, Any],
        port: int = 0,
        headers: Optional[dict[str, str]] = None,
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


def _install_profiles() -> None:
    """Install a deterministic profile table on ``proxy.app.state``."""
    proxy.app.state.sampling_table = _make_profile_table()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestClientNamedModel:
    """R19: client-named model + R1/R7 client-wins contract."""

    @pytest.mark.asyncio
    async def test_client_named_model_overrides_route(
        self, r19_client,
    ) -> None:
        """Contract 1: ``model='coder'`` → ``stream_llm(endpoint='coder')``."""
        _install_profiles()
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification()),
             ), \
             patch(
                 "routes.resolve_route_for_lane_a",
                 new=AsyncMock(return_value=_route_decision()),
             ):
            response = await r19_client.post(
                "/v1/chat/completions",
                json={
                    "model": "coder",
                    "messages": [{"role": "user", "content": "hello"}],
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.endpoint == "coder", (
            f"expected endpoint='coder', got {capture.endpoint!r}"
        )

    @pytest.mark.asyncio
    async def test_client_sampling_params_honored(
        self, r19_client,
    ) -> None:
        """Contract 2: client sampling params forwarded verbatim (R1/R7)."""
        _install_profiles()
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification()),
             ), \
             patch(
                 "routes.resolve_route_for_lane_a",
                 new=AsyncMock(return_value=_route_decision()),
             ):
            response = await r19_client.post(
                "/v1/chat/completions",
                json={
                    "model": "coder",
                    "messages": [{"role": "user", "content": "hello"}],
                    "temperature": 0.5,
                    "top_p": 0.7,
                    "max_tokens": 1234,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            await response.aread()

        assert response.status_code == 200, response.text
        assert capture.endpoint == "coder"
        assert capture.payload is not None
        assert capture.payload["temperature"] == 0.5
        assert capture.payload["top_p"] == 0.7
        assert capture.payload["max_tokens"] == 1234

    @pytest.mark.asyncio
    async def test_auto_routed_uses_profile_values(
        self, r19_client,
    ) -> None:
        """Contract 3: ``model='auto'`` applies the mode sampling set."""
        _install_profiles()
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=_classification()),
             ), \
             patch(
                 "routes.resolve_route_for_lane_a",
                 new=AsyncMock(return_value=_route_decision()),
             ):
            response = await r19_client.post(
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
        assert capture.endpoint == "chatter"
        assert capture.payload is not None
        assert capture.payload["temperature"] == 0.7
        assert capture.payload["top_p"] == 1.0
        assert capture.payload["max_tokens"] == 1234


# ---------------------------------------------------------------------------
# Triage message contract — R19 follow-up
# ---------------------------------------------------------------------------

class TestTriageMessage:
    """Triage message must reflect the actual destination, not the
    (overridden) classifier intent.  The R19 override silently broke
    the user-facing message: it said 'classified as CHAT' while routing
    to Professional.
    """

    def _route(self, model_key: str, intent: str, port: int = 13109) -> Any:
        from routing import RouteDecision
        return RouteDecision(
            model_key=model_key,
            port=port,
            is_cpu_fallback=False,
            hardware_path="gpu",
            priority=2,
            intent=intent,
            project_id="general",
            is_factual=False,
            is_lane_b=False,
        )

    def test_auto_routed_keeps_classifier_intent_in_message(self) -> None:
        """Standard auto path: message says 'classified as X'."""
        from routes import _build_triage_message
        msg = _build_triage_message(
            self._route(model_key="professional", intent="CODE"),
            client_named_model=False,
        )
        assert "classified as CODE" in msg
        assert "Professional" in msg
        assert "Client specified" not in msg

    def test_client_override_message_does_not_lie_about_intent(self) -> None:
        """R19 override: message must NOT say 'classified as CHAT' when
        routing to Professional — that was the user-visible bug."""
        from routes import _build_triage_message
        msg = _build_triage_message(
            self._route(model_key="professional", intent="CHAT"),
            client_named_model=True,
        )
        # The misleading "classified as CHAT" must be gone.
        assert "classified as CHAT" not in msg
        # The client-specified framing must be present.
        assert "Client specified" in msg
        # The model label and port must still be shown.
        assert "Professional" in msg
        assert "13109" in msg
        # The classifier's suggestion is preserved as context, not the
        # primary classification claim.
        assert "frontdesk suggested CHAT" in msg

    def test_client_override_mentions_correct_intent(self) -> None:
        """The classifier's intent is shown for context, regardless of
        what the classifier actually said."""
        from routes import _build_triage_message
        for classified_intent in ("CHAT", "CODE", "CREATIVE", "TOOL"):
            msg = _build_triage_message(
                self._route(model_key="professional", intent=classified_intent),
                client_named_model=True,
            )
            assert f"frontdesk suggested {classified_intent}" in msg, (
                f"expected 'frontdesk suggested {classified_intent}' in {msg!r}"
            )
            assert "classified as" not in msg, (
                f"override message must not say 'classified as': {msg!r}"
            )
