"""S2 regression: the proxy never manages a large-model service.

Every chat request uses the one always-on PolyStrata server through a
patched ``routes.open_chat_stream``; no test opens a socket.  A systemd
spy records service-management calls so a regression that starts, stops,
swaps or unloads a local model fails the test.
"""
from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio

import proxy
import routes
from profile_loader import SamplingTable
from tests.conftest import (
    _NoOpCooling,
    _NoOpDatabase,
    as_open,
)


_FORBIDDEN = frozenset({
    "start_service",
    "stop_service",
    "restart_service",
    "hot_swap",
    "unload_all_heavy",
})

_OFF_SAMPLING: dict[str, float] = {
    "temperature": 0.7, "top_p": 1.0, "top_k": 20, "min_p": 0.0,
    "presence_penalty": 1.5, "repetition_penalty": 1.0,
}
_THINKING_SAMPLING: dict[str, float] = {
    "temperature": 0.2, "top_p": 0.95, "top_k": 20, "min_p": 0.0,
    "presence_penalty": 0.0, "repetition_penalty": 1.0,
}


def _make_profile_table() -> SamplingTable:
    """Minimal hand-edited sampling table for the payload builders."""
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
    """A simple CHAT classification: no reclassifier, no cache lookup."""
    return {
        "is_valid": True,
        "intent": "CHAT",
        "priority": 3,
        "complexity": "low",
        "project_name": "general",
        "is_factual": False,
        "tools_required": False,
    }


class _SpySystemd:
    """Systemd spy: port lookup only, every lifecycle call recorded."""

    active_heavy_model: str | None = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _record(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))

    async def get_port(self, domain: str) -> int:
        return 13001

    async def is_active(self, domain: str) -> bool:
        self._record("is_active", domain)
        return False

    async def start_service(self, domain: str, *args: Any, **kwargs: Any) -> int:
        self._record("start_service", domain, *args)
        return 0

    async def stop_service(self, domain: str, *args: Any, **kwargs: Any) -> None:
        self._record("stop_service", domain, *args)

    async def restart_service(self, domain: str, *args: Any, **kwargs: Any) -> int:
        self._record("restart_service", domain, *args)
        return 0

    async def hot_swap(self, from_domain: str, to_domain: str) -> int:
        self._record("hot_swap", from_domain, to_domain)
        return 13001

    async def unload_all_heavy(self) -> None:
        self._record("unload_all_heavy")

    def is_gpu_occupied(self) -> bool:
        return False

    def forbidden_calls(self) -> list[str]:
        return [name for name, _ in self.calls if name in _FORBIDDEN]


class _StreamCapture:
    """Minimal async generator standing in for the upstream model stream."""

    def __init__(self) -> None:
        self.endpoint: str | None = None
        self.port: int | None = None

    async def __call__(
        self,
        *,
        endpoint: str,
        payload: dict[str, Any],
        port: int = 0,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        self.endpoint = endpoint
        self.port = port
        yield {
            "choices": [{
                "index": 0,
                "delta": {"content": "ok"},
                "finish_reason": "stop",
            }],
        }


class _RecordingAsyncClient:
    """httpx.AsyncClient stand-in that records outbound POST URLs."""

    def __init__(self) -> None:
        self.posts: list[str] = []

    async def __aenter__(self) -> "_RecordingAsyncClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def post(
        self, url: str, json: dict[str, Any], timeout: float = 0,
    ) -> object:
        self.posts.append(url)
        return object()


class _PortSystemd:
    """Port lookup only: Front Desk at 13100, PolyStrata at 18600."""

    async def get_port(self, domain: str) -> int:
        return {"frontdesk": 13100, "chatter": 18600}[domain]


@pytest_asyncio.fixture
async def spy_client(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[Any, _SpySystemd]]:
    """App client with a systemd spy; no lifespan, no socket, no frontdesk."""
    monkeypatch.setattr(
        "routes._apply_coding_decision_gate",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "routes.classify_with_frontdesk",
        AsyncMock(return_value=_classification()),
    )

    spy = _SpySystemd()
    proxy.app.state.database = _NoOpDatabase()
    proxy.app.state.systemd = spy
    proxy.app.state.cooler = _NoOpCooling()
    proxy.app.state.hardware = None
    proxy.app.state.active_priority = 3
    proxy.app.state.requests_served = 0
    proxy.app.state.sampling_table = _make_profile_table()

    transport = httpx.ASGITransport(app=proxy.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, spy


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_key",
    ["professional", "coder", "creative", "scholar", "architect", "chatter"],
)
async def test_chat_request_never_manages_a_model(
    spy_client: tuple[Any, _SpySystemd],
    model_key: str,
) -> None:
    """An explicit model streams from the one server with no service calls."""
    client, spy = spy_client
    capture = _StreamCapture()
    with patch("routes.open_chat_stream", new=as_open(capture)):
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": model_key,
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 64,
            },
            headers={"Authorization": "Bearer agent-key"},
        )
        await response.aread()

    assert response.status_code == 200, response.text
    assert capture.endpoint == model_key
    assert spy.forbidden_calls() == [], spy.calls


