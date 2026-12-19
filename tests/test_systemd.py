"""Regression tests for SystemdController port resolution.

The proxy only resolves ports. It never starts, stops, restarts, swaps,
unloads or probes a model service. Every domain — including the retired
"frontdesk" name, unknown names and a missing unit directory — resolves to
the one PolyStrata port; no unit file is ever read.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

import pytest


def _real_systemd() -> tuple[Any, Any]:
    """Return (fresh systemd module, real SystemdController class).

    tests/conftest.py swaps ``systemd.SystemdController`` for ``_NoOpSystemd``
    at import time so proxy tests never touch systemctl. Re-import the module
    fresh to reach the real class under test, then restore the patched module
    so the rest of the suite is unaffected.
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


@pytest.fixture
def systemd() -> tuple[Any, Any]:
    """(fresh systemd module, real SystemdController instance, no systemctl)."""
    fresh, cls = _real_systemd()
    return fresh, cls()


class TestGetPort:
    """Port resolution only: one PolyStrata port for every domain."""

    @pytest.mark.asyncio
    async def test_every_domain_resolves_to_polystrata(
        self, systemd: tuple[Any, Any],
    ) -> None:
        fresh, ctrl = systemd
        for domain in (
            "professional", "coder", "creative", "scholar", "architect",
            "chatter", "unknown", "frontdesk",
        ):
            assert await ctrl.get_port(domain) == fresh.POLYSTRATA_PORT

    @pytest.mark.asyncio
    async def test_retired_frontdesk_name_uses_polystrata_without_unit_file(
        self, systemd: tuple[Any, Any], tmp_path: Path,
    ) -> None:
        fresh, _ = systemd
        ctrl = fresh.SystemdController(systemd_dir=str(tmp_path))
        assert not (tmp_path / "llama-frontdesk.service").exists()
        assert await ctrl.get_port("frontdesk") == fresh.POLYSTRATA_PORT

    @pytest.mark.asyncio
    async def test_unit_file_port_is_ignored(
        self, systemd: tuple[Any, Any], tmp_path: Path,
    ) -> None:
        """A unit file with a different --port must not change resolution."""
        fresh, _ = systemd
        ctrl = fresh.SystemdController(systemd_dir=str(tmp_path))
        unit = tmp_path / "llama-frontdesk.service"
        unit.write_text("ExecStart=/x --port 13111\n", encoding="utf-8")
        assert await ctrl.get_port("frontdesk") == fresh.POLYSTRATA_PORT

        unit.write_text("ExecStart=/x --port 13112\n", encoding="utf-8")
        assert await ctrl.get_port("frontdesk") == fresh.POLYSTRATA_PORT

    @pytest.mark.asyncio
    async def test_port_is_cached_after_first_lookup(
        self, systemd: tuple[Any, Any], tmp_path: Path,
    ) -> None:
        fresh, _ = systemd
        ctrl = fresh.SystemdController(systemd_dir=str(tmp_path))
        first = await ctrl.get_port("frontdesk")
        unit = tmp_path / "llama-frontdesk.service"
        unit.write_text("ExecStart=/x --port 13111\n", encoding="utf-8")
        assert await ctrl.get_port("frontdesk") == first == fresh.POLYSTRATA_PORT

    @pytest.mark.asyncio
    async def test_nonexistent_systemd_dir_still_resolves_ports(
        self, systemd: tuple[Any, Any], tmp_path: Path,
    ) -> None:
        """Every port resolves even when the systemd dir is absent."""
        fresh, _ = systemd
        missing = tmp_path / "does-not-exist"
        ctrl = fresh.SystemdController(systemd_dir=str(missing))
        assert not missing.exists()
        assert await ctrl.get_port("frontdesk") == fresh.POLYSTRATA_PORT
        assert await ctrl.get_port("professional") == fresh.POLYSTRATA_PORT
