"""Image-request routing: IMAGE intent → professional with the low mode.

Image requests must never reach the opencode bridge (its model has no
vision) or be misrouted to CODE by the text-only frontdesk classifier.
The proxy forces the IMAGE intent, routes to professional, and selects the
``low`` mode from the hand-edited sampling table.
"""
from __future__ import annotations

import pytest

import constants
import profile_loader
import routes


class TestImageRouteMap:
    def test_image_routes_to_professional(self) -> None:
        """The IMAGE intent maps to the vision-capable model explicitly —
        not by the fallback."""
        assert constants.ROUTE_MAP.get("IMAGE") == "professional"
        assert "IMAGE" in constants.ROUTE_MAP


class TestImageMode:
    """The hand-edited table assigns one mode to IMAGE requests."""

    def test_image_task_maps_to_low(self) -> None:
        """Assertion changed: IMAGE no longer resolves a profile bucket row.

        The hand-edited table maps IMAGE to ``low``; ``low`` shares the
        thinking set with ``high``. There is no generated profile row and
        no thinking_budget_tokens any more.
        """
        from constants import PROJECT_ROOT

        table = profile_loader.load_model_profiles(
            PROJECT_ROOT / "config" / "model_profiles.yaml"
        )
        assert table is not None
        assert table.mode_for_task("IMAGE") == "low"
        assert table.sampling_for_mode("low")["top_p"] == 0.95


class TestRequestHasImage:
    def test_openai_image_url_part(self) -> None:
        msg = [{"role": "user", "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
        ]}]
        assert routes._request_has_image(msg) is True

    def test_anthropic_image_part(self) -> None:
        msg = [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "data": "abc"}},
        ]}]
        assert routes._request_has_image(msg) is True

    def test_inline_base64_text(self) -> None:
        msg = [{"role": "user", "content": "look at data:image/png;base64,AAAA"}]
        assert routes._request_has_image(msg) is True

    def test_no_image(self) -> None:
        msg = [{"role": "user", "content": "plain text question"}]
        assert routes._request_has_image(msg) is False

    def test_image_in_tool_result(self) -> None:
        msg = [
            {"role": "user", "content": "check the tool"},
            {"role": "tool", "content": "data:image/jpeg;base64,BBBB"},
        ]
        assert routes._request_has_image(msg) is True
