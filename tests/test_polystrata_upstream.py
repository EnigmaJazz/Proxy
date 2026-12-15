"""S6/C2: know the upstream status before a response, retry in a controlled way.

The transport doubles here are in-process only: no test contacts a real port.
"""
from __future__ import annotations

import asyncio
import json
import types
from typing import Any, AsyncIterator, Optional
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

import llm
from llm import (
    MAX_RETRIES,
    RETRY_AFTER_MAX_S,
    RETRY_DELAY,
    UpstreamHTTPError,
    UpstreamUnavailableError,
    open_chat_stream,
)
from tests.conftest import (
    FakeChatStream,
    _NoOpCooling,
    _NoOpDatabase,
    _NoOpSystemd,
    as_open,
)

import proxy
import routes


_UPSTREAM_URL = "http://upstream.test/v1/chat/completions"
_SSE_BODY = b'data: {"choices":[]}\n\ndata: [DONE]\n\n'


class _ScriptedTransport(httpx.AsyncBaseTransport):
    """Return scripted responses; the last step repeats on further calls."""

    def __init__(self, steps: list[tuple[int, bytes, dict[str, str]]]) -> None:
        self.steps = steps
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        status, body, extra = self.steps[min(self.calls - 1, len(self.steps) - 1)]
        return httpx.Response(status, content=body, headers=extra, request=request)


def _install_client(
    monkeypatch: pytest.MonkeyPatch,
    transport: httpx.AsyncBaseTransport,
) -> None:
    """Route llm's httpx client through an in-process transport."""
    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(llm.httpx, "AsyncClient", factory)


def _record_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Capture llm's retry delays without actually waiting."""
    delays: list[float] = []

    async def _sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(llm, "asyncio", types.SimpleNamespace(sleep=_sleep))
    return delays


@pytest.mark.asyncio
async def test_http_400_raises_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = _ScriptedTransport([(400, b'{"error":"bad request"}', {})])
    _install_client(monkeypatch, transport)

    with pytest.raises(UpstreamHTTPError) as caught:
        await open_chat_stream(
            endpoint="professional", payload={"messages": []}, api_url=_UPSTREAM_URL,
        )

    assert caught.value.status_code == 400
    assert "bad request" in caught.value.body
    assert caught.value.retry_after is None
    assert transport.calls == 1


@pytest.mark.parametrize("status", [409, 429, 503])
@pytest.mark.asyncio
async def test_retryable_status_retries_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, status: int,
) -> None:
    transport = _ScriptedTransport([
        (status, b"busy", {"Retry-After": "2"}),
        (200, _SSE_BODY, {}),
    ])
    _install_client(monkeypatch, transport)
    delays = _record_sleep(monkeypatch)

    stream = await open_chat_stream(
        endpoint="professional", payload={"messages": []}, api_url=_UPSTREAM_URL,
    )
    chunks = [chunk async for chunk in stream]
    await stream.aclose()

    assert transport.calls == 2
    assert delays == [2.0]
    assert chunks == [{"choices": []}]


@pytest.mark.asyncio
async def test_retry_after_above_max_does_not_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _ScriptedTransport([
        (429, b"slow down", {"Retry-After": "999"}),
        (200, _SSE_BODY, {}),
    ])
    _install_client(monkeypatch, transport)
    delays = _record_sleep(monkeypatch)

    with pytest.raises(UpstreamHTTPError) as caught:
        await open_chat_stream(
            endpoint="professional", payload={"messages": []}, api_url=_UPSTREAM_URL,
        )

    assert caught.value.status_code == 429
    assert caught.value.retry_after == 999.0
    assert transport.calls == 1
    assert delays == []