@pytest.mark.asyncio
async def test_health_reports_polystrata_without_gpu_occupied(
    spy_client: tuple[Any, _SpySystemd],
) -> None:
    """/health names the one server and no longer reports GPU occupancy."""
    client, spy = spy_client
    response = await client.get("/health")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["active_model"] == "polystrata"
    assert "gpu_occupied" not in body
    assert spy.forbidden_calls() == [], spy.calls


class _OneShotDb:
    """Queue database that yields one failed job and then goes empty."""

    def __init__(self, job: dict[str, Any]) -> None:
        self.job = job
        self.done = False
        self.completed: dict[str, Any] | None = None

    async def dequeue_next(self, max_priority: int) -> Any:
        if not self.done:
            self.done = True
            return self.job
        return None

    async def complete_job(self, job_id: str, **kwargs: Any) -> None:
        self.completed = kwargs

    async def get_pending_jobs(self) -> list[dict[str, Any]]:
        return []

    async def fail_job(self, job_id: str, **kwargs: Any) -> None:
        pass

    async def escalate_job(self, job_id: str, target: str) -> None:
        pass


@pytest.mark.asyncio
async def test_failed_job_reaches_cloud_without_local_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """failure_count >= 3 goes to the cloud path, not a local model."""
    job = {
        "id": "cloud-job",
        "intent": "CODE",
        "priority": 2,
        "failure_count": 3,
        "messages_json": '[{"role": "user", "content": "do cloud work"}]',
        "partial_content": "",
    }
    db = _OneShotDb(job)
    spy = _SpySystemd()
    state = proxy.AppState()
    state.database = db
    state.systemd = spy
    state.active_priority = 2

    cloud = AsyncMock(return_value="cloud answer")
    monkeypatch.setattr("proxy.CLOUD_ESCALATION_BACKEND", "opencode")
    monkeypatch.setattr("proxy.opencode_escalation", cloud)

    task = asyncio.create_task(proxy.queue_worker(state))
    for _ in range(200):
        if db.completed is not None:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    cloud.assert_awaited_once_with(3, "do cloud work")
    assert db.completed is not None
    assert db.completed["finish_reason"] == "cloud_escalation"
    assert db.completed["full_content"] == "cloud answer"
    assert spy.forbidden_calls() == [], spy.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_count", [1, 2])
async def test_early_failure_completes_locally_without_cloud(
    monkeypatch: pytest.MonkeyPatch,
    failure_count: int,
) -> None:
    """failure_count 1 or 2 finishes locally with partial content, no cloud."""
    job = {
        "id": f"local-job-{failure_count}",
        "intent": "CODE",
        "priority": 2,
        "failure_count": failure_count,
        "messages_json": '[{"role": "user", "content": "do local work"}]',
        "partial_content": "partial local answer",
    }
    db = _OneShotDb(job)
    spy = _SpySystemd()
    state = proxy.AppState()
    state.database = db
    state.systemd = spy
    state.active_priority = 2

    opencode_cloud = AsyncMock(return_value="opencode answer")
    openrouter_cloud = AsyncMock(return_value="openrouter answer")
    monkeypatch.setattr("proxy.CLOUD_ESCALATION_BACKEND", "opencode")
    monkeypatch.setattr("proxy.opencode_escalation", opencode_cloud)
    monkeypatch.setattr("proxy.openrouter_cloud_escalation", openrouter_cloud)

    task = asyncio.create_task(proxy.queue_worker(state))
    for _ in range(200):
        if db.completed is not None:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    opencode_cloud.assert_not_awaited()
    openrouter_cloud.assert_not_awaited()
    assert db.completed is not None
    assert db.completed["finish_reason"] == "stop"
    assert db.completed["full_content"] == "partial local answer"
    assert state.active_priority == 3
    assert spy.forbidden_calls() == [], spy.calls


