"""Repo-context injection for the local (professional) pathway.

The professional model has no tools and no visibility of the opencode
agents' work (the session text is out of reach), so a future
conversation can't pick up the code.  The proxy captures completed
opencode tasks (summary + working-tree snapshot) and appends a compact
repo-state block (including the work files' CONTENT) to the OUTBOUND
system message (R1 carve-out, 2026-08-14).  The block reads the bridge
directory (OPENCODE_BRIDGE_DIRECTORY — the nanobot workspace).  Off by
default; opt in per request with ``X-Proxy-Repo-Context: on``.
"""
from __future__ import annotations

import shutil
import subprocess
import types
from typing import Any

import pytest

from tests.test_image_downscale import image_client  # noqa: F401  (fixture)


@pytest.fixture
def work_repo(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A real temp git repo standing in for the bridge directory (the
    nanobot workspace).  routes.OPENCODE_BRIDGE_DIRECTORY is patched to it
    so the capture/block/content reads are hermetic."""
    import routes

    repo = tmp_path / "work"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "base.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    monkeypatch.setattr(routes, "OPENCODE_BRIDGE_DIRECTORY", str(repo))
    return repo


def _govern(
    msgs: list[dict[str, Any]],
    headers: dict[str, str],
    *,
    has_tools: bool = False,
) -> Any:
    """Run routes._govern_messages with the given headers."""
    from routes import _govern_messages

    request = types.SimpleNamespace(headers=headers)
    return _govern_messages(
        request, msgs, model_key="professional", max_tokens=4096,
        has_tools=has_tools,
    )


class TestRepoContextCapture:
    """Completed opencode tasks are captured with their repo snapshot."""

    def test_capture_stores_summary_and_tree(self, work_repo: Any) -> None:
        import routes

        (work_repo / "work.py").write_text("def work(): pass\n", encoding="utf-8")
        routes._RECENT_OPENCODE_WORK.clear()
        try:
            routes._capture_opencode_work(
                ["The task is complete. ", "I created the monitor script."]
            )
            assert len(routes._RECENT_OPENCODE_WORK) == 1
            entry = routes._RECENT_OPENCODE_WORK[0]
            assert "The task is complete." in entry["summary"]
            # The working-tree snapshot reflects the agent's files (the
            # repo is the shared artifact between the two pathways).
            assert "work.py" in entry["status"]
        finally:
            routes._RECENT_OPENCODE_WORK.clear()

    def test_capture_ignores_empty_summary(self) -> None:
        import routes

        routes._RECENT_OPENCODE_WORK.clear()
        try:
            routes._capture_opencode_work(["", "  "])
            assert routes._RECENT_OPENCODE_WORK == []
        finally:
            routes._RECENT_OPENCODE_WORK.clear()

    def test_capture_bounded(self) -> None:
        import routes

        routes._RECENT_OPENCODE_WORK.clear()
        try:
            for i in range(5):
                routes._capture_opencode_work([f"task {i}"])
            assert len(routes._RECENT_OPENCODE_WORK) == routes._MAX_RECENT_WORK
        finally:
            routes._RECENT_OPENCODE_WORK.clear()


class TestRepoContextInjection:
    """The block lands in the OUTBOUND system message, appended (KV-cache
    position), only when the request opts in."""

    @pytest.mark.asyncio
    async def test_appended_when_opted_in(self, work_repo: Any) -> None:
        import routes

        routes._RECENT_OPENCODE_WORK.clear()
        try:
            routes._capture_opencode_work(["Fixed the token monitor."])
            msgs = [{"role": "system", "content": "You are helpful."},
                    {"role": "user", "content": "hi"}]
            out = await _govern(msgs, {"x-proxy-repo-context": "on"})
            # Appended after the stable system content (cache-visible
            # prefix intact), never mutating the input.
            assert out[0]["content"].startswith("You are helpful.")
            assert "Fixed the token monitor." in out[0]["content"]
            assert "[Recent OpenCode task" in out[0]["content"]
            assert "[Recent commits]" in out[0]["content"]
            assert msgs[0]["content"] == "You are helpful."  # input untouched
            assert out[1] == msgs[1]
        finally:
            routes._RECENT_OPENCODE_WORK.clear()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"x-proxy-repo-context": ""},
            {"x-proxy-repo-context": "off"},
            {"x-proxy-repo-context": "true"},
        ],
    )
    async def test_off_unless_opted_in(
        self, work_repo: Any, headers: dict[str, str],
    ) -> None:
        """Unrelated chats must not carry another project's work notes."""
        import routes

        routes._RECENT_OPENCODE_WORK.clear()
        try:
            routes._capture_opencode_work(["Some work."])
            msgs = [{"role": "system", "content": "sys"},
                    {"role": "user", "content": "hi"}]
            out = await _govern(
                msgs, {**headers, "x-proxy-date-time": "off"},
            )
            assert out[0]["content"] == "sys"
        finally:
            routes._RECENT_OPENCODE_WORK.clear()

    @pytest.mark.asyncio
    async def test_skipped_when_request_carries_tools(self, work_repo: Any) -> None:
        """A tool-calling client reads the files itself; the live block
        would change mid-loop (the agent's own writes) and force a full
        re-prefill of the conversation behind the system message."""
        import routes

        routes._RECENT_OPENCODE_WORK.clear()
        try:
            routes._capture_opencode_work(["Some work."])
            msgs = [{"role": "system", "content": "sys"},
                    {"role": "user", "content": "hi"}]
            out = await _govern(
                msgs,
                {"x-proxy-repo-context": "on", "x-proxy-date-time": "off"},
                has_tools=True,
            )
            assert out[0]["content"] == "sys"
            assert out[1] == msgs[1]
        finally:
            routes._RECENT_OPENCODE_WORK.clear()

    @pytest.mark.asyncio
    async def test_quiet_without_captured_work_still_injects_live_state(
        self, work_repo: Any,
    ) -> None:
        import routes

        routes._RECENT_OPENCODE_WORK.clear()
        try:
            msgs = [{"role": "system", "content": "sys"},
                    {"role": "user", "content": "hi"}]
            out = await _govern(msgs, {"x-proxy-repo-context": " On "})
            # No captured tasks, but the live working-tree/commit state is
            # still injected (the repo IS the shared artifact).
            assert "[Recent commits]" in out[0]["content"]
        finally:
            routes._RECENT_OPENCODE_WORK.clear()


class TestRepoContentSection:
    """The work files' CONTENT lands in the block — the local model's only
    way to read and edit them (it has no tools)."""

    def _section(self, status: str, repo: Any) -> str:
        from routes import _repo_content_section
        return _repo_content_section(status, repo=repo)

    def test_untracked_file_content_included(self, tmp_path: Any) -> None:
        f = tmp_path / "scripts"
        f.mkdir()
        (f / "monitor.py").write_text(
            "#!/usr/bin/env python3\n\ndef main() -> None:\n    print('hi')\n",
            encoding="utf-8",
        )
        out = self._section("?? scripts/monitor.py", tmp_path)
        assert "[File: scripts/monitor.py]" in out
        assert "def main() -> None:" in out
        assert "print('hi')" in out

    def test_oversized_untracked_file_skipped(self, tmp_path: Any) -> None:
        f = tmp_path / "scripts"
        f.mkdir()
        big = f / "huge.bin"
        big.write_bytes(b"\x00" * 300_000)
        out = self._section("?? scripts/huge.bin", tmp_path)
        assert out == ""

    def test_truncation_marker(self, tmp_path: Any) -> None:
        f = tmp_path / "scripts"
        f.mkdir()
        long_file = f / "long.py"
        long_file.write_text(
            "\n".join(f"line {i}" for i in range(500)), encoding="utf-8",
        )
        out = self._section("?? scripts/long.py", tmp_path)
        assert "more lines truncated" in out
        assert "line 399" in out
        assert "line 499" not in out

    def test_modified_tracked_file_diff_included(self, tmp_path: Any) -> None:
        # tmp_path is not a git repo — the diff call fails gracefully and
        # the section stays quiet for tracked modifications.
        out = self._section("M ROUTER-LOG.md", tmp_path)
        assert out == ""

    def test_nanobot_internal_state_skipped(self, tmp_path: Any) -> None:
        (tmp_path / "memory").mkdir()
        (tmp_path / "memory" / "history.jsonl").write_text("private", encoding="utf-8")
        (tmp_path / "SOUL.md").write_text("soul content", encoding="utf-8")
        out = self._section("?? memory/history.jsonl\n?? SOUL.md", tmp_path)
        assert "history.jsonl" not in out
        assert "[File: SOUL.md]" in out

    @pytest.mark.skipif(shutil.which("git") is None, reason="needs the git binary")
    def test_worktree_modified_line_with_leading_space_gets_diff(
        self, tmp_path: Any,
    ) -> None:
        # ``git status --short`` writes a worktree-only change as " M path";
        # the leading space must not swallow the status code into the path.
        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(tmp_path), *args], check=True,
                           capture_output=True)
        git("init", "-q")
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        (tmp_path / "b.py").write_text("y = 1\n", encoding="utf-8")
        git("add", ".")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        (tmp_path / "b.py").write_text("y = 2\n", encoding="utf-8")
        (tmp_path / "c.py").write_text("z = 1\n", encoding="utf-8")
        out = self._section("?? c.py\n M b.py", tmp_path)
        assert "[File: c.py]" in out
        assert "[Diff: b.py]" in out
        assert "+y = 2" in out


