"""Endpoint and port-resolution contract for the single PolyStrata server.

Covers S1 and S9: every model domain resolves to the one PolyStrata port,
including the retired "frontdesk" name and unknown names, and ``/v1/models``
is built from constants and never from systemd discovery.

No test in this file contacts a live port or runs systemctl.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
import pytest_asyncio

import constants
import proxy
import routes


def _real_systemd() -> tuple[Any, Any]:
    """Return (fresh systemd module, real SystemdController class).

    ``tests/conftest.py`` replaces ``systemd.SystemdController`` with a no-op
    at import time so proxy tests never touch systemctl. Re-import the module
    fresh to reach the real class, then restore the patched module so the rest
    of the suite is unaffected.
    """
    cached = sys.modules.get("systemd")
    if cached is not None:
        del sys.modules["systemd"]
    try:
        fresh = importlib.import_module("systemd")
    finally:
        if cached is not None:
            sys.modules["systemd"] = cached
    return fresh, fresh.SystemdController


class TestSingleServerConstants:
    """The one server is described by constants, not by scattered literals."""

    def test_polystrata_constants_are_consistent(self) -> None:
        assert constants.POLYSTRATA_HOST == "127.0.0.1"
        assert constants.POLYSTRATA_PORT == 18600
        assert constants.POLYSTRATA_BASE_URL == "http://127.0.0.1:18600/v1"
        assert constants.POLYSTRATA_MODEL == "qwen4-35b-a3b-ud-iq4_xs"
        assert constants.POLYSTRATA_HEALTH_URL == "http://127.0.0.1:18600/health"
        assert constants.MAX_STOP_SEQUENCES == 4

    def test_all_model_endpoints_share_one_url(self) -> None:
        url = constants.POLYSTRATA_BASE_URL + "/chat/completions"
        for key in ("professional", "chatter", "scholar", "creative", "architect", "coder"):
            assert constants.LLAMA_ENDPOINTS[key] == url
        assert "frontdesk" not in constants.LLAMA_ENDPOINTS

    def test_cloud_endpoint(self) -> None:
        assert constants.LLAMA_ENDPOINTS["cloud"] == (
            "https://openrouter.ai/api/v1/chat/completions"
        )

    def test_context_windows(self) -> None:
        for key, window in constants.RUNTIME_CONTEXT_WINDOWS.items():
            assert window == 131_072, f"{key} has a non-shared window"
        assert "frontdesk" not in constants.RUNTIME_CONTEXT_WINDOWS


class TestGetPort:
    """One port rule: PolyStrata for every domain, including retired names."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "domain",
        [
            "professional", "coder", "scholar", "chatter", "architect",
            "creative", "frontdesk", "no-such-domain",
        ],
    )
    async def test_every_domain_uses_polystrata_port(
        self, domain: str, tmp_path: Path,
    ) -> None:
        _fresh, cls = _real_systemd()
        ctrl = cls(systemd_dir=str(tmp_path))
        assert await ctrl.get_port(domain) == constants.POLYSTRATA_PORT

    @pytest.mark.asyncio
    async def test_unknown_domain_uses_polystrata_port_not_13109(
        self, tmp_path: Path,
    ) -> None:
        """An unknown domain must never fall back to the old professional port."""
        _fresh, cls = _real_systemd()
        ctrl = cls(systemd_dir=str(tmp_path))
        port = await ctrl.get_port("no-such-domain")
        assert port == constants.POLYSTRATA_PORT
        assert port != 13109

    @pytest.mark.asyncio
    async def test_unit_file_port_is_ignored(self, tmp_path: Path) -> None:
        """A unit file with a different --port must not change resolution."""
        _fresh, cls = _real_systemd()
        ctrl = cls(systemd_dir=str(tmp_path))
        unit = tmp_path / "llama-frontdesk.service"
        unit.write_text(
            'ExecStart=/usr/bin/llama-server --host 127.0.0.1 --port 13111\n',
            encoding="utf-8",
        )
        assert await ctrl.get_port("frontdesk") == constants.POLYSTRATA_PORT

    @pytest.mark.asyncio
    async def test_port_is_cached_after_first_lookup(self, tmp_path: Path) -> None:
        """The cached value stays stable even if a unit file appears later."""
        _fresh, cls = _real_systemd()
        ctrl = cls(systemd_dir=str(tmp_path))
        assert await ctrl.get_port("frontdesk") == constants.POLYSTRATA_PORT

        unit = tmp_path / "llama-frontdesk.service"
        unit.write_text("ExecStart=/x --port 13111\n", encoding="utf-8")
        assert await ctrl.get_port("frontdesk") == constants.POLYSTRATA_PORT

    @pytest.mark.asyncio
    async def test_nonexistent_systemd_dir_still_resolves_ports(
        self, tmp_path: Path,
    ) -> None:
        """Every port resolves even when the systemd dir is absent."""
        _fresh, cls = _real_systemd()
        missing = tmp_path / "no-such-dir"
        ctrl = cls(systemd_dir=str(missing))
        assert not missing.exists()
        assert await ctrl.get_port("frontdesk") == constants.POLYSTRATA_PORT
        assert await ctrl.get_port("professional") == constants.POLYSTRATA_PORT


