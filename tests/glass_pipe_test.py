"""Runtime sampling-table tests for the Glass-Pipe Followups change.

The generated profile toolchain and its drift hook were removed. One
hand-edited YAML table now supplies every sampling value. The GGUF reader
is kept for its own file-format contract; the loader suites now pin
SamplingTable instead of the deleted ModelProfileTable.
"""
from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from gguf import GGUFWriter

from profile_loader import SAMPLING_FIELDS, SamplingTable, default_sampling_table, load_model_profiles
from tools.gguf_reader import GGUFReadError, read_gguf_metadata


# ---------------------------------------------------------------------------
# GGUF reader (the file format tool is kept)
# ---------------------------------------------------------------------------
def _write_synthetic_gguf(
    path: Path,
    *,
    arch: str = "llama",
    context_length: int | None = 32768,
    file_type: int = 15,
    name: str = "Synthetic Model",
) -> None:
    """Write a minimal valid GGUF file for testing."""
    writer = GGUFWriter(path, arch=arch)
    if context_length is not None:
        writer.add_context_length(context_length)
    writer.add_file_type(file_type)
    writer.add_name(name)
    writer.write_header_to_file()
    writer.write_kv_data_to_file()
    writer.write_tensors_to_file()
    writer.close()


class TestGGUFReader:
    """Unit-level behaviour of tools/gguf_reader.py."""

    def test_read_valid_file_returns_metadata(self, tmp_path: Path) -> None:
        """A valid GGUF file yields a populated GGUFMetadata dataclass."""
        gguf_path = tmp_path / "valid.gguf"
        _write_synthetic_gguf(gguf_path, arch="qwen2", context_length=131072, file_type=17)

        meta = read_gguf_metadata(gguf_path)
        assert meta.architecture == "qwen2"
        assert meta.context_length == 131072
        assert meta.file_type == 17
        assert meta.name == "Synthetic Model"

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        """A non-existent path raises GGUFReadError naming the file."""
        missing = tmp_path / "missing.gguf"
        with pytest.raises(GGUFReadError, match="not found"):
            read_gguf_metadata(missing)

    def test_missing_architecture_raises(self, tmp_path: Path) -> None:
        """Missing general.architecture is treated as a critical error."""
        gguf_path = tmp_path / "no-arch.gguf"
        _write_synthetic_gguf(gguf_path)

        with patch("tools.gguf_reader._decode_field", side_effect=lambda _r, key: None if key == "general.architecture" else "fallback"):
            with pytest.raises(GGUFReadError, match="general.architecture"):
                read_gguf_metadata(gguf_path)

    def test_missing_context_length_raises(self, tmp_path: Path) -> None:
        """Missing <arch>.context_length is treated as a critical error."""
        gguf_path = tmp_path / "no-ctx.gguf"
        _write_synthetic_gguf(gguf_path, arch="llama", context_length=32768)

        with patch("tools.gguf_reader._decode_field") as mock_decode:
            mock_decode.side_effect = lambda _r, key: {
                "general.architecture": "llama",
                "llama.context_length": None,
                "general.file_type": 15,
                "general.name": "Synthetic Model",
            }.get(key)
            with pytest.raises(GGUFReadError, match="llama.context_length"):
                read_gguf_metadata(gguf_path)


# ---------------------------------------------------------------------------
# Hand-edited sampling table
# ---------------------------------------------------------------------------
OFF_ROW: dict[str, float] = {
    "temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0.0,
    "presence_penalty": 1.5, "repetition_penalty": 1.0,
}
THINKING_ROW: dict[str, float] = {
    "temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0,
    "presence_penalty": 0.0, "repetition_penalty": 1.0,
}


def _table() -> SamplingTable:
    """Build a SamplingTable from the six-field rows these suites need."""
    return SamplingTable(
        modes={"off": dict(OFF_ROW), "low": dict(THINKING_ROW), "high": dict(THINKING_ROW)},
        task_modes={"CHAT": "off", "CODE": "high"},
    )


class TestProfileLoader:
    """SamplingTable lookup and safe degradation.

    Assertions changed: the (intent, model) profile rows and their fallback
    tiers are gone. One mode table serves every task; a mode resolves to
    one of two six-field rows, and an unrecognised name uses the off row.
    """

    def test_sampling_field_set(self) -> None:
        assert SAMPLING_FIELDS == (
            "temperature", "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty",
        )

    def test_sampling_for_mode(self) -> None:
        table = _table()
        for name in ("off", "none", "", "anything-else"):
            assert table.sampling_for_mode(name) == OFF_ROW
        for name in ("low", "medium", "high", "xhigh"):
            assert table.sampling_for_mode(name) == THINKING_ROW

    def test_mode_for_task(self) -> None:
        table = _table()
        assert table.mode_for_task("chat") == "off"
        assert table.mode_for_task("CoDe") == "high"
        assert table.mode_for_task("not-a-task") == "off"

    def test_load_valid_file(self, tmp_path: Path) -> None:
        path = tmp_path / "table.yaml"
        path.write_text(yaml.safe_dump({
            "modes": {"off": OFF_ROW, "low": THINKING_ROW, "high": THINKING_ROW},
            "task_modes": {"CHAT": "off", "CODE": "high"},
        }, sort_keys=False), encoding="utf-8")
        table = load_model_profiles(path)
        assert table is not None
        assert table.sampling_for_mode("off") == OFF_ROW
        assert table.mode_for_task("CODE") == "high"

    def test_load_missing_file_falls_back_to_builtin(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A missing YAML degrades safely to the built-in table and logs a warning."""
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            result = load_model_profiles(tmp_path / "missing.yaml")
        assert result == default_sampling_table()
        assert "not found" in caplog.text.lower()

    def test_load_malformed_yaml_falls_back_to_builtin(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Malformed YAML degrades safely to the built-in table and logs a warning."""
        bad = tmp_path / "bad.yaml"
        bad.write_text("modes: [unclosed\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            result = load_model_profiles(bad)
        assert result == default_sampling_table()
        assert "malformed" in caplog.text.lower()

    def test_load_non_mapping_falls_back_to_builtin(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text("- one\n- two\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            assert load_model_profiles(bad) == default_sampling_table()
        assert "mapping" in caplog.text.lower()

    def test_load_bad_row_falls_back_to_builtin(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text(yaml.safe_dump({
            "modes": {"off": {"temperature": 0.7}},
            "task_modes": {"CHAT": "off"},
        }), encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            assert load_model_profiles(bad) == default_sampling_table()
        assert "fields" in caplog.text.lower()

    def test_load_unknown_task_mode_falls_back_to_builtin(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text(yaml.safe_dump({
            "modes": {"off": OFF_ROW},
            "task_modes": {"CHAT": "missing"},
        }), encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            assert load_model_profiles(bad) == default_sampling_table()
        assert "missing mode" in caplog.text.lower()


class TestProfileFallback:
    """The off row is the single fallback for unknown tasks and modes."""

    def test_unknown_task_uses_off(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """No intent/model fallback rows exist any more: one off row wins."""
        with caplog.at_level(logging.DEBUG, logger="proxy.profile_loader"):
            assert _table().mode_for_task("unknown") == "off"
        assert "unknown task" in caplog.text.lower()

    def test_unknown_mode_uses_off(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            assert _table().sampling_for_mode("bogus") == OFF_ROW
        assert "unknown sampling mode" in caplog.text.lower()
