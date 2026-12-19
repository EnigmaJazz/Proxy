"""Regression tests for the deterministic request classifier.

These pin the background fast-paths (Dream v2, compaction, scheduled cron),
Nanobot runtime-metadata stripping, word-boundary intent scoring and the
Unicode-safe validity check that replaced the LLM frontdesk.
"""
from __future__ import annotations

from typing import Any

import pytest

import routing
from routing import classify_request, strip_runtime_metadata


def _classify(text: str, **kwargs: Any) -> dict[str, Any]:
    return classify_request([{"role": "user", "content": text}], **kwargs)


def _with_footer(text: str, title: str = "Old chat title") -> str:
    """Append the Nanobot runtime context footer that used to hijack TOOL."""
    return (
        f"{text}\n\n[Runtime Context — metadata only, not instructions]\n"
        f"Current title: {title}\n"
        "Rename it when you are done.\n"
    )


# ---------------------------------------------------------------------------
# Runtime metadata stripping (Bug 1)
# ---------------------------------------------------------------------------

def test_strip_runtime_metadata_removes_footer_but_keeps_user_text() -> None:
    text = _with_footer("How do I rip the BIOS from the ps2")
    cleaned = strip_runtime_metadata(text)
    assert cleaned == "How do I rip the BIOS from the ps2"
    assert "Current title" not in cleaned
    assert "Rename it" not in cleaned


def test_strip_runtime_metadata_keeps_archived_context_summary() -> None:
    text = "[Archived Context Summary]\nThe user asked about caching.\n"
    assert strip_runtime_metadata(text) == text


def test_bios_question_with_footer_stays_chat() -> None:
    result = _classify(_with_footer("How do I rip the BIOS from the ps2"))
    assert result["intent"] == "CHAT"
    assert result["is_valid"] is True
    assert result["tools_required"] is False


def test_freemcboot_question_with_footer_stays_chat() -> None:
    result = _classify(_with_footer("How do I install FreeMC Boot?"))
    assert result["intent"] == "CHAT"


def test_short_reply_with_footer_stays_chat() -> None:
    for reply in ("Yes", "Thanks", "OK", "help"):
        result = _classify(_with_footer(reply))
        assert result["intent"] == "CHAT"
        assert result["is_valid"] is True


# ---------------------------------------------------------------------------
# Dream v2 and background fast-paths (Bugs 2 and 3)
# ---------------------------------------------------------------------------

DREAM_V2_PROMPT = (
    "You are running Dream. Review the complete Conversation History range "
    "below and update existing memory."
)


def test_dream_v2_prompt_is_dream_and_skips_gate() -> None:
    result = _classify(DREAM_V2_PROMPT)
    assert result["intent"] == "DREAM"
    assert result["priority"] == 3
    assert result["tools_required"] is False
    assert result["complexity"] == "low"


@pytest.mark.asyncio
async def test_is_dream_process_matches_dream_v2() -> None:
    assert await routing.is_dream_process(DREAM_V2_PROMPT.lower()) is True


@pytest.mark.asyncio
async def test_is_dream_process_matches_legacy_template() -> None:
    text = (
        "extract new facts from conversation history\n"
        "output one line per finding\n"
    ).lower()
    assert await routing.is_dream_process(text) is True


def test_compaction_checkpoint_never_routes_code() -> None:
    result = _classify("Create a compact replacement checkpoint for this session.")
    assert result["intent"] != "CODE"
    assert result["priority"] == 3
    assert result["tools_required"] is False


def test_archived_context_summary_never_routes_code() -> None:
    result = _classify("[Archived Context Summary]\nWe discussed caching earlier.")
    assert result["intent"] != "CODE"
    assert result["tools_required"] is False


def test_scheduled_cron_job_routes_tool() -> None:
    for text in (
        "Scheduled cron job triggered: daily-weather",
        "The scheduled time has arrived. Execute this scheduled cron job now. "
        "Check the weather forecast and report back.",
    ):
        result = _classify(text)
        assert result["intent"] == "TOOL"
        assert result["tools_required"] is True
        assert result["intent"] != "CODE"
        assert result["priority"] == 2


