"""Test harness for the Kinver AI Proxy.

Stubs problematic third-party modules and patches heavy dependency classes
*before* ``import proxy``, then exercises the real FastAPI app via
``httpx.ASGITransport`` with the lifespan disabled so no real
systemd/database/hardware/cooling init runs.
"""
from __future__ import annotations

import sys
import types
import uuid
from collections.abc import AsyncIterator, Awaitable
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import pytest
import pytest_asyncio


@pytest.fixture(autouse=True)
def _fast_idle_grace() -> None:
    """Shrink the bridge's idle-grace completion window for tests.

    ``_IDLE_GRACE_S`` is 45s in production (multi-step turns pause between
    steps while the model generates).  Tests script step-finish + idle
    streams that must return promptly; leaving the production grace in
    place would make every scripted completion wait 45s and the suite
    crawl.  Individual tests may monkeypatch the module attribute back up
    to exercise the grace behavior itself.
    """
    import opencode_bridge

    saved = opencode_bridge._IDLE_GRACE_S
    opencode_bridge._IDLE_GRACE_S = 0.05
    yield
    opencode_bridge._IDLE_GRACE_S = saved


@pytest.fixture(autouse=True)
def _pin_default_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the sole ``SecureBackend`` transport for every test.

    ``constants.py`` loads the project ``.env`` at import
    (``constants.py:110``), so a host ``OPENCODE_BACKEND`` leaks into
    ``os.environ`` for the whole pytest process; ``opencode_backends``
    then resolves its module-level ``BACKEND`` once at import
    (``opencode_backends.py``) and the suite would silently exercise
    whatever transport the host runs in production.  Bridge v4 leaves
    exactly ONE transport — ``SecureBackend`` — so patching BOTH module
    bindings — ``opencode_backends.BACKEND`` (the origin) and
    ``opencode_bridge.BACKEND`` (imported by name at
    ``opencode_bridge.py:58``) — keeps the suite hermetic and invariant to
    the host's ``OPENCODE_BACKEND``.

    This autouse fixture is set up before the test body, so a test's own
    ``monkeypatch.setattr(opencode_bridge, "BACKEND", ...)`` runs
    afterwards and still wins.
    """
    import opencode_backends
    import opencode_bridge
    from opencode_backends import SecureBackend

    monkeypatch.setattr(opencode_backends, "BACKEND", SecureBackend())
    monkeypatch.setattr(opencode_bridge, "BACKEND", SecureBackend())

# Ensure project root is importable when pytest loads conftest from tests/.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# ---------------------------------------------------------------------------
# 1. Stub FlashRank before any import touches tools.py
# ---------------------------------------------------------------------------
_flashrank_stub = types.ModuleType("flashrank")
_flashrank_stub.Ranker = lambda *args, **kwargs: types.SimpleNamespace(
    rerank=lambda *args, **kwargs: []
)
_flashrank_stub.RerankRequest = object
sys.modules["flashrank"] = _flashrank_stub


# ---------------------------------------------------------------------------
# 2. No-op dependency classes (replace real classes before proxy imports them)
# ---------------------------------------------------------------------------
class _NoOpDatabase:
    """In-memory stand-in for the SQLite job queue."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def initialize(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def get_or_create_project(self, *args, **kwargs) -> str:
        return "general"

    async def enqueue_job(self, *args, **kwargs) -> str:
        return str(uuid.uuid4())

    async def complete_job(self, *args, **kwargs) -> None:
        pass

    async def fail_job(self, *args, **kwargs) -> None:
        pass

    async def update_partial_content(self, *args, **kwargs) -> None:
        pass

    async def record_stream_chunk(self, *args, **kwargs) -> None:
        pass

    async def purge_stream_chunks(self, *args, **kwargs) -> None:
        pass

    async def get_pending_jobs(self, *args, **kwargs) -> list[dict[str, Any]]:
        return []

    async def dequeue_next(self, *args, **kwargs) -> None:
        return None

    async def escalate_job(self, *args, **kwargs) -> None:
        pass

    async def cache_lookup(self, *args, **kwargs) -> None:
        return None

    async def cache_store(self, *args, **kwargs) -> None:
        pass


class _NoOpSystemd:
    """Fake systemd service manager that reports every model as ready."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    active_heavy_model: str | None = None

    async def scan_models(self) -> list[dict[str, Any]]:
        return []

    async def get_port(self, domain: str) -> int:
        return 13001

    async def is_active(self, domain: str) -> bool:
        return False

    async def stop_service(self, domain: str) -> None:
        pass

    async def hot_swap(self, *args, **kwargs) -> None:
        pass

    async def unload_all_heavy(self) -> None:
        pass

    def is_gpu_occupied(self) -> bool:
        return False


class _NoOpCooling:
    """No-op predictive cooling state machine for tests."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def prefill_burst(self, path: str) -> None:
        pass

    def generation_hold(self, path: str) -> None:
        pass

    def baseline_idle(self) -> None:
        pass

    @staticmethod
    def hardware_path_for_model(model: str) -> str:
        return "hybrid"


# Patch the modules *before* proxy.py imports them.
import database  # noqa: E402
import systemd  # noqa: E402
import cooling  # noqa: E402

database.Database = _NoOpDatabase  # type: ignore[misc]
systemd.SystemdController = _NoOpSystemd  # type: ignore[misc]
cooling.CoolingStateMachine = _NoOpCooling  # type: ignore[misc]

# ---------------------------------------------------------------------------
# 3. Now it is safe to import the real FastAPI app
# ---------------------------------------------------------------------------
import proxy  # noqa: E402


# ---------------------------------------------------------------------------
# 5. Fixtures
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture
async def app_client() -> AsyncIterator[httpx.AsyncClient]:
    """Yield an httpx async client against the real app with lifespan off.

    ``@pytest_asyncio.fixture`` (not ``@pytest.fixture``) so the async
    generator works under pytest-asyncio strict mode.  No current test
    consumes this fixture directly (the test files declare their own
    local ``pd_client``/``r1_client`` fixtures), but it must not be a
    trap for future tests.
    """
    # Attach no-op component instances so routes can call them without crashing.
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


class FakeChatStream:
    """Async-iterator double for llm.ChatStream."""

    def __init__(self, chunks: AsyncIterator[dict[str, Any]]) -> None:
        self._chunks = chunks

    def __aiter__(self) -> "FakeChatStream":
        return self

    async def __anext__(self) -> dict[str, Any]:
        return await self._chunks.__anext__()

    async def aclose(self) -> None:
        closer = getattr(self._chunks, "aclose", None)
        if closer is not None:
            await closer()


def as_open(
    capture: Callable[..., AsyncIterator[dict[str, Any]]],
) -> Callable[..., Awaitable[FakeChatStream]]:
    """Adapt an existing async-generator stream_llm double to open_chat_stream."""

    async def _open(
        *,
        endpoint: str,
        payload: dict[str, Any],
        port: int = 0,
        headers: Optional[dict[str, str]] = None,
        **kwargs: Any,
    ) -> FakeChatStream:
        return FakeChatStream(
            capture(
                endpoint=endpoint,
                payload=payload,
                port=port,
                headers=headers,
                **kwargs,
            )
        )

    return _open