@pytest.mark.asyncio
async def test_retry_after_60_does_not_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A numeric Retry-After above the cap is not waited out. It is surfaced
    # to the client instead, so the client can decide when to come back.
    assert 60 > RETRY_AFTER_MAX_S
    transport = _ScriptedTransport([
        (503, b"busy", {"Retry-After": "60"}),
        (200, _SSE_BODY, {}),
    ])
    _install_client(monkeypatch, transport)
    delays = _record_sleep(monkeypatch)

    with pytest.raises(UpstreamHTTPError) as caught:
        await open_chat_stream(
            endpoint="professional", payload={"messages": []}, api_url=_UPSTREAM_URL,
        )

    assert caught.value.status_code == 503
    assert caught.value.retry_after == 60.0
    assert transport.calls == 1
    assert delays == []


@pytest.mark.asyncio
async def test_retry_after_under_cap_sleeps_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _ScriptedTransport([
        (429, b"busy", {"Retry-After": "5"}),
        (200, _SSE_BODY, {}),
    ])
    _install_client(monkeypatch, transport)
    delays = _record_sleep(monkeypatch)

    stream = await open_chat_stream(
        endpoint="professional", payload={"messages": []}, api_url=_UPSTREAM_URL,
    )
    await stream.aclose()

    assert transport.calls == 2
    assert delays == [5.0]


@pytest.mark.asyncio
async def test_retry_after_under_cap_exhausted_does_not_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With no attempt left, a Retry-After under the cap still surfaces the
    # error and does not wait before raising.
    monkeypatch.setattr(llm, "MAX_RETRIES", 1)
    transport = _ScriptedTransport([
        (503, b"busy", {"Retry-After": "5"}),
    ])
    _install_client(monkeypatch, transport)
    delays = _record_sleep(monkeypatch)

    with pytest.raises(UpstreamHTTPError) as caught:
        await open_chat_stream(
            endpoint="professional", payload={"messages": []}, api_url=_UPSTREAM_URL,
        )

    assert caught.value.status_code == 503
    assert caught.value.retry_after == 5.0
    assert transport.calls == 1
    assert delays == []


@pytest.mark.asyncio
async def test_http_500_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = _ScriptedTransport([(500, b"server error", {})])
    _install_client(monkeypatch, transport)
    delays = _record_sleep(monkeypatch)

    with pytest.raises(UpstreamHTTPError) as caught:
        await open_chat_stream(
            endpoint="professional", payload={"messages": []}, api_url=_UPSTREAM_URL,
        )

    assert caught.value.status_code == 500
    assert transport.calls == 1
    assert delays == []


@pytest.mark.asyncio
async def test_connect_error_exhausts_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FailingTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            raise httpx.ConnectError("connection refused")

    transport = _FailingTransport()
    _install_client(monkeypatch, transport)
    delays = _record_sleep(monkeypatch)

    with pytest.raises(UpstreamUnavailableError) as caught:
        await open_chat_stream(
            endpoint="professional", payload={"messages": []}, api_url=_UPSTREAM_URL,
        )

    assert caught.value.reason == "connect"
    assert transport.calls == MAX_RETRIES
    assert delays == [RETRY_DELAY] * (MAX_RETRIES - 1)


class _RecordingDb(_NoOpDatabase):
    """No-op database that records job outcomes and cache writes."""

    def __init__(self) -> None:
        self.failed: list[str] = []
        self.completed: list[dict[str, Any]] = []
        self.cached: list[tuple[str, str]] = []

    async def fail_job(self, job_id: str, *args: Any, **kwargs: Any) -> None:
        self.failed.append(job_id)

    async def complete_job(
        self, job_id: str, **kwargs: Any,
    ) -> None:
        self.completed.append({"job_id": job_id, **kwargs})

    async def cache_store(
        self, query: str, answer: str, *args: Any, **kwargs: Any,
    ) -> None:
        self.cached.append((query, answer))