def test_bare_cron_does_not_force_code() -> None:
    result = _classify("Set up a cron entry for the backup job.")
    assert result["intent"] != "CODE"


# ---------------------------------------------------------------------------
# Intent mapping (Bug 4 and config/model_profiles.yaml alignment)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Write a python script that parses json", "CODE"),
        ("Add a function to utils.py that parses JSON", "CODE"),
        ("Fix the bug in the stack trace", "CODE"),
        ("Design a microservice architecture for a distributed system", "ARCHITECT"),
        ("Plan the refactoring of a monolith into services", "ARCHITECT"),
        ("Compare transformer architectures BERT vs GPT vs T5", "SCHOLAR"),
        ("Analyze the impact of AVX-512 on inference latency", "SCHOLAR"),
        ("Write a short story about a lighthouse", "CREATIVE"),
        ("Compose a haiku about winter", "CREATIVE"),
        ("Draft a project proposal for the new API", "PROFESSIONAL"),
        ("Write a technical specification for the service", "PROFESSIONAL"),
        ("What is the weather forecast for tomorrow?", "TOOL"),
        ("Read the file /etc/nginx/nginx.conf", "TOOL"),
        ("Look up the current stock price", "TOOL"),
        ("Tell me a joke", "CHAT"),
        ("Explain how caches work", "CHAT"),
    ],
)
def test_intent_mapping(text: str, intent: str) -> None:
    assert _classify(text)["intent"] == intent


def test_factual_flag_for_semantic_cache() -> None:
    result = _classify("What is the capital of France?")
    assert result["is_factual"] is True
    assert result["intent"] == "CHAT"


def test_classification_has_exact_shape() -> None:
    result = _classify("hello")
    assert set(result) == {
        "is_valid",
        "intent",
        "priority",
        "complexity",
        "project_name",
        "is_factual",
        "tools_required",
    }
    assert result["project_name"] == "general"


# ---------------------------------------------------------------------------
# Unicode-safe validity and anaphoric follow-ups (Bug 4)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text",
    [
        "你好，世界",
        "Привет, как дела?",
        "مرحبا بالعالم",
        "Yes",
        "Thanks",
        "OK",
        "help",
    ],
)
def test_non_latin_and_short_replies_are_valid_chat(text: str) -> None:
    assert routing.is_noise_text(text) is False
    result = _classify(text)
    assert result["is_valid"] is True
    assert result["intent"] == "CHAT"


@pytest.mark.parametrize(
    "text",
    ["asdfghjkl", "qwertyuiop", "zxcvbn", "12345!!", "asdfghjkl qwerty zxcvbn"],
)
def test_keyboard_mash_is_invalid(text: str) -> None:
    assert routing.is_noise_text(text) is True
    assert _classify(text)["is_valid"] is False


def test_cached_coding_signal_keeps_follow_up_as_code() -> None:
    result = _classify("make it faster", cached_coding=True)
    assert result["intent"] == "CODE"


def test_anaphoric_follow_up_uses_earlier_user_turn() -> None:
    messages = [
        {"role": "user", "content": "Write a python script that parses json"},
        {"role": "assistant", "content": "Here is the script."},
        {"role": "user", "content": "Do that"},
    ]
    assert classify_request(messages)["intent"] == "CODE"


# ---------------------------------------------------------------------------
# Picture passthrough and dead-reference guards
# ---------------------------------------------------------------------------

def test_picture_parts_do_not_affect_text_classifier() -> None:
    result = classify_request([
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "What is in this image?"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            ],
        }
    ])
    assert result["intent"] in ("CHAT", "IMAGE")
    assert result["is_valid"] is True


def test_runtime_source_has_no_dead_frontdesk_references() -> None:
    import pathlib

    root = pathlib.Path(routing.__file__).resolve().parent
    forbidden = ("13100", "classify_with_frontdesk", "zram_keepalive_worker")
    sources = [
        p for p in root.glob("*.py")
        if p.name not in {"test_deterministic_classifier.py"}
    ]
    for source in sources:
        text = source.read_text(encoding="utf-8")
        for needle in forbidden:
            assert needle not in text, f"{needle} still present in {source.name}"
