"""Regression tests for SystemdController port resolution.

The proxy only resolves ports. It never starts, stops, restarts, swaps,
unloads or probes a model service. These tests cover the port rule: every
large-model domain resolves to the one PolyStrata port; Front Desk parses
its own unit file and falls back to the fixed FRONTDESK_PORT.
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
    """Port resolution only: one PolyStrata port, Front Desk from its unit."""

    @pytest.mark.asyncio
    async def test_large_model_domains_resolve_to_polystrata(
        self, systemd: tuple[Any, Any],
    ) -> None:
        fresh, ctrl = systemd
        for domain in (
            "professional", "coder", "creative", "scholar", "architect",
            "chatter", "unknown",
        ):
            assert await ctrl.get_port(domain) == fresh.POLYSTRATA_PORT

    @pytest.mark.asyncio
    async def test_frontdesk_falls_back_without_unit_file(
        self, systemd: tuple[Any, Any], tmp_path: Path,
    ) -> None:
        fresh, _ = systemd
        ctrl = fresh.SystemdController(systemd_dir=str(tmp_path))
        assert await ctrl.get_port("frontdesk") == fresh.FRONTDESK_PORT

    @pytest.mark.asyncio
    async def test_frontdesk_unit_port_is_parsed_and_cached(
        self, systemd: tuple[Any, Any], tmp_path: Path,
    ) -> None:
        fresh, _ = systemd
        ctrl = fresh.SystemdController(systemd_dir=str(tmp_path))
        unit = tmp_path / "llama-frontdesk.service"
        unit.write_text("ExecStart=/x --port 13111\n", encoding="utf-8")
        assert await ctrl.get_port("frontdesk") == 13111

        unit.write_text("ExecStart=/x --port 13112\n", encoding="utf-8")
        assert await ctrl.get_port("frontdesk") == 13111
