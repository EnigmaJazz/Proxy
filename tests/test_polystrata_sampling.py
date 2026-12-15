"""PolyStrata hand-edited sampling table, mode precedence, and payload tests.

The table in ``config/model_profiles.yaml`` is the only source of sampling
values. These tests pin its shape, the C1 effective-mode precedence, and the
ownership split in both chat payload builders: a client-named model keeps its
own values and only absent fields are filled, on Lane B too; auto and dream
requests take the mode's sampling set.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, AsyncIterator, Optional
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
import yaml

import proxy
from constants import PROJECT_ROOT
from profile_loader import (
    SAMPLING_FIELDS,
    SamplingTable,
    default_sampling_table,
    load_model_profiles,
)
from routing import resolve_effective_mode
from tests.conftest import as_open, _NoOpCooling, _NoOpDatabase, _NoOpSystemd

OFF_ROW: dict[str, float] = {
    "temperature": 0.7,
    "top_p": 0.80,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 1.5,
    "repetition_penalty": 1.0,
}
THINKING_ROW: dict[str, float] = {
    "temperature": 1.0,
    "top_p": 0.95,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 0.0,
    "repetition_penalty": 1.0,
}
TASK_MODES: dict[str, str] = {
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
MODE_ROWS: dict[str, dict[str, float]] = {
    "off": dict(OFF_ROW),
    "low": dict(THINKING_ROW),
    "high": dict(THINKING_ROW),
}


def _table() -> SamplingTable:
    """Build the six-field table the payload tests need."""
    return SamplingTable(modes={k: dict(v) for k, v in MODE_ROWS.items()}, task_modes=dict(TASK_MODES))


def _row_text(**overrides: Any) -> str:
    """Render a mode row as inline YAML, with optional bad values."""
    row = dict(OFF_ROW)
    row.update(overrides)
    return "{" + ", ".join(f"{key}: {value}" for key, value in row.items()) + "}"


def _assert_fallback(table: Any, caplog: Any, reason: str) -> None:
    """Assert a complete S3 fallback table and one warning naming the reason."""
    assert table is not None
    assert table.modes == MODE_ROWS
    assert table.task_modes == TASK_MODES
    assert reason in caplog.text.lower()


class TestSamplingTable:
    """Loader validation, strict values, and the two lookup helpers."""

    def test_valid_table_loads(self) -> None:
        """The committed hand-edited table loads with every row intact."""
        table = load_model_profiles(PROJECT_ROOT / "config" / "model_profiles.yaml")
        assert table is not None
        assert table.sampling_for_mode("off") == OFF_ROW
        assert table.sampling_for_mode("high") == THINKING_ROW
        for task, mode in TASK_MODES.items():
            assert table.mode_for_task(task) == mode

    def test_default_table_matches_plan_s3(self) -> None:
        """The built-in fallback is complete and holds the plan S3 values."""
        table = default_sampling_table()
        assert table.modes == MODE_ROWS
        assert table.task_modes == TASK_MODES

    def test_missing_file_returns_complete_fallback(self, tmp_path: Path, caplog: Any) -> None:
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            table = load_model_profiles(tmp_path / "missing.yaml")
        _assert_fallback(table, caplog, "not found")

    def test_unreadable_file_returns_complete_fallback(
        self, tmp_path: Path, caplog: Any,
    ) -> None:
        directory = tmp_path / "a-directory"
        directory.mkdir()
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            table = load_model_profiles(directory)
        _assert_fallback(table, caplog, "unreadable")

    def test_malformed_yaml_returns_complete_fallback(self, tmp_path: Path, caplog: Any) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text("modes: [unclosed\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            table = load_model_profiles(bad)
        _assert_fallback(table, caplog, "malformed")

    def test_non_mapping_file_returns_complete_fallback(
        self, tmp_path: Path, caplog: Any,
    ) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text("- one\n- two\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            table = load_model_profiles(bad)
        _assert_fallback(table, caplog, "mapping")

    def test_missing_modes_returns_complete_fallback(self, tmp_path: Path, caplog: Any) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text("task_modes: {CHAT: off}\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            table = load_model_profiles(bad)
        _assert_fallback(table, caplog, "'modes'")

    def test_missing_task_modes_returns_complete_fallback(
        self, tmp_path: Path, caplog: Any,
    ) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text(f"modes:\n  off: {_row_text()}\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            table = load_model_profiles(bad)
        _assert_fallback(table, caplog, "'task_modes'")

    def test_mode_row_with_extra_key_falls_back(self, tmp_path: Path, caplog: Any) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text(
            f"modes:\n  off: {_row_text(seed=1)}\ntask_modes:\n  CHAT: off\n",
            encoding="utf-8",
        )
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            table = load_model_profiles(bad)
        _assert_fallback(table, caplog, "fields")

    def test_mode_row_missing_key_falls_back(self, tmp_path: Path, caplog: Any) -> None:
        row = _row_text()
        row = row.replace(", min_p: 0.0", "")
        bad = tmp_path / "bad.yaml"
        bad.write_text(
            f"modes:\n  off: {row}\ntask_modes:\n  CHAT: off\n",
            encoding="utf-8",
        )
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            table = load_model_profiles(bad)
        _assert_fallback(table, caplog, "fields")

    def test_mode_row_non_numeric_value_falls_back(self, tmp_path: Path, caplog: Any) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text(
            f"modes:\n  off: {_row_text(temperature='hot')}\ntask_modes:\n  CHAT: off\n",
            encoding="utf-8",
        )
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            table = load_model_profiles(bad)
        _assert_fallback(table, caplog, "numeric")

    @pytest.mark.parametrize("bad_literal", [".nan", ".inf", "-.inf"])
    def test_mode_row_non_finite_value_falls_back(
        self, tmp_path: Path, caplog: Any, bad_literal: str,
    ) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text(
            f"modes:\n  off: {_row_text(temperature=bad_literal)}\n"
            "task_modes:\n  CHAT: off\n",
            encoding="utf-8",
        )
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            table = load_model_profiles(bad)
        _assert_fallback(table, caplog, "finite")

    def test_task_mode_names_missing_mode_falls_back(
        self, tmp_path: Path, caplog: Any,
    ) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text(
            f"modes:\n  off: {_row_text()}\ntask_modes:\n  CHAT: missing\n",
            encoding="utf-8",
        )
        with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
            table = load_model_profiles(bad)
        _assert_fallback(table, caplog, "missing mode")

    def test_mode_for_task_case_insensitive_and_default(self, caplog: Any) -> None:
        table = _table()
        assert table.mode_for_task("chat") == "off"
        assert table.mode_for_task("CoDe") == "high"
        with caplog.at_level(logging.DEBUG, logger="proxy.profile_loader"):
            assert table.mode_for_task("UNKNOWN_TASK") == "off"
        assert "unknown task" in caplog.text.lower()

    def test_sampling_for_mode_mapping(self, caplog: Any) -> None:
        table = _table()
        for name in ("off", "none", "NONE", "", "unknown"):
            with caplog.at_level(logging.WARNING, logger="proxy.profile_loader"):
                assert table.sampling_for_mode(name) == OFF_ROW
        for name in ("low", "medium", "high", "xhigh", "XHIGH"):
            assert table.sampling_for_mode(name) == THINKING_ROW
        assert "unknown sampling mode" in caplog.text.lower()

    def test_sampling_fields_are_the_six_field_set(self) -> None:
        assert SAMPLING_FIELDS == (
            "temperature", "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty",
        )


class TestResolveEffectiveMode:
    """C1 precedence, first match wins; never raises."""

    def test_enable_thinking_false_beats_reasoning_effort(self) -> None:
        mode = resolve_effective_mode(
            "CODE",
            body={
                "chat_template_kwargs": {"enable_thinking": False},
                "reasoning_effort": "high",
            },
            headers={},
            table=_table(),
        )
        assert mode == "off"

    @pytest.mark.parametrize("name", ["off", "low", "high"])
    def test_loader_falls_back_when_a_required_row_is_missing(
        self, tmp_path: Path, name: str,
    ) -> None:
        rows = {key: dict(row) for key, row in MODE_ROWS.items() if key != name}
        path = tmp_path / "table.yaml"
        path.write_text(yaml.safe_dump({"modes": rows, "task_modes": {}}), encoding="utf-8")
        table = load_model_profiles(path)
        assert table is not None
        assert table.modes == MODE_ROWS
        assert table.task_modes == TASK_MODES

    def test_low_row_is_read(self) -> None:
        rows = {name: dict(row) for name, row in MODE_ROWS.items()}
        rows["low"]["temperature"] = 0.5
        table = SamplingTable(modes=rows, task_modes={})
        assert table.sampling_for_mode("low")["temperature"] == 0.5
        assert table.sampling_for_mode("high")["temperature"] == 1.0

    @pytest.mark.parametrize(
        ("effort", "expected"),
        [
            ("none", "off"), ("off", "off"), ("low", "low"),
            ("medium", "medium"), ("high", "high"), ("xhigh", "xhigh"),
            ("HIGH", "high"), ("minimal", "off"), ("max", "xhigh"),
        ],
    )
    def test_reasoning_effort_normalises(self, effort: str, expected: str) -> None:
        assert resolve_effective_mode(
            "CHAT", body={"reasoning_effort": effort}, headers={}, table=_table(),
        ) == expected

    def test_nested_reasoning_effort(self) -> None:
        assert resolve_effective_mode(
            "CHAT", body={"reasoning": {"effort": "xhigh"}}, headers={}, table=_table(),
        ) == "xhigh"

    def test_unknown_effort_falls_through_to_enable_thinking(self) -> None:
        mode = resolve_effective_mode(
            "CHAT",
            body={"reasoning_effort": "bogus", "chat_template_kwargs": {"enable_thinking": True}},
            headers={},
            table=_table(),
        )
        assert mode == "high"

    def test_unknown_effort_falls_through_to_task_table(self) -> None:
        assert resolve_effective_mode(
            "CODE", body={"reasoning_effort": "bogus"}, headers={}, table=_table(),
        ) == "high"

    def test_enable_thinking_true(self) -> None:
        assert resolve_effective_mode(
            "CHAT", body={"chat_template_kwargs": {"enable_thinking": True}}, headers={},
        ) == "high"

    @pytest.mark.parametrize(
        ("header", "expected"),
        [("true", "high"), ("1", "high"), ("false", "off"), ("0", "off"), ("", "high")],
    )
    def test_thinking_header(self, header: str, expected: str) -> None:
        assert resolve_effective_mode(
            "CODE", body={}, headers={"x-proxy-thinking": header}, table=_table(),
        ) == expected

    def test_image_beats_task_table(self) -> None:
        assert resolve_effective_mode(
            "CODE", body={}, headers={}, has_image=True, table=_table(),
        ) == "low"

    @pytest.mark.parametrize(
        ("task", "expected"),
        [("CHAT", "off"), ("CODE", "high"), ("DREAM", "low"), ("LANE_B", "high")],
    )
    def test_task_table_fallback(self, task: str, expected: str) -> None:
        assert resolve_effective_mode(task, body={}, headers={}, table=_table()) == expected

    def test_no_table_defaults_to_off(self) -> None:
        assert resolve_effective_mode("CODE", body={}, headers={}, table=None) == "off"


class _StreamCapture:
    """Async-generator stand-in for ``stream_llm`` that captures the payload."""

    def __init__(self) -> None:
        self.payload: Optional[dict[str, Any]] = None
        self.called = False

    async def __call__(
        self,
        *,
        endpoint: str,
        payload: dict[str, Any],
        port: int = 0,
        headers: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        self.called = True
        self.payload = payload
        yield {
            "choices": [{
                "index": 0,
                "delta": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }],
        }


def _classification(intent: str = "CHAT") -> dict[str, Any]:
    return {
        "is_valid": True,
        "intent": intent,
        "priority": 2,
        "complexity": "low",
        "project_name": "general",
        "is_factual": False,
        "tools_required": False,
    }


def _sse_events(text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    name = ""
    for line in text.splitlines():
        if line.startswith("event: "):
            name = line[len("event: "):]
        elif line.startswith("data: "):
            try:
                events.append((name, json.loads(line[len("data: "):])))
            except ValueError:
                pass
            name = ""
    return events


@pytest_asyncio.fixture
async def sampling_client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """Yield an httpx client with the real app and a populated sampling table."""
    proxy.app.state.database = _NoOpDatabase()
    proxy.app.state.systemd = _NoOpSystemd()
    proxy.app.state.cooler = _NoOpCooling()
    proxy.app.state.hardware = None
    proxy.app.state.active_priority = 3
    proxy.app.state.requests_served = 0
    proxy.app.state.sampling_table = _table()
    monkeypatch.setattr("routes.is_dream_process", AsyncMock(return_value=False))
    monkeypatch.setattr("routes._apply_coding_decision_gate", AsyncMock(return_value=None))
    transport = httpx.ASGITransport(app=proxy.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def _run_post(
    client: Any,
    capture: _StreamCapture,
    *,
    intent: str = "CHAT",
    body_extra: Optional[dict[str, Any]] = None,
    headers_extra: Optional[dict[str, str]] = None,
    dream: bool = False,
) -> httpx.Response:
    body: dict[str, Any] = {
        "model": "auto",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    body.update(body_extra or {})
    headers = {"Authorization": "Bearer agent-key", **(headers_extra or {})}
    with patch("routes.open_chat_stream", new=as_open(capture)), \
         patch("routes.classify_with_frontdesk", new=AsyncMock(return_value=_classification(intent))), \
         patch("routes.is_dream_process", new=AsyncMock(return_value=dream)):
        response = await client.post("/v1/chat/completions", json=body, headers=headers)
        await response.aread()
    return response


class TestChatPayloads:
    """App-level ownership checks for both payload builders."""

    @pytest.mark.asyncio
    async def test_chat_sends_off_mode_and_off_set(self, sampling_client: Any) -> None:
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture)
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == "off"
        for field, value in OFF_ROW.items():
            assert capture.payload[field] == value, field

    @pytest.mark.asyncio
    async def test_code_sends_high_mode_and_thinking_set(self, sampling_client: Any) -> None:
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture, intent="CODE")
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == "high"
        for field, value in THINKING_ROW.items():
            assert capture.payload[field] == value, field

    @pytest.mark.asyncio
    async def test_picture_sends_low_mode(self, sampling_client: Any) -> None:
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture, body_extra={
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "what is this?"},
                {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
            ]}],
        })
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == "low"
        assert capture.payload["top_p"] == 0.95

    @pytest.mark.asyncio
    async def test_client_named_model_keeps_temperature_and_fills_absent(
        self, sampling_client: Any,
    ) -> None:
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture, body_extra={
            "model": "professional", "temperature": 0.11,
        })
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["temperature"] == 0.11
        assert capture.payload["top_p"] == 0.80
        assert capture.payload["presence_penalty"] == 1.5

    @pytest.mark.asyncio
    async def test_auto_overrides_client_temperature(self, sampling_client: Any) -> None:
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture, body_extra={"temperature": 0.11})
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["temperature"] == 0.7

    @pytest.mark.asyncio
    async def test_unknown_named_model_keeps_client_temperature(
        self, sampling_client: Any,
    ) -> None:
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture, body_extra={
            "model": "deepseek-r1", "temperature": 0.9,
        })
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["temperature"] == 0.9

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("model", "announced"), [("professional", False), ("auto", True)])
    async def test_params_replaced_only_on_auto(
        self, sampling_client: Any, model: str, announced: bool,
    ) -> None:
        response = await _run_post(
            sampling_client, _StreamCapture(), body_extra={"model": model},
        )
        assert response.status_code == 200, response.text
        assert ("kinver.proxy.params_replaced" in response.text) is announced

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("model", "sent"), [("professional", "bogus"), ("auto", "off")])
    async def test_unknown_effort_is_forwarded_only_on_a_direct_call(
        self, sampling_client: Any, model: str, sent: str,
    ) -> None:
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture, body_extra={
            "model": model, "reasoning_effort": "bogus",
        })
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == sent

    @pytest.mark.asyncio
    async def test_lane_b_named_model_keeps_client_sampling(
        self, sampling_client: Any,
    ) -> None:
        capture = _StreamCapture()
        response = await _run_post(
            sampling_client, capture,
            body_extra={"model": "professional", "temperature": 0.11},
            headers_extra={"Authorization": "Bearer ide-key"},
        )
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == "high"
        assert capture.payload["temperature"] == 0.11
        for field, value in THINKING_ROW.items():
            if field != "temperature":
                assert capture.payload[field] == value, field

    @pytest.mark.asyncio
    async def test_lane_b_auto_takes_the_high_set(self, sampling_client: Any) -> None:
        capture = _StreamCapture()
        response = await _run_post(
            sampling_client, capture,
            body_extra={"temperature": 0.11},
            headers_extra={"Authorization": "Bearer ide-key"},
        )
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == "high"
        for field, value in THINKING_ROW.items():
            assert capture.payload[field] == value, field

    @pytest.mark.asyncio
    @pytest.mark.parametrize("dream", [False, True])
    async def test_null_max_tokens_uses_the_default(
        self, sampling_client: Any, dream: bool,
    ) -> None:
        capture = _StreamCapture()
        response = await _run_post(
            sampling_client, capture, body_extra={"max_tokens": None}, dream=dream,
        )
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["max_tokens"] == 4096

    @pytest.mark.asyncio
    async def test_dream_path_forwards_client_stop(self, sampling_client: Any) -> None:
        capture = _StreamCapture()
        response = await _run_post(
            sampling_client, capture, body_extra={"stop": ["END"]}, dream=True,
        )
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["stop"] == ["END"]

    @pytest.mark.asyncio
    async def test_dream_without_a_table_announces_no_replacement(
        self, sampling_client: Any,
    ) -> None:
        import proxy

        proxy.app.state.sampling_table = None
        capture = _StreamCapture()
        response = await _run_post(
            sampling_client, capture, body_extra={"temperature": 0.11}, dream=True,
        )
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["temperature"] == 0.11
        assert "kinver.proxy.params_replaced" not in response.text

    @pytest.mark.asyncio
    async def test_payloads_never_carry_thinking_controls(self, sampling_client: Any) -> None:
        for intent, dream in (("CHAT", False), ("CODE", False), ("CHAT", True)):
            capture = _StreamCapture()
            response = await _run_post(sampling_client, capture, intent=intent, dream=dream)
            assert response.status_code == 200, response.text
            assert capture.payload is not None
            assert "chat_template_kwargs" not in capture.payload
            assert "thinking_budget_tokens" not in capture.payload

    @pytest.mark.asyncio
    async def test_reclassifier_temperature_ignored_but_intent_kept(
        self, sampling_client: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def _reclass(
            classification: dict[str, Any], *_args: Any, **_kwargs: Any,
        ) -> dict[str, Any]:
            classification["intent"] = "CODE"
            return {
                "intent": "CODE",
                "parameters": {"temperature": 0.01, "thinking_budget_tokens": 9999},
            }

        monkeypatch.setattr("routes._reclassify_gated", _reclass)
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture)
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["temperature"] == 1.0
        assert capture.payload["reasoning_effort"] == "high"
        assert "thinking_budget_tokens" not in capture.payload
        assert "Proxy triage: classified as CODE" in response.text

    @pytest.mark.asyncio
    async def test_dream_path_sends_dream_mode_low(self, sampling_client: Any) -> None:
        capture = _StreamCapture()
        response = await _run_post(
            sampling_client, capture,
            body_extra={"messages": [{"role": "user", "content": "extract new facts"}]},
            dream=True,
        )
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == "low"
        assert capture.payload["top_p"] == 0.95
        events = _sse_events(response.text)
        replaced = [d["data"] for name, d in events if name == "kinver.proxy.params_replaced"]
        assert replaced, events
        assert replaced[0]["mode"] == "low"

    @pytest.mark.asyncio
    async def test_dream_named_model_keeps_client_sampling(self, sampling_client: Any) -> None:
        capture = _StreamCapture()
        response = await _run_post(
            sampling_client, capture,
            body_extra={
                "model": "professional",
                "temperature": 0.11,
                "top_p": 0.42,
            },
            dream=True,
        )
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["temperature"] == 0.11
        assert capture.payload["top_p"] == 0.42
        for field in ("top_k", "min_p", "presence_penalty", "repetition_penalty"):
            assert capture.payload[field] == THINKING_ROW[field], field
        assert capture.payload["reasoning_effort"] == "low"
        assert "kinver.proxy.params_replaced" not in response.text

    @pytest.mark.asyncio
    async def test_dream_auto_takes_the_full_mode_row(self, sampling_client: Any) -> None:
        capture = _StreamCapture()
        response = await _run_post(
            sampling_client, capture,
            body_extra={"temperature": 0.11, "top_p": 0.42},
            dream=True,
        )
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        for field, value in THINKING_ROW.items():
            assert capture.payload[field] == value, field
        events = _sse_events(response.text)
        replaced = [d["data"] for name, d in events if name == "kinver.proxy.params_replaced"]
        assert replaced, events
        assert replaced[0]["mode"] == "low"

    @pytest.mark.asyncio
    async def test_stop_string_passes_through(self, sampling_client: Any) -> None:
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture, body_extra={"stop": "END"})
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["stop"] == "END"

    @pytest.mark.asyncio
    async def test_stop_two_item_list_passes_through(self, sampling_client: Any) -> None:
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture, body_extra={"stop": ["a", "b"]})
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["stop"] == ["a", "b"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_stop", [["a", "b", "c", "d", "e"], 5])
    async def test_invalid_stop_returns_400_without_upstream_call(
        self, sampling_client: Any, bad_stop: Any,
    ) -> None:
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture, body_extra={"stop": bad_stop})
        assert response.status_code == 400
        assert response.json() == {
            "error": {
                "message": "stop accepts at most 4 sequences",
                "type": "invalid_request_error",
            },
        }
        assert capture.called is False

    @pytest.mark.asyncio
    async def test_no_table_still_sends_reasoning_effort(self, sampling_client: Any) -> None:
        proxy.app.state.sampling_table = None
        capture = _StreamCapture()
        response = await _run_post(sampling_client, capture)
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        assert capture.payload["reasoning_effort"] == "off"
