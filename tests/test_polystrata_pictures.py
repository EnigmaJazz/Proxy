"""S5 picture support: token cost, validation, pass-through and opt-out.

A well-formed picture reaches PolyStrata unchanged apart from the existing
outbound downscale step; a malformed picture or a disabled feature stops the
request with a client-visible 400 before any upstream call.  All requests use
``httpx.ASGITransport`` — no test contacts a real port.
"""
from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio

import proxy
import routes
from context_governance import _estimate_tokens
from tests.conftest import as_open, _NoOpCooling, _NoOpDatabase, _NoOpSystemd
from tests.test_r1_sse_format import _make_profile_table

_TINY_DATA_URL = (
    "data:image/png;base64,"
    + base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
)


class _Capture:
    """Record the outbound payload for ``as_open`` without a network call."""

    def __init__(self) -> None:
        self.payload: Optional[dict[str, Any]] = None
        self.calls = 0

    def __call__(
        self,
        *,
        endpoint: str,
        payload: dict[str, Any],
        port: int = 0,
        headers: Optional[dict[str, str]] = None,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        self.calls += 1
        self.payload = payload
        return self._stream()

    async def _stream(self) -> AsyncIterator[dict[str, Any]]:
        yield {
            "choices": [{
                "index": 0,
                "delta": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }],
        }


@pytest_asyncio.fixture
async def picture_client() -> Any:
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


def _picture_messages(url: str = _TINY_DATA_URL) -> list[dict[str, Any]]:
    return [{
        "role": "user",
        "content": [
            {"type": "text", "text": "describe this"},
            {"type": "image_url", "image_url": {"url": url, "detail": "high"}},
        ],
    }]


class TestPictureTokenCost:
    def test_one_image_url_part_costs_300(self) -> None:
        message = {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "https://example.test/x.png"}},
        ]}
        assert _estimate_tokens(message) == 300

    def test_large_inline_base64_is_not_counted(self) -> None:
        text = "look " + "data:image/png;base64," + ("A" * (2 * 1024 * 1024))
        tokens = _estimate_tokens({"role": "user", "content": text})
        assert tokens == 300 + len("look ") // 4
        assert tokens < 1_000

    def test_picture_only_string_is_300_not_1(self) -> None:
        message = {"role": "user", "content": _TINY_DATA_URL}
        assert _estimate_tokens(message) == 300

    def test_picture_part_plus_text(self) -> None:
        message = {"role": "user", "content": [
            {"type": "text", "text": "hello world"},
            {"type": "image_url", "image_url": {"url": "https://example.test/x.png"}},
        ]}
        assert _estimate_tokens(message) == 300 + len("hello world") // 4


class TestPictureEndpoint:
    @pytest.mark.asyncio
    async def test_vision_disabled_returns_400(
        self, picture_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(routes, "VISION_ENABLED", False)
        upstream = AsyncMock()
        with patch("routes.open_chat_stream", new=upstream):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={"model": "auto", "messages": _picture_messages(), "stream": True},
                headers={"Authorization": "Bearer agent-key"},
            )
        assert response.status_code == 400
        body = response.json()
        assert body["error"]["type"] == "invalid_request_error"
        assert "disabled" in body["error"]["message"]
        upstream.assert_not_called()

    @pytest.mark.asyncio
    async def test_vision_enabled_reaches_stream(
        self, picture_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(routes, "VISION_ENABLED", True)
        capture = _Capture()
        with patch("routes.open_chat_stream", new=as_open(capture)):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={"model": "auto", "messages": _picture_messages(), "stream": True},
                headers={"Authorization": "Bearer agent-key"},
            )
            text = (await response.aread()).decode()
        assert response.status_code == 200, text
        assert capture.calls == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("messages", "expected"),
        [
            (
                [{"role": "user", "content": [{"type": "image_url"}]}],
                "missing image_url",
            ),
            (
                [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": ""}},
                ]}],
                "missing image_url.url",
            ),
            (
                [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": "   "}},
                ]}],
                "missing image_url.url",
            ),
            (
                [{"role": "user", "content": [
                    {"type": "image", "source": {"type": "file", "data": "abc"}},
                ]}],
                "invalid image source.type",
            ),
            (
                [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,"}},
                ]}],
                "Invalid picture data URL",
            ),
        ],
    )
    async def test_malformed_picture_returns_400_without_upstream(
        self,
        picture_client: Any,
        messages: list[dict[str, Any]],
        expected: str,
    ) -> None:
        upstream = AsyncMock()
        with patch("routes.open_chat_stream", new=upstream):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={"model": "auto", "messages": messages, "stream": True},
                headers={"Authorization": "Bearer agent-key"},
            )
        assert response.status_code == 400
        body = response.json()
        assert body["error"]["type"] == "invalid_request_error"
        assert expected in body["error"]["message"]
        upstream.assert_not_called()

    @pytest.mark.asyncio
    async def test_valid_picture_payload_keeps_data_url_and_detail(
        self, picture_client: Any,
    ) -> None:
        messages = _picture_messages()
        expected_part = messages[0]["content"][1]
        capture = _Capture()
        with patch("routes.open_chat_stream", new=as_open(capture)):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={"model": "auto", "messages": messages, "stream": True},
                headers={"Authorization": "Bearer agent-key"},
            )
            text = (await response.aread()).decode()
        assert response.status_code == 200, text
        assert capture.payload is not None
        sent_user = next(m for m in capture.payload["messages"] if m["role"] == "user")
        assert sent_user["content"][1] == expected_part
        assert sent_user["content"][1]["image_url"]["detail"] == "high"