@pytest_asyncio.fixture
async def upstream_client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, _RecordingDb]]:
    """ASGI client with stubbed state and a deterministic LANE-A classifier."""
    db = _RecordingDb()
    proxy.app.state.database = db
    proxy.app.state.systemd = _NoOpSystemd()
    proxy.app.state.cooler = _NoOpCooling()
    proxy.app.state.hardware = None
    proxy.app.state.active_priority = 3
    proxy.app.state.requests_served = 0
    proxy.app.state.sampling_table = None
    monkeypatch.setattr("routes.is_dream_process", AsyncMock(return_value=False))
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
    monkeypatch.setattr(
        "routes._apply_coding_decision_gate", AsyncMock(return_value=None),
    )
    transport = httpx.ASGITransport(app=proxy.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, db


def _request(*, stream: bool = True) -> dict[str, Any]:
    return {
        "model": "auto",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": stream,
    }


_HEADERS = {"Authorization": "Bearer agent-key"}


@pytest.mark.asyncio
async def test_streaming_request_returns_upstream_status_as_json(
    upstream_client: tuple[Any, _RecordingDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = upstream_client

    async def _raise(**kwargs: Any) -> Optional[FakeChatStream]:
        raise UpstreamHTTPError(400, '{"error":"bad model"}')

    monkeypatch.setattr("routes.open_chat_stream", _raise)
    response = await client.post(
        "/v1/chat/completions", json=_request(), headers=_HEADERS,
    )

    assert response.status_code == 400
    assert "text/event-stream" not in response.headers.get("content-type", "")
    body = response.json()
    assert body["error"]["type"] == "upstream_error"
    assert "PolyStrata" in body["error"]["message"]
    assert "bad model" in body["error"]["message"]
    assert db.failed, "the enqueued job must be marked failed before returning"


@pytest.mark.asyncio
async def test_unavailable_upstream_returns_503_json(
    upstream_client: tuple[Any, _RecordingDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = upstream_client

    async def _raise(**kwargs: Any) -> Optional[FakeChatStream]:
        raise UpstreamUnavailableError("connect")

    monkeypatch.setattr("routes.open_chat_stream", _raise)
    response = await client.post(
        "/v1/chat/completions", json=_request(), headers=_HEADERS,
    )

    assert response.status_code == 503
    body = response.json()
    assert body["error"]["type"] == "service_unavailable"
    assert "PolyStrata is not available on port" in body["error"]["message"]
    assert db.failed


@pytest.mark.asyncio
async def test_non_streaming_error_chunk_returns_matching_status(
    upstream_client: tuple[Any, _RecordingDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _db = upstream_client

    async def _error_chunks() -> AsyncIterator[dict[str, Any]]:
        raise UpstreamHTTPError(400, "PolyStrata rejected the request")
        yield {}  # pragma: no cover - makes this an async generator

    async def _open(**kwargs: Any) -> FakeChatStream:
        return FakeChatStream(_error_chunks())

    monkeypatch.setattr("routes.open_chat_stream", _open)
    response = await client.post(
        "/v1/chat/completions", json=_request(stream=False), headers=_HEADERS,
    )

    assert response.status_code == 400
    assert "text/event-stream" not in response.headers.get("content-type", "")
    body = response.json()
    assert body["error"]["status"] == 400
    assert "PolyStrata rejected the request" in body["error"]["message"]


@pytest.mark.asyncio
async def test_open_stream_still_returns_full_sse_flow(
    upstream_client: tuple[Any, _RecordingDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _db = upstream_client

    async def _capture(**kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        yield {
            "choices": [{
                "index": 0,
                "delta": {"role": "assistant", "content": "hello"},
                "finish_reason": "stop",
            }],
        }

    monkeypatch.setattr("routes.open_chat_stream", as_open(_capture))
    response = await client.post(
        "/v1/chat/completions", json=_request(), headers=_HEADERS,
    )

    assert response.status_code == 200
    assert "text/event-stream" in response.headers.get("content-type", "")
    assert "hello" in response.text
    assert "data: [DONE]" in response.text


def _error_stream(error: Any) -> AsyncIterator[str]:
    """SSE string stream with one error data line for the JSON collector."""
    line = f"data: {json.dumps({'error': error})}\n\n"

    async def _stream() -> AsyncIterator[str]:
        yield line

    return _stream()


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        ({"status": 418, "type": "server_error"}, 418),
        ({"status_code": 409, "type": "server_error"}, 409),
        ({"status": 200, "type": "unknown_error"}, 502),
    ],
)
@pytest.mark.asyncio
async def test_collector_explicit_status_fields_use_base_code_rule(
    error: dict[str, Any], expected_status: int,
) -> None:
    """An explicit 400..599 wins; a 200 is ignored and the map applies."""
    from routes import _collect_chat_completion

    body, status = await _collect_chat_completion(_error_stream(error))
    assert status == expected_status
    assert body["error"] == error


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        ({"type": "rate_limit_error"}, 429),
        ({"type": "something_else", "code": "queue_wait_timeout"}, 429),
        ({"type": "model_busy"}, 409),
        ({"type": "invalid_request_error"}, 400),
        ({"type": "server_error"}, 503),
        ({"type": "unknown_error"}, 502),
    ],
)
@pytest.mark.asyncio
async def test_collector_maps_polystrata_error_type_to_status(
    error: dict[str, Any], expected_status: int,
) -> None:
    from routes import _collect_chat_completion

    body, status = await _collect_chat_completion(_error_stream(error))
    assert status == expected_status
    assert body["error"] == error


@pytest.mark.asyncio
async def test_collector_explicit_200_is_ignored_in_favour_of_map() -> None:
    from routes import _collect_chat_completion

    error = {"type": "model_busy", "status": 200, "status_code": 201}
    body, status = await _collect_chat_completion(_error_stream(error))
    assert status == 409
    assert body["error"] == error


@pytest.mark.asyncio
async def test_collector_non_dict_error_returns_502() -> None:
    from routes import _collect_chat_completion

    body, status = await _collect_chat_completion(
        _error_stream("upstream exploded"),
    )
    assert status == 502
    assert body["error"] == "upstream exploded"


@pytest.mark.asyncio
async def test_rate_limited_response_carries_retry_after(
    upstream_client: tuple[Any, _RecordingDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _db = upstream_client

    async def _raise(**kwargs: Any) -> Optional[FakeChatStream]:
        raise UpstreamHTTPError(429, "busy", retry_after=7.9)

    monkeypatch.setattr("routes.open_chat_stream", _raise)
    response = await client.post(
        "/v1/chat/completions", json=_request(), headers=_HEADERS,
    )

    assert response.status_code == 429
    assert response.headers.get("Retry-After") == "7"
    assert response.json()["error"]["type"] == "rate_limited"


@pytest.mark.asyncio
async def test_streaming_response_background_closes_opened_stream(
    upstream_client: tuple[Any, _RecordingDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A streaming response carries a background task that closes the stream.

    Approach: httpx.ASGITransport buffers the SSE body, so the event
    generator's own ``finally`` may already have closed the stream. This test
    captures the constructed ``StreamingResponse`` and awaits its background
    task directly, with the close spy reset, to isolate that path. The body
    is never consumed by the test.
    """
    from starlette.background import BackgroundTask

    client, _db = upstream_client
    closed: list[str] = []

    class _SpyStream(FakeChatStream):
        async def aclose(self) -> None:
            closed.append("aclose")
            await super().aclose()

    async def _capture(**kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        yield {
            "choices": [{
                "index": 0,
                "delta": {"role": "assistant", "content": "hello"},
                "finish_reason": "stop",
            }],
        }

    async def _open(**kwargs: Any) -> FakeChatStream:
        return _SpyStream(_capture(**kwargs))

    monkeypatch.setattr("routes.open_chat_stream", _open)

    made: list[Any] = []
    real_streaming_response = routes.StreamingResponse

    def _capture_response(*args: Any, **kwargs: Any) -> Any:
        response = real_streaming_response(*args, **kwargs)
        made.append(response)
        return response

    monkeypatch.setattr(routes, "StreamingResponse", _capture_response)

    response = await client.post(
        "/v1/chat/completions", json=_request(), headers=_HEADERS,
    )

    assert response.status_code == 200
    assert made, "chat_completions must build a StreamingResponse"
    background = made[0].background
    assert isinstance(background, BackgroundTask), (
        "the streaming response must carry a close background task"
    )

    closed.clear()
    await background()
    assert closed == ["aclose"]


@pytest.mark.asyncio
async def test_non_streaming_mid_stream_error_closes_stream_once(
    upstream_client: tuple[Any, _RecordingDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream that fails mid-iteration is still closed exactly once."""
    client, _db = upstream_client
    closes: list[str] = []

    async def _chunks() -> AsyncIterator[dict[str, Any]]:
        try:
            yield {
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": "partial"},
                    "finish_reason": None,
                }],
            }
            raise RuntimeError("upstream died mid-stream")
        finally:
            # An async generator runs its finally once; a second aclose() on
            # the ChatStream double is a no-op, mirroring ChatStream.aclose.
            closes.append("closed")

    async def _open(**kwargs: Any) -> FakeChatStream:
        return FakeChatStream(_chunks())

    monkeypatch.setattr("routes.open_chat_stream", _open)
    response = await client.post(
        "/v1/chat/completions", json=_request(stream=False), headers=_HEADERS,
    )

    assert response.status_code == 502
    assert closes == ["closed"]


@pytest.mark.parametrize("error_cls", [httpx.ReadError, httpx.WriteError])
@pytest.mark.asyncio
async def test_read_write_error_exhausts_retries(
    monkeypatch: pytest.MonkeyPatch,
    error_cls: type[httpx.TransportError],
) -> None:
    """Read/write failures are transport errors, not raw 500 exceptions."""
    class _FailingTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            raise error_cls("stream broke")

    transport = _FailingTransport()
    _install_client(monkeypatch, transport)
    delays = _record_sleep(monkeypatch)

    with pytest.raises(UpstreamUnavailableError) as caught:
        await open_chat_stream(
            endpoint="professional", payload={"messages": []}, api_url=_UPSTREAM_URL,
        )

    expected = "read" if error_cls is httpx.ReadError else "write"
    assert caught.value.reason == expected
    assert transport.calls == MAX_RETRIES
    assert delays == [RETRY_DELAY] * (MAX_RETRIES - 1)


@pytest.mark.parametrize("client_stream", [True, False])
@pytest.mark.asyncio
async def test_read_error_returns_503_json_not_500(
    upstream_client: tuple[Any, _RecordingDb],
    monkeypatch: pytest.MonkeyPatch,
    client_stream: bool,
) -> None:
    """Both streaming and non-streaming clients get a 503, never a 500."""
    client, db = upstream_client

    class _ReadErrorTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ReadError("upstream read failed")

    _install_client(monkeypatch, _ReadErrorTransport())
    _record_sleep(monkeypatch)

    response = await client.post(
        "/v1/chat/completions",
        json=_request(stream=client_stream),
        headers=_HEADERS,
    )

    assert response.status_code == 503
    body = response.json()
    assert body["error"]["type"] == "service_unavailable"
    assert "PolyStrata is not available on port" in body["error"]["message"]
    assert db.failed


@pytest.mark.asyncio
async def test_stream_llm_unavailable_error_chunk_carries_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stream_llm propagates UpstreamUnavailableError; _event_stream emits 503."""
    class _ReadErrorTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ReadError("upstream read failed")

    _install_client(monkeypatch, _ReadErrorTransport())
    _record_sleep(monkeypatch)

    from routing import RouteDecision

    state = types.SimpleNamespace(
        database=_RecordingDb(), systemd=None, cooler=None, active_priority=3,
    )
    route = RouteDecision(model_key="professional", port=18600)
    lines = [
        line
        async for line in routes._event_stream(
            state=state,
            app=proxy.app,
            route=route,
            payload={"messages": [], "model": "professional"},
            fwd_headers={},
            job_id="read-error-job",
            project_id="general",
            processed_messages=[],
            requested_model="auto",
            hardware_path="gpu",
        )
    ]
    errors = [
        json.loads(line[6:])["error"]
        for line in lines
        if line.startswith("data: ") and '"error"' in line
    ]
    assert errors, "the terminal SSE chunk must carry an error"
    assert errors[-1]["status"] == 503
    assert errors[-1]["type"] == "upstream_error"


_MID_STREAM_ERROR = {
    "error": {
        "type": "rate_limit_error",
        "code": "queue_wait_timeout",
        "message": "Queue wait expired before generation started",
    },
}


async def _queue_expiry_chunks() -> AsyncIterator[dict[str, Any]]:
    """An upstream 200 stream that emits an SSE queue-expiry error after output."""
    yield {
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": "partial"},
            "finish_reason": None,
        }],
    }
    yield dict(_MID_STREAM_ERROR)


@pytest.mark.asyncio
async def test_mid_stream_upstream_error_is_relayed_without_replay(
    upstream_client: tuple[Any, _RecordingDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The streaming client sees the error chunk; the request is not replayed."""
    client, _db = upstream_client
    opened: list[dict[str, Any]] = []

    async def _open(**kwargs: Any) -> FakeChatStream:
        opened.append(kwargs.get("payload") or {})
        return FakeChatStream(_queue_expiry_chunks())

    monkeypatch.setattr("routes.open_chat_stream", _open)
    response = await client.post(
        "/v1/chat/completions", json=_request(), headers=_HEADERS,
    )

    assert response.status_code == 200
    assert "text/event-stream" in response.headers.get("content-type", "")
    errors = [
        json.loads(line[len("data: "):])["error"]
        for line in response.text.splitlines()
        if line.startswith("data: ") and '"error"' in line
    ]
    assert len(errors) == 1
    assert errors[0]["type"] == "rate_limit_error"
    assert errors[0]["code"] == "queue_wait_timeout"
    assert "Queue wait expired" in errors[0]["message"]
    assert len(opened) == 1, "a mid-stream error must not replay the request"


@pytest.mark.asyncio
async def test_mid_stream_upstream_error_gives_non_streaming_client_error_status(
    upstream_client: tuple[Any, _RecordingDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The non-streaming client gets 429 and the error body, never 200."""
    client, _db = upstream_client
    opened: list[dict[str, Any]] = []

    async def _open(**kwargs: Any) -> FakeChatStream:
        opened.append(kwargs.get("payload") or {})
        return FakeChatStream(_queue_expiry_chunks())

    monkeypatch.setattr("routes.open_chat_stream", _open)
    response = await client.post(
        "/v1/chat/completions", json=_request(stream=False), headers=_HEADERS,
    )

    assert response.status_code == 429
    assert "text/event-stream" not in response.headers.get("content-type", "")
    body = response.json()
    assert body["error"]["type"] == "rate_limit_error"
    assert body["error"]["code"] == "queue_wait_timeout"
    assert "Queue wait expired" in body["error"]["message"]
    assert len(opened) == 1


@pytest.mark.asyncio
async def test_sse_error_event_fails_job_without_completion_or_cache(
    upstream_client: tuple[Any, _RecordingDb],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One error chunk reaches the client; the job fails, no completion/cache."""
    client, db = upstream_client
    # Make the cache path reachable: a normal finish would store this answer.
    factual = {
        "is_valid": True,
        "intent": "CHAT",
        "priority": 2,
        "complexity": "low",
        "project_name": "general",
        "is_factual": True,
        "tools_required": False,
    }
    monkeypatch.setattr(
        "routes.classify_with_frontdesk", AsyncMock(return_value=factual),
    )
    opened: list[dict[str, Any]] = []
    failed_before = len(db.failed)

    async def _open(**kwargs: Any) -> FakeChatStream:
        opened.append(kwargs.get("payload") or {})
        return FakeChatStream(_queue_expiry_chunks())

    monkeypatch.setattr("routes.open_chat_stream", _open)
    response = await client.post(
        "/v1/chat/completions", json=_request(), headers=_HEADERS,
    )

    assert response.status_code == 200
    assert "text/event-stream" in response.headers.get("content-type", "")
    error_lines = [
        line for line in response.text.splitlines()
        if line.startswith("data: ") and '"error"' in line
    ]
    assert len(error_lines) == 1
    error = json.loads(error_lines[0][len("data: "):])["error"]
    assert error["type"] == "rate_limit_error"
    assert error["code"] == "queue_wait_timeout"
    assert response.text.count("data: [DONE]") == 1
    assert len(opened) == 1, "a mid-stream error must not replay the request"
    assert len(db.failed) == failed_before + 1
    assert db.completed == [], "an error stream must not complete the job"
    assert db.cached == [], "an error stream must not write a cache entry"


@pytest.mark.asyncio
async def test_sse_error_fails_job_when_client_closes_before_done() -> None:
    """Closing at the first error chunk still leaves the job failed.

    The fail write runs before the yield, so generator cleanup cannot turn
    the outcome back into a client cancellation.
    """
    from routing import RouteDecision

    db = _RecordingDb()
    state = types.SimpleNamespace(
        database=db,
        systemd=_NoOpSystemd(),
        cooler=_NoOpCooling(),
        active_priority=3,
    )
    job_id = "early-close-error-job"
    stream = routes._event_stream(
        state=state,
        app=proxy.app,
        route=RouteDecision(model_key="professional", port=18600),
        payload={"messages": [], "model": "professional"},
        fwd_headers={},
        job_id=job_id,
        project_id="general",
        processed_messages=[],
        requested_model="auto",
        hardware_path="gpu",
        chat_stream=FakeChatStream(_queue_expiry_chunks()),
    )
    lines: list[str] = []
    async for line in stream:
        lines.append(line)
        if '"error"' in line:
            break
    await stream.aclose()

    assert any('"error"' in line for line in lines)
    assert not any("[DONE]" in line for line in lines)
    assert db.failed == [job_id]
    assert db.completed == []
    assert db.cached == []


class _AcloseResponse:
    """Response double whose first close can be cancelled."""

    def __init__(self, cancel_first: bool = False) -> None:
        self.calls = 0
        self.cancel_first = cancel_first

    def aiter_lines(self) -> AsyncIterator[str]:
        async def _lines() -> AsyncIterator[str]:
            return
            yield ""  # pragma: no cover - keeps this an async generator
        return _lines()

    async def aclose(self) -> None:
        self.calls += 1
        if self.cancel_first and self.calls == 1:
            raise asyncio.CancelledError()


class _AcloseClient:
    """Client double that counts close calls."""

    def __init__(self) -> None:
        self.calls = 0

    async def aclose(self) -> None:
        self.calls += 1


@pytest.mark.asyncio
async def test_chat_stream_aclose_closes_client_on_cancellation() -> None:
    """A cancelled response close still closes the client and re-raises."""
    response = _AcloseResponse(cancel_first=True)
    client = _AcloseClient()
    stream = llm.ChatStream(
        response, client, endpoint="professional",  # type: ignore[arg-type]
    )

    task = asyncio.create_task(stream.aclose())
    with pytest.raises(asyncio.CancelledError):
        await task

    assert client.calls == 1, "cancellation must not leak the client"
    assert stream._closed is False, "a cancelled close is not a complete close"

    await stream.aclose()
    assert stream._closed is True


@pytest.mark.asyncio
async def test_chat_stream_aclose_is_noop_after_success() -> None:
    """A second aclose after a complete close does not close twice."""
    response = _AcloseResponse()
    client = _AcloseClient()
    stream = llm.ChatStream(
        response, client, endpoint="professional",  # type: ignore[arg-type]
    )

    await stream.aclose()
    await stream.aclose()

    assert response.calls == 1
    assert client.calls == 1
    assert stream._closed is True
