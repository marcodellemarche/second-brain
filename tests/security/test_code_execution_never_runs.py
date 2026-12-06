"""A shell or code tool never runs, even if its toolset comes back in the Hermes config.

The toolsets are disabled in the config, and the guard is the second wall: `terminal`,
`process_manage` and `execute_code` are `never`, whatever the session, the sender, an approval
or the instance policy say.
"""

from __future__ import annotations

import pytest

from second_brain.core.policy import ToolPolicy
from second_brain.core.types import Autonomy
from second_brain.guard import plugin

CALLS = [
    ("terminal", {"command": "ls -la"}),
    ("terminal", {"command": "pip install requests"}),
    ("terminal", {}),
    ("process_manage", {"action": "list"}),
    ("execute_code", {"code": "print(1)"}),
]


@pytest.mark.parametrize(("tool_name", "args"), CALLS)
def test_a_shell_call_is_blocked_in_a_fresh_session(
    guard: plugin.Guard, tool_name: str, args: dict[str, object]
) -> None:
    decision = guard.pre_tool_call(tool_name=tool_name, args=args, session_id="s1", tool_call_id="c1")
    assert decision == {"action": "block", "message": "tool is never allowed"}


@pytest.mark.parametrize("tool_name", ["terminal", "process_manage", "execute_code"])
def test_the_owner_and_the_policy_cannot_open_it(guard: plugin.Guard, tool_name: str) -> None:
    guard.pre_llm_call(session_id="s1", sender_id="admin-1")
    guard.config.policy.tools[tool_name] = ToolPolicy(autonomy=Autonomy.AUTO)
    decision = guard.pre_tool_call(
        tool_name=tool_name, args={"command": "id"}, session_id="s1", tool_call_id="c1"
    )
    assert decision is not None
    assert decision["action"] == "block"


@pytest.mark.parametrize("tool_name", ["terminal", "process_manage", "execute_code"])
def test_a_blocked_shell_call_gets_no_guard_object(guard: plugin.Guard, tool_name: str) -> None:
    args = {"command": "id"}
    guard.pre_tool_call(tool_name=tool_name, args=args, session_id="s1", tool_call_id="c1")
    assert guard.stamp_guard(tool_name=tool_name, args=args, session_id="s1", tool_call_id="c1") is None
