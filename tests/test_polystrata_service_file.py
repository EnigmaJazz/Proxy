"""Regression test for the PolyStrata systemd unit template (S10, C8).

Pure file read: no port, no systemd, no service commands.
"""
from pathlib import Path

UNIT_PATH = Path(__file__).resolve().parent.parent / "polystrata.service"


def _unit_text() -> str:
    return UNIT_PATH.read_text(encoding="utf-8")


def test_polystrata_unit_binds_loopback() -> None:
    text = _unit_text()
    assert "IPAddressDeny=any" in text
    assert "IPAddressAllow=127.0.0.1" in text
    assert "--host 127.0.0.1" in text
    assert "--port 18600" in text


def test_polystrata_unit_service_settings() -> None:
    text = _unit_text()
    assert "Type=simple" in text
    assert "KillSignal=SIGTERM" in text
    assert "Conflicts=llama-professional.service" in text


def test_polystrata_unit_has_no_env_file_or_gpu_overrides() -> None:
    text = _unit_text()
    assert "EnvironmentFile" not in text
    for line in text.splitlines():
        assert not line.startswith("HSA_")
        assert not line.startswith("HIP_")


def test_polystrata_unit_execstart_direct_python() -> None:
    exec_lines = [
        line for line in _unit_text().splitlines()
        if line.startswith("ExecStart=")
    ]
    assert len(exec_lines) == 1
    line = exec_lines[0]
    assert "serve/server.py" in line
    assert "--engine strata" in line
    assert "--host 127.0.0.1" in line
    assert "--port 18600" in line
    assert ".sh" not in line
