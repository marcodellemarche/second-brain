"""The todo list: one checklist on the commitments page, written through the vault."""

from __future__ import annotations

import subprocess
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from second_brain.tools.todos import AddParams, DoneParams, ListParams, Todos, parse, todo_tools
from second_brain.tools.vault import Provenance, Vault, VaultConfig

TEMPLATES = Path(__file__).resolve().parents[2] / "templates" / "vault"
PAGE = "_brain/commitments.md"
CHAT = Provenance(requested_by="owner", reason="test", source_integrity="trusted", session="s1")
TODAY = date(2026, 12, 6)


def _vault(tmp_path: Path, language: str = "en") -> Vault:
    root = tmp_path / "vault"
    for path in sorted((TEMPLATES / language).rglob("*")):
        if path.is_file():
            target = root / path.relative_to(TEMPLATES / language)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@localhost",
            "commit",
            "-qm",
            "init",
        ],
        check=True,
        capture_output=True,
    )
    return Vault(VaultConfig(root=root))


@pytest.fixture()
def vault(tmp_path: Path) -> Vault:
    return _vault(tmp_path)


def _todos(vault: Vault) -> Todos:
    def today(zone: ZoneInfo) -> date:
        assert zone.key == "Europe/Rome"
        return TODAY

    return Todos(vault, "Europe/Rome", today)


def _page(vault: Vault) -> str:
    return vault.read(PAGE)[0]


def test_the_template_page_is_an_empty_list(vault: Vault) -> None:
    assert _todos(vault).items(ListParams()) == {"page": PAGE, "items": []}


def test_an_item_is_appended_with_its_date_and_source(vault: Vault) -> None:
    todos = _todos(vault)
    result = todos.add(
        AddParams(text="Call the accountant", due="2026-12-10", source="calls/2026/x.md"), CHAT
    )
    assert result["n"] == 1
    assert result["commit"]
    assert _page(vault).endswith("- [ ] Call the accountant due:2026-12-10 [[calls/2026/x]]\n")
    assert todos.items(ListParams())["items"] == [
        {"n": 1, "text": "Call the accountant", "due": "2026-12-10", "source": "calls/2026/x"}
    ]


def test_the_page_keeps_everything_else(vault: Vault) -> None:
    before = _page(vault)
    _todos(vault).add(AddParams(text="Buy stamps"), CHAT)
    assert _page(vault) == before + "- [ ] Buy stamps\n"


def test_an_open_item_with_the_same_text_is_not_added_twice(vault: Vault) -> None:
    todos = _todos(vault)
    todos.add(AddParams(text="Buy stamps"), CHAT)
    before = _page(vault)
    assert todos.add(AddParams(text="  buy   STAMPS "), CHAT) == {"page": PAGE, "exists": 1}
    assert _page(vault) == before


def test_a_done_item_can_come_back_as_a_new_one(vault: Vault) -> None:
    todos = _todos(vault)
    todos.add(AddParams(text="Water the plants"), CHAT)
    todos.done(DoneParams(number=1), CHAT)
    assert todos.add(AddParams(text="Water the plants"), CHAT)["n"] == 2


def test_done_by_number_marks_the_item_with_today(vault: Vault) -> None:
    todos = _todos(vault)
    todos.add(AddParams(text="First"), CHAT)
    todos.add(AddParams(text="Second", due="2026-12-08"), CHAT)
    result = todos.done(DoneParams(number=2), CHAT)
    assert result["done"] == "2026-12-06"
    assert "- [x] Second due:2026-12-08 done:2026-12-06\n" in _page(vault)
    assert todos.items(ListParams())["items"] == [{"n": 1, "text": "First"}]
    assert todos.items(ListParams(include_done=True))["items"][1] == {
        "n": 2,
        "text": "Second",
        "due": "2026-12-08",
        "done": "2026-12-06",
    }


def test_done_by_text_and_numbers_stay_stable(vault: Vault) -> None:
    todos = _todos(vault)
    for text in ("One", "Two", "Three"):
        todos.add(AddParams(text=text), CHAT)
    todos.done(DoneParams(text="one"), CHAT)
    assert [item["n"] for item in todos.items(ListParams())["items"]] == [2, 3]


def test_an_item_already_done_is_not_marked_twice(vault: Vault) -> None:
    todos = _todos(vault)
    todos.add(AddParams(text="One"), CHAT)
    todos.done(DoneParams(number=1), CHAT)
    before = _page(vault)
    assert todos.done(DoneParams(number=1), CHAT)["already_done"] == "2026-12-06"
    assert _page(vault) == before


@pytest.mark.parametrize("params", [DoneParams(number=9), DoneParams(text="nothing like this")])
def test_an_unknown_item_is_not_found(vault: Vault, params: DoneParams) -> None:
    tools = {tool.spec.name: tool for tool in todo_tools(vault, "UTC")}
    result = tools["todo_done"].handler(params, CHAT)
    assert result["ok"] is False
    assert result["code"] == "not_found"


def test_items_written_by_hand_are_read() -> None:
    content = "# Todo\n\n- [ ] by hand\n- [X] closed by hand\n  - [ ] nested is not an item\n* [ ] nor this\n"
    items = parse(content)
    assert [(item.number, item.text, item.checked) for item in items] == [
        (1, "by hand", False),
        (2, "closed by hand", True),
    ]


def test_a_missing_page_is_created_on_the_first_item(vault: Vault) -> None:
    (vault.root / PAGE).unlink()
    _todos(vault).add(AddParams(text="Start again"), CHAT)
    assert _page(vault) == "---\ntype: brain\n---\n\n- [ ] Start again\n"


def test_an_italian_vault_uses_its_own_page(tmp_path: Path) -> None:
    vault = _vault(tmp_path, "it")
    _todos(vault).add(AddParams(text="Chiamare il commercialista"), CHAT)
    assert vault.read("_brain/impegni.md")[0].endswith("- [ ] Chiamare il commercialista\n")


def test_a_vault_without_the_page_has_no_list(tmp_path: Path, vault: Vault) -> None:
    schema = vault.root / "_meta/SCHEMA.md"
    schema.write_text(schema.read_text(encoding="utf-8").replace("  commitments: commitments\n", ""))
    tools = {tool.spec.name: tool for tool in todo_tools(vault, "UTC")}
    result = tools["todo_list"].handler(ListParams(), CHAT)
    assert result == {"ok": False, "code": "not_found", "message": result["message"]}


@pytest.mark.parametrize(
    "fields",
    [
        {"text": "one\n- [ ] two"},
        {"text": "   "},
        {"text": "see [[other]]"},
        {"text": "pay due:2026-01-01"},
        {"text": "x" * 301},
        {"text": "ok", "source": "../outside"},
        {"text": "ok", "source": "/etc/passwd"},
        {"text": "ok", "source": "a]] [[b"},
        {"text": "ok", "due": "next friday"},
    ],
)
def test_bad_items_are_refused(fields: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        AddParams.model_validate(fields)


@pytest.mark.parametrize("fields", [{}, {"number": 1, "text": "x"}, {"number": 0}])
def test_done_needs_exactly_one_way_to_find_the_item(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        DoneParams.model_validate(fields)


def test_the_tools_and_their_classes(vault: Vault) -> None:
    specs = {tool.spec.name: tool.spec for tool in todo_tools(vault, "UTC")}
    assert (specs["todo_list"].effect.value, specs["todo_list"].autonomy.value) == ("read", "auto")
    assert specs["todo_list"].taints_private
    for name in ("todo_add", "todo_done"):
        assert (specs[name].effect.value, specs[name].autonomy.value) == ("internal", "auto")