def _expected_models() -> list[dict[str, Any]]:
    """The fixed /v1/models list, built from constants alone."""
    windows = constants.RUNTIME_CONTEXT_WINDOWS
    auto_entry: dict[str, Any] = {
        "id": "auto",
        "object": "model",
        "owned_by": "proxy-orchestrator",
        "port": 0,
    }
    if windows:
        auto_ctx: int = min(windows.values())
        auto_entry["context_length"] = auto_ctx
        auto_entry["max_model_len"] = auto_ctx
    models: list[dict[str, Any]] = [auto_entry]
    for key in constants.ALL_MODEL_KEYS:
        entry: dict[str, Any] = {
            "id": key,
            "object": "model",
            "owned_by": "polystrata",
            "port": constants.POLYSTRATA_PORT,
        }
        ctx: Optional[int] = windows.get(key)
        if ctx is not None:
            entry["context_length"] = ctx
            entry["max_model_len"] = ctx
        models.append(entry)
    for key in sorted(constants.BRIDGE_MODEL_KEYS):
        models.append({
            "id": key,
            "object": "model",
            "owned_by": "opencode-bridge",
            "port": 0,
        })
    return models


@pytest_asyncio.fixture
async def endpoint_client() -> Any:
    """Yield an httpx async client against the real app with state stubbed."""
    from tests.conftest import _NoOpCooling, _NoOpDatabase, _NoOpSystemd

    proxy.app.state.database = _NoOpDatabase()
    proxy.app.state.systemd = _NoOpSystemd()
    proxy.app.state.cooler = _NoOpCooling()
    proxy.app.state.hardware = None
    proxy.app.state.active_priority = 3
    proxy.app.state.requests_served = 0

    transport = httpx.ASGITransport(app=proxy.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


class TestListModels:
    """/v1/models is a fixed list, not installed-unit discovery."""

    @pytest.mark.asyncio
    async def test_returns_exact_fixed_list(self, endpoint_client: Any) -> None:
        response = await endpoint_client.get("/v1/models")
        assert response.status_code == 200
        assert response.json() == {"object": "list", "data": _expected_models()}

    @pytest.mark.asyncio
    async def test_scan_models_is_never_called(
        self, endpoint_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from tests.conftest import _NoOpSystemd

        systemd = _NoOpSystemd()
        assert not hasattr(systemd, "scan_models")
        monkeypatch.setattr(proxy.app.state, "systemd", systemd)
        response = await endpoint_client.get("/v1/models")
        assert response.status_code == 200
        assert response.json() == {"object": "list", "data": _expected_models()}

    @pytest.mark.asyncio
    async def test_list_models_does_not_depend_on_systemd(
        self, endpoint_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(proxy.app.state, "systemd", None)
        response = await endpoint_client.get("/v1/models")
        assert response.status_code == 200
        assert response.json() == {"object": "list", "data": _expected_models()}

    @pytest.mark.asyncio
    async def test_polystrata_and_auto_expose_runtime_context_window(
        self, endpoint_client: Any,
    ) -> None:
        response = await endpoint_client.get("/v1/models")
        assert response.status_code == 200
        by_id = {entry["id"]: entry for entry in response.json()["data"]}
        windows = constants.RUNTIME_CONTEXT_WINDOWS
        assert windows, "expected a non-empty runtime context window table"

        auto_ctx: int = min(windows.values())
        assert isinstance(auto_ctx, int) and auto_ctx > 0
        assert by_id["auto"]["context_length"] == auto_ctx
        assert by_id["auto"]["max_model_len"] == auto_ctx

        for key in constants.ALL_MODEL_KEYS:
            ctx: int = windows[key]
            assert isinstance(ctx, int) and ctx > 0
            assert by_id[key]["context_length"] == ctx
            assert by_id[key]["max_model_len"] == ctx

    @pytest.mark.asyncio
    async def test_bridge_models_omit_context_window(
        self, endpoint_client: Any,
    ) -> None:
        response = await endpoint_client.get("/v1/models")
        assert response.status_code == 200
        by_id = {entry["id"]: entry for entry in response.json()["data"]}
        assert constants.BRIDGE_MODEL_KEYS
        for key in constants.BRIDGE_MODEL_KEYS:
            assert key in by_id
            assert "context_length" not in by_id[key]
            assert "max_model_len" not in by_id[key]

    @pytest.mark.asyncio
    async def test_context_window_tracks_runtime_context_windows_constant(
        self, endpoint_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        mixed: dict[str, int] = {
            key: 65_536 if key == "professional" else 131_072
            for key in constants.RUNTIME_CONTEXT_WINDOWS
        }
        monkeypatch.setattr(routes, "RUNTIME_CONTEXT_WINDOWS", mixed)
        response = await endpoint_client.get("/v1/models")
        assert response.status_code == 200
        by_id = {entry["id"]: entry for entry in response.json()["data"]}
        assert by_id["professional"]["context_length"] == 65_536
        assert by_id["professional"]["max_model_len"] == 65_536
        assert by_id["auto"]["context_length"] == 65_536
        assert by_id["auto"]["max_model_len"] == 65_536
        assert by_id["coder"]["context_length"] == 131_072
        assert by_id["coder"]["max_model_len"] == 131_072
