"""S5 picture support: token cost, validation, pass-through and opt-out.

A well-formed picture reaches PolyStrata unchanged apart from the existing
outbound downscale step; a malformed picture or a disabled feature stops the
request with a client-visible 400 before any upstream call.  All requests use
``httpx.ASGITransport`` — no test contacts a real port.
"""
from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio

import llm
import proxy
import routes
from context_governance import _estimate_tokens
from llm import UpstreamHTTPError
from profile_loader import SamplingTable, default_sampling_table, load_model_profiles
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

    def test_large_inline_base64_string_is_counted_as_text(self) -> None:
        # A data URL in a string is text, not a typed picture part. The full
        # character length is counted; no picture cost is applied.
        text = "look " + "data:image/png;base64," + ("A" * (2 * 1024 * 1024))
        tokens = _estimate_tokens({"role": "user", "content": text})
        assert tokens == len(text) // 4

    def test_picture_url_string_is_counted_as_text(self) -> None:
        message = {"role": "user", "content": _TINY_DATA_URL}
        assert _estimate_tokens(message) == len(_TINY_DATA_URL) // 4

    def test_text_parts_sum_before_dividing(self) -> None:
        # Four 2-char parts: 8//4 = 2. Per-part division gave 0 and then
        # forced the whole message to the 1-token floor.
        message = {"role": "user", "content": [
            {"type": "text", "text": "ab"},
            {"type": "text", "text": "cd"},
            {"type": "text", "text": "ef"},
            {"type": "text", "text": "gh"},
        ]}
        assert _estimate_tokens(message) == 2

    def test_two_picture_parts_cost_600(self) -> None:
        message = {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
            {"type": "image", "source": {"type": "base64", "data": "AAAA"}},
        ]}
        assert _estimate_tokens(message) == 600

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

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("text", "vision"),
        [
            ("look at data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg'></svg>", True),
            ("look at data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg'></svg>", False),
            ("see data:image/png;base64,AAAA", True),
            ("see data:image/png;base64,AAAA", False),
        ],
    )
    async def test_text_that_mentions_a_data_url_reaches_stream(
        self,
        picture_client: Any,
        monkeypatch: pytest.MonkeyPatch,
        text: str,
        vision: bool,
    ) -> None:
        monkeypatch.setattr(routes, "VISION_ENABLED", vision)
        capture = _Capture()
        with patch("routes.open_chat_stream", new=as_open(capture)):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": text}],
                    "stream": True,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            body_text = (await response.aread()).decode()
        assert response.status_code == 200, body_text
        assert capture.calls == 1

    @pytest.mark.asyncio
    async def test_local_path_picture_url_returns_400(self, picture_client: Any) -> None:
        messages = [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "/tmp/pic.png"}},
        ]}]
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
        assert "data:image/" in body["error"]["message"]
        upstream.assert_not_called()

    @pytest.mark.asyncio
    async def test_upstream_400_reaches_client(self, picture_client: Any) -> None:
        # Approach used: an open_chat_stream patch that raises
        # UpstreamHTTPError(400, ...). No real socket is opened.
        async def _raise_400(**kwargs: Any) -> Any:
            raise UpstreamHTTPError(400, "picture rejected upstream")

        with patch("routes.open_chat_stream", new=_raise_400):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": _picture_messages(),
                    "stream": True,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
        assert response.status_code == 400
        body = response.json()
        assert "400" in body["error"]["message"]
        assert "picture rejected upstream" in body["error"]["message"]

    @pytest.mark.asyncio
    async def test_picture_body_reaches_fake_http_server_unchanged(
        self, picture_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(
                200,
                content=(
                    'data: {"choices":[{"index":0,"delta":'
                    '{"role":"assistant","content":"ok"},'
                    '"finish_reason":"stop"}]}\n\n'
                    "data: [DONE]\n\n"
                ),
                headers={"content-type": "text/event-stream"},
            )

        # Fake HTTP server: a real httpx.MockTransport behind a monkeypatched
        # llm.httpx.AsyncClient, so open_chat_stream sends a real request body.
        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            llm.httpx,
            "AsyncClient",
            lambda **kwargs: real_client(
                transport=httpx.MockTransport(handler), **kwargs
            ),
        )
        messages = _picture_messages()
        expected_part = messages[0]["content"][1]
        response = await picture_client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": messages, "stream": True},
            headers={"Authorization": "Bearer agent-key"},
        )
        body_text = (await response.aread()).decode()
        assert response.status_code == 200, body_text
        assert len(seen) == 1
        sent_user = next(m for m in seen[0]["messages"] if m["role"] == "user")
        assert expected_part in sent_user["content"]

    @pytest.mark.asyncio
    async def test_text_only_chat_works_with_vision_disabled(
        self, picture_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(routes, "VISION_ENABLED", False)
        capture = _Capture()
        classification: dict[str, Any] = {
            "is_valid": True,
            "intent": "CHAT",
            "priority": 2,
            "complexity": "low",
            "project_name": "general",
            "is_factual": False,
            "tools_required": False,
        }
        with patch("routes.open_chat_stream", new=as_open(capture)), \
             patch(
                 "routes.classify_with_frontdesk",
                 new=AsyncMock(return_value=classification),
             ):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "Hello there"}],
                    "stream": True,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            body_text = (await response.aread()).decode()
        assert response.status_code == 200, body_text
        assert capture.calls == 1


