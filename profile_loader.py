"""Runtime loader for the hand-edited PolyStrata sampling table.

Reads ``config/model_profiles.yaml`` once at proxy startup and exposes one
mode lookup per task type. A missing, unreadable, malformed or invalid file
falls back to a complete built-in table so a bad config commit cannot brick
the proxy.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from constants import get_logger

logger = get_logger("proxy.profile_loader")

# The exact key set of a mode row. No other sampling key is accepted.
SAMPLING_FIELDS: tuple[str, ...] = (
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "presence_penalty",
    "repetition_penalty",
)

# The built-in S3 table, used when config/model_profiles.yaml is unusable.
DEFAULT_MODE_ROWS: dict[str, dict[str, float]] = {
    "off": {
        "temperature": 0.7,
        "top_p": 0.80,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 1.5,
        "repetition_penalty": 1.0,
    },
    "low": {
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 0.0,
        "repetition_penalty": 1.0,
    },
    "high": {
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 0.0,
        "repetition_penalty": 1.0,
    },
}
DEFAULT_TASK_MODES: dict[str, str] = {
    "CHAT": "off",
    "TOOL": "low",
    "CODE": "high",
    "IMAGE": "low",
    "PROFESSIONAL": "low",
    "SCHOLAR": "high",
    "CREATIVE": "off",
    "ARCHITECT": "high",
    "DREAM": "low",
    "RECLASSIFIER": "off",
    "CODING_GATE": "off",
    "LANE_B": "high",
}


@dataclass(frozen=True)
class SamplingTable:
    """The one hand-edited table: mode rows and the task → mode mapping."""

    modes: dict[str, dict[str, float]]
    task_modes: dict[str, str]

    def sampling_for_mode(self, mode: str) -> dict[str, float]:
        """Return the six-field row for *mode*, case-insensitively.

        ``off``, ``none`` and empty use the off row. ``low`` uses the low row.
        ``medium``, ``high`` and ``xhigh`` use the high row.
        An unknown value uses the off row and logs one warning.
        """
        name = (mode or "").lower()
        if name in ("off", "none", ""):
            key = "off"
        elif name == "low":
            key = "low"
        elif name in ("medium", "high", "xhigh"):
            key = "high"
        else:
            logger.warning("Unknown sampling mode '%s' — using off row", mode)
            key = "off"
        return self.modes.get(key, self.modes.get("off", {}))

    def mode_for_task(self, task: str) -> str:
        """Return the mode for *task*, case-insensitively, defaulting to off."""
        name = (task or "").upper()
        mode = self.task_modes.get(name)
        if mode is None:
            logger.debug("Unknown task '%s' — using off mode", task)
            return "off"
        return mode


def default_sampling_table() -> SamplingTable:
    """Build a complete built-in table with the plan S3 values."""
    return SamplingTable(
        modes={name: dict(row) for name, row in DEFAULT_MODE_ROWS.items()},
        task_modes=dict(DEFAULT_TASK_MODES),
    )


def _is_finite(value: Any) -> bool:
    """Return whether a validated numeric row value is finite."""
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _mode_name(value: Any) -> str:
    """PyYAML 1.1 reads a bare ``off``/``on`` as a boolean; restore the name."""
    if value is False:
        return "off"
    if value is True:
        return "on"
    return str(value)


def load_model_profiles(yaml_path: Path) -> SamplingTable:
    """Load ``config/model_profiles.yaml`` at startup.

    Returns the built-in S3 table on a missing or unreadable file, malformed
    or non-mapping YAML, a missing ``modes``/``task_modes`` mapping, a mode row
    whose keys are not exactly ``SAMPLING_FIELDS`` (int/float values only, all
    finite), a missing ``off``, ``low`` or ``high`` row, or a task that names a
    missing mode. Each rejection logs one warning naming the reason; the
    loader never raises.
    """
    try:
        with yaml_path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except FileNotFoundError:
        logger.warning("Sampling table not found at %s — falling back", yaml_path)
        return default_sampling_table()
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Sampling table unreadable at %s: %s — falling back", yaml_path, exc)
        return default_sampling_table()
    except yaml.YAMLError as exc:
        logger.warning("Malformed sampling table YAML at %s: %s — falling back", yaml_path, exc)
        return default_sampling_table()

    if not isinstance(data, dict):
        logger.warning("Sampling table YAML has no top-level mapping — falling back")
        return default_sampling_table()

    raw_modes = data.get("modes")
    if not isinstance(raw_modes, dict):
        logger.warning("Sampling table missing 'modes' mapping — falling back")
        return default_sampling_table()

    raw_tasks = data.get("task_modes")
    if not isinstance(raw_tasks, dict):
        logger.warning("Sampling table missing 'task_modes' mapping — falling back")
        return default_sampling_table()

    modes: dict[str, dict[str, float]] = {}
    for raw_name, row in raw_modes.items():
        name = _mode_name(raw_name)
        if not isinstance(row, dict) or set(row) != set(SAMPLING_FIELDS):
            logger.warning("Sampling mode '%s' has invalid fields — falling back", name)
            return default_sampling_table()
        if any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            for value in row.values()
        ):
            logger.warning("Sampling mode '%s' has a non-numeric value — falling back", name)
            return default_sampling_table()
        if any(not _is_finite(value) for value in row.values()):
            logger.warning("Sampling mode '%s' has a non-finite value — falling back", name)
            return default_sampling_table()
        modes[name] = {str(key): value for key, value in row.items()}

    task_modes: dict[str, str] = {}
    for raw_task, raw_mode in raw_tasks.items():
        task = _mode_name(raw_task).upper()
        mode = _mode_name(raw_mode)
        if mode not in modes:
            logger.warning("Task '%s' names missing mode '%s' — falling back", task, mode)
            return default_sampling_table()
        task_modes[task] = mode

    missing = [name for name in ("off", "low", "high") if name not in modes]
    if missing:
        logger.warning("Sampling table has no row for %s — falling back", missing)
        return default_sampling_table()

    return SamplingTable(modes=modes, task_modes=task_modes)
