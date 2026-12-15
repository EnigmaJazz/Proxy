"""Regression tests for the PolyStrata-backed proxy-internal agents (S7/C3).

The coding gate and the reclassifier must use /v1/chat/completions through
``llm.call_llm``, never the legacy ``/completion`` endpoint.  Both are
best-effort: a missed 15 s deadline returns safe defaults, and a caller
cancellation must propagate.  Every test patches ``llm.call_llm`` — no test
contacts a real port.
"""
from __future__ import annotations

import asyncio
import inspect
import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from profile_loader import SamplingTable, default_sampling_table
from routing import evaluate_coding_task, reclassify_with_professional

POLYSTRATA_PORT_EXPECTED = 18600

DEFAULTS: dict[str, Any] = {
    "difficulty": "medium",
    "recommendation": "local",
    "reason": "",
}

OFF_SAMPLING: dict[str, float] = {
    "temperature": 0.7,
    "top_p": 0.80,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 1.5,
    "repetition_penalty": 1.0,
}


def _distinct_off_table() -> SamplingTable:
    """Startup table whose off row differs from the built-in plan S3 row."""
    base = default_sampling_table()
    modes = {name: dict(row) for name, row in base.modes.items()}
    modes["off"] = {
        "temperature": 0.44,
        "top_p": 0.55,
        "top_k": 11,
        "min_p": 0.12,
        "presence_penalty": 1.23,
        "repetition_penalty": 1.34,
    }
    return SamplingTable(modes=modes, task_modes=dict(base.task_modes))


def _reply(text: str) -> dict[str, Any]:
    """Wrap a raw model answer in the ``call_llm`` response shape."""
    return {"choices": [{"message": {"content": text}}]}


def _json_reply(answer: dict[str, Any]) -> dict[str, Any]:
    return _reply(json.dumps(answer))


class TestCodingGateChatCompletions:
    @pytest.mark.asyncio
    async def test_evaluate_coding_task_calls_call_llm(self) -> None:
        """The gate uses the professional chat endpoint, PolyStrata's port,
        one user message and the off-mode sampling shape."""
        answer = {
            "difficulty": "low",
            "recommendation": "local",
            "reason": "one file",
        }
        with patch(
            "llm.call_llm", new=AsyncMock(return_value=_json_reply(answer)),
        ) as mock_call:
            result = await evaluate_coding_task("fix a typo in utils.py")

        assert result == answer
        mock_call.assert_awaited_once()
        args = mock_call.await_args.args
        assert args[0] == "professional"
        body = args[1]
        assert mock_call.await_args.kwargs["port"] == POLYSTRATA_PORT_EXPECTED
        assert body["max_tokens"] == 256
        assert body["reasoning_effort"] == "off"
        assert len(body["messages"]) == 1
        assert body["messages"][0]["role"] == "user"

    @pytest.mark.asyncio
    async def test_sends_off_sampling_and_json_response_format(self) -> None:
        """The gate body carries all six off-mode sampling fields plus the
        json_object response format; best-effort handling is unchanged."""
        with patch(
            "llm.call_llm", new=AsyncMock(return_value=_json_reply(DEFAULTS)),
        ) as mock_call:
            await evaluate_coding_task("fix a typo in utils.py")

        body = mock_call.await_args.args[1]
        for field, value in OFF_SAMPLING.items():
            assert body[field] == value, field
        assert body["reasoning_effort"] == "off"
        assert body["response_format"] == {"type": "json_object"}

    @pytest.mark.asyncio
    async def test_uses_passed_table_off_row(self) -> None:
        """The gate body carries the startup table's off row verbatim."""
        table = _distinct_off_table()
        with patch(
            "llm.call_llm", new=AsyncMock(return_value=_json_reply(DEFAULTS)),
        ) as mock_call:
            await evaluate_coding_task(
                "fix a typo in utils.py", sampling_table=table,
            )

        body = mock_call.await_args.args[1]
        for field, value in table.sampling_for_mode("off").items():
            assert body[field] == value, field
        assert body["reasoning_effort"] == "off"

    @pytest.mark.asyncio
    async def test_no_table_uses_builtin_off_row(self) -> None:
        """Without a passed table the built-in plan S3 off row applies."""
        builtin = default_sampling_table().sampling_for_mode("off")
        with patch(
            "llm.call_llm", new=AsyncMock(return_value=_json_reply(DEFAULTS)),
        ) as mock_call:
            await evaluate_coding_task("fix a typo in utils.py")

        body = mock_call.await_args.args[1]
        for field, value in builtin.items():
            assert body[field] == value, field

    @pytest.mark.asyncio
    async def test_timeout_returns_defaults(self) -> None:
        """A deadline hit returns the three safe defaults.  The fake call
        raises immediately, so no real 15 second wait occurs."""
        with patch(
            "llm.call_llm", new=AsyncMock(side_effect=TimeoutError("busy")),
        ) as mock_call:
            result = await evaluate_coding_task("write a small script")

        assert result == DEFAULTS
        mock_call.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_timeout_still_runs_complexity_escalation(self) -> None:
        """The fallback answer still passes through the deterministic
        complexity escalation after a timeout."""
        with patch(
            "llm.call_llm", new=AsyncMock(side_effect=TimeoutError("busy")),
        ):
            result = await evaluate_coding_task("refactor across 12 files")

        assert result == {
            "difficulty": "medium",
            "recommendation": "opencode",
            "reason": "Task shows multi-file or complex signals.",
        }

    @pytest.mark.asyncio
    async def test_caller_cancellation_propagates(self) -> None:
        """A caller cancellation is a BaseException: it must not be turned
        into defaults by the best-effort handler."""
        with patch(
            "llm.call_llm",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ):
            with pytest.raises(asyncio.CancelledError):
                await evaluate_coding_task("write a small script")

    @pytest.mark.asyncio
    async def test_upstream_unavailable_returns_defaults(self) -> None:
        """A transport failure is a best-effort failure, not a cancellation."""
        from llm import UpstreamUnavailableError

        with patch(
            "llm.call_llm",
            new=AsyncMock(side_effect=UpstreamUnavailableError("down")),
        ):
            assert await evaluate_coding_task("write a small script") == DEFAULTS