def _task_mode_table() -> SamplingTable:
    """Table where the IMAGE task maps to ``off`` instead of picture ``low``.

    This makes the two path distinguishable in the outbound payload: the
    task table gives ``off``/0.7, while a typed picture gives ``low``/1.0.
    """
    base = default_sampling_table()
    return SamplingTable(
        modes={name: dict(row) for name, row in base.modes.items()},
        task_modes={**base.task_modes, "IMAGE": "off"},
    )


class TestPictureModeSelectionAndCache:
    @pytest.mark.asyncio
    async def test_inline_data_url_text_uses_task_mode_not_picture_low(
        self, picture_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(proxy.app.state, "sampling_table", _task_mode_table())
        capture = _Capture()
        with patch("routes.open_chat_stream", new=as_open(capture)):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{
                        "role": "user",
                        "content": "see data:image/png;base64,AAAA",
                    }],
                    "stream": True,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            body_text = (await response.aread()).decode()
        assert response.status_code == 200, body_text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == "off"
        assert capture.payload["temperature"] == 0.7

    @pytest.mark.asyncio
    async def test_inline_data_url_text_uses_shipped_task_mode(
        self, picture_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """With the shipped table, a data URL in text keeps the CHAT row.

        The shipped table maps CHAT to off (0.7) and IMAGE to low (1.0).
        Old code forced IMAGE from the text and sent the low row.
        """
        from constants import PROJECT_ROOT

        shipped = load_model_profiles(
            PROJECT_ROOT / "config" / "model_profiles.yaml"
        )
        assert shipped.mode_for_task("IMAGE") == "low"
        monkeypatch.setattr(proxy.app.state, "sampling_table", shipped)
        monkeypatch.setattr(
            "routes.classify_with_frontdesk",
            AsyncMock(return_value={
                "is_valid": True,
                "intent": "CHAT",
                "priority": 2,
                "complexity": "low",
                "project_name": "general",
                "is_factual": False,
                "tools_required": False,
            }),
        )
        capture = _Capture()
        with patch("routes.open_chat_stream", new=as_open(capture)):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{
                        "role": "user",
                        "content": "see data:image/png;base64,AAAA",
                    }],
                    "stream": True,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            body_text = (await response.aread()).decode()
        assert response.status_code == 200, body_text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == "off"
        assert capture.payload["temperature"] == 0.7
        assert capture.payload["presence_penalty"] == 1.5

    @pytest.mark.asyncio
    async def test_typed_picture_part_selects_low_mode(
        self, picture_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(proxy.app.state, "sampling_table", _task_mode_table())
        monkeypatch.setattr(routes, "VISION_ENABLED", True)
        capture = _Capture()
        with patch("routes.open_chat_stream", new=as_open(capture)):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": _picture_messages(),
                    "stream": True,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            body_text = (await response.aread()).decode()
        assert response.status_code == 200, body_text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == "low"
        assert capture.payload["temperature"] == 1.0

    @pytest.mark.asyncio
    async def test_inline_data_url_text_with_client_model_has_no_low_mode(
        self, picture_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(proxy.app.state, "sampling_table", _task_mode_table())
        capture = _Capture()
        with patch("routes.open_chat_stream", new=as_open(capture)):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={
                    "model": "professional",
                    "messages": [{
                        "role": "user",
                        "content": "see data:image/png;base64,AAAA",
                    }],
                    "stream": True,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            body_text = (await response.aread()).decode()
        assert response.status_code == 200, body_text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == "off"
        assert capture.payload["temperature"] == 0.7

    @pytest.mark.asyncio
    async def test_picture_factual_request_skips_text_cache(
        self, picture_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(routes, "VISION_ENABLED", True)
        cache_read = AsyncMock(return_value=None)
        cache_write = AsyncMock()
        monkeypatch.setattr(routes, "check_semantic_cache", cache_read)
        db = proxy.app.state.database
        monkeypatch.setattr(db, "cache_store", cache_write)
        messages = [
            {"role": "user", "content": "what is the capital of France"},
            {"role": "user", "content": [
                {"type": "text", "text": "describe this"},
                {"type": "image_url", "image_url": {
                    "url": _TINY_DATA_URL, "detail": "high",
                }},
            ]},
        ]
        capture = _Capture()
        with patch("routes.open_chat_stream", new=as_open(capture)):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={"model": "auto", "messages": messages, "stream": True},
                headers={"Authorization": "Bearer agent-key"},
            )
            body_text = (await response.aread()).decode()
        assert response.status_code == 200, body_text
        cache_read.assert_not_called()
        cache_write.assert_not_called()

    @pytest.mark.asyncio
    async def test_text_factual_request_reads_and_stores_cache(
        self, picture_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cache_read = AsyncMock(return_value=None)
        cache_write = AsyncMock()
        classification: dict[str, Any] = {
            "is_valid": True,
            "intent": "CHAT",
            "priority": 2,
            "complexity": "low",
            "project_name": "general",
            "is_factual": True,
            "tools_required": False,
        }
        monkeypatch.setattr(routes, "check_semantic_cache", cache_read)
        monkeypatch.setattr(
            routes, "classify_with_frontdesk",
            AsyncMock(return_value=classification),
        )
        db = proxy.app.state.database
        monkeypatch.setattr(db, "cache_store", cache_write)
        capture = _Capture()
        with patch("routes.open_chat_stream", new=as_open(capture)):
            response = await picture_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{
                        "role": "user",
                        "content": "what is the capital of France",
                    }],
                    "stream": True,
                },
                headers={"Authorization": "Bearer agent-key"},
            )
            body_text = (await response.aread()).decode()
        assert response.status_code == 200, body_text
        cache_read.assert_awaited_once()
        cache_write.assert_awaited_once()