class TestRepoContextWire:
    """End-to-end: the OUTBOUND system message carries the repo block only
    on a plain chat request that opts in."""

    _TOOLS = [{
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
    }]

    async def _outbound_system(
        self,
        client: Any,
        *,
        tools: list[dict[str, Any]] | None,
        dream: bool = False,
        opt_in: bool = True,
    ) -> str:
        from unittest.mock import AsyncMock, patch

        from tests.conftest import as_open
        from tests.test_image_downscale import _StreamCapture

        body: dict[str, Any] = {
            "model": "auto",
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "summarise my notes"},
            ],
        }
        if tools:
            body["tools"] = tools
        headers = {"Authorization": "Bearer agent-key"}
        if opt_in:
            headers["X-Proxy-Repo-Context"] = "on"
        capture = _StreamCapture()
        with patch("routes.open_chat_stream", new=as_open(capture)), patch(
            "routes._repo_context_block", return_value="REPO-BLOCK-MARKER",
        ), patch(
            "routes.is_dream_process", new=AsyncMock(return_value=dream),
        ):
            response = await client.post(
                "/v1/chat/completions",
                json=body,
                headers=headers,
            )
            await response.aread()
        assert response.status_code == 200, response.text
        assert capture.payload is not None
        return capture.payload["messages"][0]["content"]

    @pytest.mark.asyncio
    async def test_tool_request_outbound_has_no_repo_block(
        self, image_client: Any,
    ) -> None:
        system = await self._outbound_system(image_client, tools=self._TOOLS)
        assert "REPO-BLOCK-MARKER" not in system

    @pytest.mark.asyncio
    async def test_plain_request_outbound_has_no_repo_block_by_default(
        self, image_client: Any,
    ) -> None:
        system = await self._outbound_system(
            image_client, tools=None, opt_in=False,
        )
        assert "REPO-BLOCK-MARKER" not in system

    @pytest.mark.asyncio
    async def test_opted_in_plain_request_outbound_keeps_repo_block(
        self, image_client: Any,
    ) -> None:
        system = await self._outbound_system(image_client, tools=None)
        assert "REPO-BLOCK-MARKER" in system

    @pytest.mark.asyncio
    async def test_dream_tool_request_outbound_has_no_repo_block(
        self, image_client: Any,
    ) -> None:
        """The dream/soul fast path is the nanobot tool loop that measured
        the full re-prefills; it builds its payload separately."""
        system = await self._outbound_system(
            image_client, tools=self._TOOLS, dream=True,
        )
        assert "REPO-BLOCK-MARKER" not in system

    @pytest.mark.asyncio
    async def test_dream_plain_request_outbound_keeps_repo_block(
        self, image_client: Any,
    ) -> None:
        system = await self._outbound_system(image_client, tools=None, dream=True)
        assert "REPO-BLOCK-MARKER" in system
