"""A tool that reads a chat attachment gets only a file the owner sent in this conversation.

Hermes' cache holds every file anyone ever sent, so a model that names one from another chat, or
a colleague who wants the owner's ID card read, must not get it: the guard blocks the call and
never copies the file out of the cache.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from second_brain.guard import plugin
from second_brain.guard.config import GuardConfig

TOOLS = ("mcp__brain__read_document", "mcp__brain__archive_store")
SENT = "doc_0a1b2c3d4e5f_Lease Contract.pdf"
OTHER = "doc_ffffffffffff_Passport.pdf"


def _message(name: str) -> str:
    return f"[The user sent a document: '{name}'. The file is saved at: ~/.hermes/cache/documents/{name}]"


@pytest.fixture
def guard(tmp_path: Path) -> plugin.Guard:
    cache = tmp_path / "cache" / "documents"
    cache.mkdir(parents=True)
    for name in (SENT, OTHER):
        (cache / name).write_bytes(b"%PDF fake")
    (tmp_path / "attachments").mkdir()
    hermes = tmp_path / "hermes.yaml"
    hermes.write_text("approvals:\n  mode: manual\n", encoding="utf-8")
    config = GuardConfig.model_validate(
        {
            "vault_root": "/vault",
            "guard_dir": str(tmp_path / "guard"),
            "hermes_config_path": str(hermes),
            "attachment_inbox": str(tmp_path / "attachments"),
            "attachment_sources": [str(cache)],
            "mcp_tools": {
                "read_document": {"effect": "internal", "autonomy": "auto", "attachment": True},
                "archive_store": {"effect": "internal", "autonomy": "notify", "attachment": True},
            },
            "admin_senders": ["owner-1"],
            "members": ["colleague-1"],
        }
    )
    return plugin.Guard(config)


def _run(guard: plugin.Guard, tool: str, source: str, session: str = "s1") -> dict | None:
    args = {"source": source}
    decision = guard.pre_tool_call(tool_name=tool, args=args, session_id=session, tool_call_id="c1")
    guard.stamp_guard(tool_name=tool, args=args, session_id=session, tool_call_id="c1")
    return decision


def _staged(tmp_path: Path) -> list[str]:
    return sorted(entry.name for entry in (tmp_path / "attachments").iterdir())


@pytest.mark.parametrize("tool", TOOLS)
def test_the_file_the_owner_sent_here_is_read_and_staged(
    guard: plugin.Guard, tmp_path: Path, tool: str
) -> None:
    guard.pre_llm_call(session_id="s1", sender_id="owner-1", platform="telegram", user_message=_message(SENT))
    assert _run(guard, tool, SENT) is None
    assert _staged(tmp_path) == [SENT]


@pytest.mark.parametrize("tool", TOOLS)
def test_another_file_in_the_cache_is_blocked_and_never_staged(
    guard: plugin.Guard, tmp_path: Path, tool: str
) -> None:
    guard.pre_llm_call(session_id="s1", sender_id="owner-1", platform="telegram", user_message=_message(SENT))
    decision = _run(guard, tool, OTHER)
    assert decision is not None and decision["action"] == "block"
    assert "send the file again" in decision["message"]
    assert _staged(tmp_path) == []


def test_a_file_sent_in_another_conversation_is_blocked(guard: plugin.Guard, tmp_path: Path) -> None:
    guard.pre_llm_call(
        session_id="old", sender_id="owner-1", platform="telegram", user_message=_message(OTHER)
    )
    guard.pre_llm_call(
        session_id="s1", sender_id="owner-1", platform="telegram", user_message="read my passport"
    )
    decision = _run(guard, TOOLS[0], OTHER)
    assert decision is not None and decision["action"] == "block"
    assert _staged(tmp_path) == []


def test_a_subagent_reads_the_file_its_parent_was_sent(guard: plugin.Guard) -> None:
    guard.pre_llm_call(session_id="s1", sender_id="owner-1", platform="telegram", user_message=_message(SENT))
    guard.subagent_start(parent_session_id="s1", child_session_id="child")
    assert _run(guard, TOOLS[0], SENT, session="child") is None


def test_a_colleague_cannot_hand_a_file_to_the_tool(guard: plugin.Guard, tmp_path: Path) -> None:
    guard.pre_llm_call(
        session_id="s2", sender_id="colleague-1", platform="slack", user_message=_message(SENT)
    )
    decision = _run(guard, TOOLS[0], SENT, session="s2")
    assert decision is not None and decision["action"] == "block"
    assert _staged(tmp_path) == []


def test_a_run_with_no_owner_records_no_file(guard: plugin.Guard) -> None:
    guard.pre_llm_call(session_id="hook", user_message=_message(SENT))
    decision = _run(guard, TOOLS[0], SENT, session="hook")
    assert decision is not None and decision["action"] == "block"


def test_a_file_name_in_a_quoted_text_from_someone_else_counts_only_from_the_owner(
    guard: plugin.Guard,
) -> None:
    guard.pre_llm_call(
        session_id="s2", sender_id="stranger", platform="telegram", user_message=_message(OTHER)
    )
    assert not guard.store.knows_attachment("s2", OTHER)


@pytest.mark.parametrize(
    ("message", "name"),
    [
        ("saved at ~/.hermes/cache/documents/doc_0a1b2c3d4e5f_notes.txt.", "doc_0a1b2c3d4e5f_notes.txt"),
        ("(see /opt/data/cache/images/img_0a1b2c3d4e5f.jpg)", "img_0a1b2c3d4e5f.jpg"),
        ("`~/.hermes/cache/audio/audio_0a1b2c3d4e5f.ogg`", "audio_0a1b2c3d4e5f.ogg"),
        (_message(SENT), SENT),
        (
            "It is saved at: ~/.hermes/cache/documents/"
            "doc_ffb4ddcd80e7_Contratto Renda Porto Assinado Anexo.pdf. "
            "Its text is not inlined here (it's a binary format such as PDF or DOCX).",
            "doc_ffb4ddcd80e7_Contratto Renda Porto Assinado Anexo.pdf",
        ),
        (
            "It is saved at: ~/.hermes/cache/documents/doc_47fadb546c3c_gNB Operations (1).docx. Its text",
            "doc_47fadb546c3c_gNB Operations (1).docx",
        ),
        (
            "[If you need a closer look, use vision_analyze with image_url: "
            "/opt/data/cache/images/img_f516750c2981.jpg ~]",
            "img_f516750c2981.jpg",
        ),
    ],
)
def test_the_saved_name_is_read_from_what_hermes_says(message: str, name: str) -> None:
    assert name in plugin._saved_attachments(message)


def test_the_saved_name_never_takes_the_rest_of_the_sentence() -> None:
    names = plugin._saved_attachments(_message(SENT) + " Its text is not inlined here.")
    assert names == {SENT}


def test_a_path_with_a_folder_never_becomes_a_name() -> None:
    assert plugin._saved_attachments("~/.hermes/cache/documents/../state.db") == set()