class TestReclassifierChatCompletions:
    @pytest.mark.asyncio
    async def test_reclassify_uses_polystrata_port(self) -> None:
        """The reclassifier uses ``/chat/completions`` on port 18600 and
        keeps its intent, priority and complexity clamping."""
        answer = {
            "intent": "code",
            "priority": 1,
            "complexity": "high",
            "parameters": {
                "temperature": 0.01,
                "top_p": 0.5,
                "thinking_budget_tokens": 4096,
            },
        }
        with patch(
            "llm.call_llm", new=AsyncMock(return_value=_json_reply(answer)),
        ) as mock_call:
            result = await reclassify_with_professional("refactor the module")

        mock_call.assert_awaited_once()
        args = mock_call.await_args.args
        assert args[0] == "professional"
        body = args[1]
        assert mock_call.await_args.kwargs["port"] == POLYSTRATA_PORT_EXPECTED
        assert mock_call.await_args.kwargs["port"] != 13109
        assert body["max_tokens"] == 256
        assert body["reasoning_effort"] == "off"
        assert len(body["messages"]) == 1
        assert body["messages"][0]["role"] == "user"
        assert "refactor the module" in body["messages"][0]["content"]
        assert result["intent"] == "CODE"
        assert result["priority"] == 1
        assert result["complexity"] == "high"
        assert result["parameters"]["temperature"] == 0.01
        assert result["parameters"]["top_p"] == 0.5
        assert result["parameters"]["thinking_budget_tokens"] == 4096

    @pytest.mark.asyncio
    async def test_sends_off_sampling_without_response_format(self) -> None:
        """The reclassifier keeps its prompt contract: all six off-mode
        sampling fields, no json_object response format."""
        with patch(
            "llm.call_llm", new=AsyncMock(return_value=_json_reply({})),
        ) as mock_call:
            await reclassify_with_professional("hello")

        body = mock_call.await_args.args[1]
        for field, value in OFF_SAMPLING.items():
            assert body[field] == value, field
        assert body["reasoning_effort"] == "off"
        assert "response_format" not in body

    @pytest.mark.asyncio
    async def test_uses_passed_table_off_row(self) -> None:
        """The reclassifier body carries the startup table's off row."""
        table = _distinct_off_table()
        with patch(
            "llm.call_llm", new=AsyncMock(return_value=_json_reply({})),
        ) as mock_call:
            await reclassify_with_professional(
                "hello", sampling_table=table,
            )

        body = mock_call.await_args.args[1]
        for field, value in table.sampling_for_mode("off").items():
            assert body[field] == value, field
        assert body["reasoning_effort"] == "off"
        assert "response_format" not in body

    @pytest.mark.asyncio
    async def test_no_table_uses_builtin_off_row(self) -> None:
        """Without a passed table the reclassifier uses the built-in row."""
        builtin = default_sampling_table().sampling_for_mode("off")
        with patch(
            "llm.call_llm", new=AsyncMock(return_value=_json_reply({})),
        ) as mock_call:
            await reclassify_with_professional("hello")

        body = mock_call.await_args.args[1]
        for field, value in builtin.items():
            assert body[field] == value, field

    @pytest.mark.asyncio
    async def test_no_legacy_port_in_source(self) -> None:
        """The retired professional port must not remain in the function."""
        assert "13109" not in inspect.getsource(reclassify_with_professional)

    @pytest.mark.asyncio
    async def test_timeout_returns_empty_defaults(self) -> None:
        """A missed deadline leaves the frontdesk classification in place."""
        with patch(
            "llm.call_llm", new=AsyncMock(side_effect=TimeoutError("busy")),
        ):
            assert await reclassify_with_professional("hello") == {}

    @pytest.mark.parametrize("status", [429, 503])
    @pytest.mark.asyncio
    async def test_busy_upstream_returns_empty_defaults(self, status: int) -> None:
        """A busy upstream (429 and 503) returns empty defaults, so the frontdesk classification stands."""
        from llm import UpstreamHTTPError

        with patch(
            "llm.call_llm",
            new=AsyncMock(side_effect=UpstreamHTTPError(status, "busy", retry_after=1)),
        ) as mock_call:
            assert await reclassify_with_professional("hello") == {}

        mock_call.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_caller_cancellation_propagates(self) -> None:
        """A caller cancellation must not be swallowed by the reclassifier."""
        with patch(
            "llm.call_llm",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ):
            with pytest.raises(asyncio.CancelledError):
                await reclassify_with_professional("hello")