@pytest.mark.asyncio
async def test_failure_count_zero_job_keeps_partial_checkpoint() -> None:
    """A claimed failure_count=0 job completes with its stored checkpoint."""
    job = {
        "id": "direct-job",
        "intent": "ARCHITECT",
        "priority": 2,
        "failure_count": 0,
        "messages_json": '[{"role": "user", "content": "do direct work"}]',
        "partial_content": "partial direct answer",
    }
    db = _OneShotDb(job)
    spy = _SpySystemd()
    state = proxy.AppState()
    state.database = db
    state.systemd = spy
    state.active_priority = 2

    task = asyncio.create_task(proxy.queue_worker(state))
    for _ in range(200):
        if db.completed is not None:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert db.completed is not None
    assert db.completed["finish_reason"] == "stop"
    assert db.completed["full_content"] == "partial direct answer"
    assert state.active_priority == 3
    assert spy.forbidden_calls() == [], spy.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_count", [0, 1])
async def test_null_partial_content_completes_with_empty_string(
    failure_count: int,
) -> None:
    """A claimed job with a NULL partial_content column completes with ""."""
    job = {
        "id": f"null-checkpoint-job-{failure_count}",
        "intent": "ARCHITECT",
        "priority": 2,
        "failure_count": failure_count,
        "messages_json": '[{"role": "user", "content": "do direct work"}]',
        "partial_content": None,
    }
    db = _OneShotDb(job)
    spy = _SpySystemd()
    state = proxy.AppState()
    state.database = db
    state.systemd = spy
    state.active_priority = 2

    task = asyncio.create_task(proxy.queue_worker(state))
    for _ in range(200):
        if db.completed is not None:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert db.completed is not None
    assert db.completed["finish_reason"] == "stop"
    assert db.completed["full_content"] == ""
    assert state.active_priority == 3
    assert spy.forbidden_calls() == [], spy.calls


@pytest.mark.asyncio
async def test_chat_tool_skip_keeps_partial_checkpoint() -> None:
    """A claimed CHAT job completes with its stored checkpoint."""
    job = {
        "id": "chat-checkpoint-job",
        "intent": "CHAT",
        "priority": 2,
        "failure_count": 0,
        "messages_json": '[{"role": "user", "content": "chat work"}]',
        "partial_content": "partial chat answer",
    }
    db = _OneShotDb(job)
    spy = _SpySystemd()
    state = proxy.AppState()
    state.database = db
    state.systemd = spy
    state.active_priority = 2

    task = asyncio.create_task(proxy.queue_worker(state))
    for _ in range(200):
        if db.completed is not None:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert db.completed is not None
    assert db.completed["finish_reason"] == "stop"
    assert db.completed["full_content"] == "partial chat answer"
    assert state.active_priority == 3
    assert spy.forbidden_calls() == [], spy.calls


@pytest.mark.parametrize(
    "name",
    (
        "start_service", "stop_service", "restart_service", "hot_swap",
        "unload_all_heavy", "ensure_professional_resident",
    ),
)
def test_real_systemd_controller_exposes_no_service_management(name: str) -> None:
    """The production controller has no service-lifecycle attribute."""
    import importlib
    import sys

    cached = sys.modules.get("systemd")
    if cached is not None:
        del sys.modules["systemd"]
    try:
        fresh = importlib.import_module("systemd")
    finally:
        if cached is not None:
            sys.modules["systemd"] = cached

    ctrl = fresh.SystemdController()  # type: ignore[attr-defined]
    assert not hasattr(ctrl, name), name


@pytest.mark.asyncio
async def test_zram_keepalive_pings_only_front_desk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One keep-alive round posts only to Front Desk; PolyStrata stays
    untouched.  Sleep stops the loop after one round — no 240 s wait."""
    recorder = _RecordingAsyncClient()
    monkeypatch.setattr(proxy.httpx, "AsyncClient", lambda: recorder)

    sleeps = 0

    async def _one_round(seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            raise asyncio.CancelledError()

    monkeypatch.setattr(proxy.asyncio, "sleep", _one_round)

    state = proxy.AppState()
    state.systemd = _PortSystemd()  # type: ignore[assignment]

    with pytest.raises(asyncio.CancelledError):
        await proxy.zram_keepalive_worker(state)

    assert recorder.posts == ["http://127.0.0.1:13100/completion"]
    assert not any("18600" in url for url in recorder.posts)
