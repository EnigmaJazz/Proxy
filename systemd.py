"""
systemd.py - Port resolution for Kinver Hub model services.

Resolves the TCP port for a model domain. Front Desk keeps its own systemd
unit file; every other domain resolves to the single PolyStrata server. The
proxy never starts, stops, restarts, swaps, unloads or probes a model service:
service lifecycle is owned outside the proxy.

All methods are ``async`` and designed to run under uvloop without
blocking the event loop.

Usage::

    systemd = SystemdController()
    port = await systemd.get_port("professional")

Maintainers: James Stansfield
"""
from __future__ import annotations

import os
import re

import aiofiles

from constants import (
    SYSTEMD_DIR,
    FRONTDESK_PORT,
    POLYSTRATA_PORT,
    get_logger,
)

logger = get_logger("proxy.systemd")


# ---------------------------------------------------------------------------
# SystemdController
# ---------------------------------------------------------------------------

class SystemdController:
    """
    Resolves model-domain ports, caching each result after its first lookup.

    Parameters
    ----------
    systemd_dir : str
        Path to the systemd unit directory (defaults to ``/etc/systemd/system/``).
    """

    def __init__(self, systemd_dir: str = SYSTEMD_DIR) -> None:
        self._systemd_dir: str = systemd_dir
        # port cache: domain_name → port_number
        self._port_cache: dict[str, int] = {}

    # ------------------------------------------------------------------
    # Port resolution
    # ------------------------------------------------------------------

    async def get_port(self, domain: str) -> int:
        """
        Resolve the TCP port for a model domain.

        Front Desk is the only domain with its own systemd unit: its port is
        parsed from that unit file and falls back to ``FRONTDESK_PORT`` when
        the file is missing or unreadable. Every other domain -- including
        unknown names -- resolves to the single ``POLYSTRATA_PORT``. Results
        are cached per domain after the first lookup. This method never
        manages a service and never calls systemctl.

        Parameters
        ----------
        domain : str
            Model domain name (e.g. ``"frontdesk"``, ``"professional"``).

        Returns
        -------
        int
            The resolved port number.
        """
        domain = domain.lower().strip()

        # Check cache first
        if domain in self._port_cache:
            return self._port_cache[domain]

        if domain != "frontdesk":
            self._port_cache[domain] = POLYSTRATA_PORT
            return POLYSTRATA_PORT

        unit_path = os.path.join(self._systemd_dir, "llama-frontdesk.service")

        try:
            async with aiofiles.open(unit_path, "r") as f:
                content = await f.read()
            match = re.search(r"--port\s+(\d+)", content)
            if match:
                port = int(match.group(1))
                self._port_cache[domain] = port
                logger.debug("Resolved port %d for domain '%s'", port, domain)
                return port
        except FileNotFoundError:
            logger.debug(
                "Unit file %s not found for domain '%s'", unit_path, domain
            )
        except (OSError, ValueError):
            logger.exception("Failed to read unit file for domain '%s'", domain)

        self._port_cache[domain] = FRONTDESK_PORT
        return FRONTDESK_PORT
