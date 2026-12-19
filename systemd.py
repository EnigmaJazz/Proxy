"""
systemd.py - Port resolution for Kinver Hub model services.

Resolves the TCP port for a model domain. Every domain — including unknown
names and the retired ``frontdesk`` name — resolves to the single PolyStrata
server. The proxy never starts, stops, restarts, swaps, unloads or probes a
model service: service lifecycle is owned outside the proxy.

All methods are ``async`` and designed to run under uvloop without
blocking the event loop.

Usage::

    systemd = SystemdController()
    port = await systemd.get_port("professional")

Maintainers: James Stansfield
"""
from __future__ import annotations

from constants import (
    SYSTEMD_DIR,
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

        Every domain — including unknown names and the retired ``frontdesk``
        name — resolves to the single ``POLYSTRATA_PORT``. Results are cached
        per domain after the first lookup. This method never reads a unit
        file, manages a service or calls systemctl.

        Parameters
        ----------
        domain : str
            Model domain name (e.g. ``"professional"``, ``"scholar"``).

        Returns
        -------
        int
            The resolved port number.
        """
        domain = domain.lower().strip()

        # Check cache first
        if domain in self._port_cache:
            return self._port_cache[domain]

        self._port_cache[domain] = POLYSTRATA_PORT
        logger.debug("Resolved port %d for domain '%s'", POLYSTRATA_PORT, domain)
        return POLYSTRATA_PORT
