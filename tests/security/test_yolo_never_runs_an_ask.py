"""Under yolo Hermes runs an `approve` directive without asking anyone, so the guard blocks instead.

`hermes -z` and `--yolo` set HERMES_YOLO_MODE for the whole process, and `/yolo` turns it on for
one session. A call the guard would ask the owner about must never run in either case.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from second_brain.guard import plugin
from second_brain.guard.config import GuardConfig

OWNER = "admin-1"


@pytest.fixture
def guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> plugin.Guard:
    monkeypatch.delenv(plugin.YOLO_ENV, raising=False)
    monkeypatch.delitem(sys.modules, "tools.approval", raising=False)
    hermes = tmp_path / "hermes.yaml"
    hermes.write_text("approvals:\n  mode: manual\n", encoding="utf-8")
    config = GuardConfig.model_validate(
        {
            "vault_root": "/vault",
            "guard_dir": str(tmp_path / "guard"),
            "hermes_config_path": str(hermes),
            "admin_senders": [OWNER],
        }
    )
    guard = plugin.Guard(config)
    guard.pre_llm_call(session_id="s1", sender_id=OWNER, platform="telegram", user_message="cerca")
    guard.store.mark_untrusted("s1")
    guard.store.mark_private("s1")
    return guard


def _search(guard: plugin.Guard) -> dict[str, str] | None:
    return guard.pre_tool_call(
        tool_name="web_search", args={"query": "something"}, session_id="s1", tool_call_id="c1"
    )


def _session_yolo(monkeypatch: pytest.MonkeyPatch, answer: object) -> None:
    module = types.ModuleType("tools.approval")

    def is_current_session_yolo_enabled() -> bool:
        if isinstance(answer, Exception):
            raise answer
        return bool(answer)

    module.is_current_session_yolo_enabled = is_current_session_yolo_enabled  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tools", types.ModuleType("tools"))
    monkeypatch.setitem(sys.modules, "tools.approval", module)


def test_without_yolo_the_owner_is_asked(guard: plugin.Guard) -> None:
    decision = _search(guard)
    assert decision is not None and decision["action"] == "approve"


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_a_process_under_yolo_blocks_what_would_be_asked(
    guard: plugin.Guard, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(plugin.YOLO_ENV, value)
    decision = _search(guard)
    assert decision == {"action": "block", "message": plugin.BYPASS_MESSAGE}
    rows = [json.loads(line) for line in (guard.guard_dir / plugin.AUDIT_FILE).read_text().splitlines()]
    audited = [row for row in rows if row.get("event") == "decision"][-1]
    assert audited["action"] == "block" and audited["reason"] == plugin.BYPASS_REASON


def test_a_session_with_yolo_on_blocks_what_would_be_asked(
    guard: plugin.Guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session_yolo(monkeypatch, True)
    assert _search(guard) == {"action": "block", "message": plugin.BYPASS_MESSAGE}


def test_a_session_toggle_that_cannot_be_read_counts_as_on(
    guard: plugin.Guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session_yolo(monkeypatch, RuntimeError("no session"))
    assert _search(guard) == {"action": "block", "message": plugin.BYPASS_MESSAGE}


def test_a_session_with_yolo_off_still_asks(guard: plugin.Guard, monkeypatch: pytest.MonkeyPatch) -> None:
    _session_yolo(monkeypatch, False)
    decision = _search(guard)
    assert decision is not None and decision["action"] == "approve"


def test_yolo_does_not_block_what_needs_no_approval(
    guard: plugin.Guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(plugin.YOLO_ENV, "1")
    decision = guard.pre_tool_call(tool_name="read_file", args={"path": "/vault/x.md"}, session_id="s1")
    assert decision is None


def test_a_brain_tool_blocked_under_yolo_never_gets_a_guard_object(
    guard: plugin.Guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(plugin.YOLO_ENV, "1")
    guard.tool_classes["notify"] = plugin.ToolClass(plugin.Effect.VISIBLE, plugin.Autonomy.ASK)
    decision = guard.pre_tool_call(
        tool_name="mcp__brain__notify", args={"text": "hi"}, session_id="s1", tool_call_id="c9"
    )
    assert decision == {"action": "block", "message": plugin.BYPASS_MESSAGE}
    assert (
        guard.stamp_guard(tool_name="mcp__brain__notify", args={}, session_id="s1", tool_call_id="c9") is None
    )
