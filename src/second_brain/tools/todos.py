"""The owner's todo list: one checklist on the `commitments` page of `_brain`, one item per line.

    - [ ] Call the accountant due:2026-12-10 [[calls/2026/call-2026-12-01 10.00.00 - taxes]]
    - [x] Renew the passport done:2026-12-06

`due:` and the `[[source]]` link are optional, `done:` is added when the item is closed. Items are
numbered by their position among the checklist lines of the page, done ones included, so closing an
item never renumbers the others. Every other line of the page is left as it is.

Every change goes through `Vault.write`: one undoable commit, scanned for secrets.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator, model_validator

from second_brain.core.schema import SchemaError, load_schema
from second_brain.core.types import Autonomy, Effect, ToolSpec
from second_brain.tools.registry import Tool
from second_brain.tools.vault import Provenance, Vault, VaultError

PAGE = "commitments"
MAX_TEXT = 300
_ITEM = re.compile(
    r"^- \[(?P<mark>[ xX])\] (?P<text>.*?)"
    r"(?: due:(?P<due>\d{4}-\d{2}-\d{2}))?"
    r"(?: \[\[(?P<source>[^\[\]]+)\]\])?"
    r"(?: done:(?P<done>\d{4}-\d{2}-\d{2}))?\s*$"
)
_SPACES = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class Item:
    number: int
    line: int
    text: str
    due: str | None
    source: str | None
    done: str | None
    checked: bool

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"n": self.number, "text": self.text}
        for key in ("due", "source", "done"):
            if getattr(self, key) is not None:
                result[key] = getattr(self, key)
        return result


def parse(content: str) -> list[Item]:
    items: list[Item] = []
    for index, line in enumerate(content.splitlines()):
        match = _ITEM.match(line)
        if match is None:
            continue
        items.append(
            Item(
                number=len(items) + 1,
                line=index,
                text=match["text"].strip(),
                due=match["due"],
                source=match["source"],
                done=match["done"],
                checked=match["mark"] != " ",
            )
        )
    return items


def _same(a: str, b: str) -> bool:
    return _SPACES.sub(" ", a).strip().casefold() == _SPACES.sub(" ", b).strip().casefold()


class ListParams(BaseModel):
    include_done: bool = Field(default=False, description="Also return the items already done.")


class AddParams(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT, description="What to do, one line.")
    due: date | None = Field(default=None, description="Due date, YYYY-MM-DD, only when one was said.")
    source: str | None = Field(
        default=None, description="Vault-relative path of the note the item comes from, without `.md`."
    )

    @field_validator("text")
    @classmethod
    def _one_line(cls, value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("text must be one line")
        text = _SPACES.sub(" ", value).strip()
        if not text:
            raise ValueError("text must not be empty")
        if "[[" in text or "]]" in text or re.search(r"\b(due|done):", text):
            raise ValueError("text must not hold a link, `due:` or `done:`")
        return text

    @field_validator("source")
    @classmethod
    def _source(cls, value: str | None) -> str | None:
        if value is None:
            return None
        source = value.strip().removesuffix(".md")
        if (
            not source
            or any(char in source for char in "[]|\n\r")
            or source.startswith("/")
            or ".." in source
        ):
            raise ValueError(f"not a vault-relative note path: {value!r}")
        return source


class DoneParams(BaseModel):
    number: int | None = Field(default=None, ge=1, description="The item number `todo_list` gave.")
    text: str | None = Field(default=None, min_length=1, description="The exact text of the item.")

    @model_validator(mode="after")
    def _exactly_one(self) -> DoneParams:
        if (self.number is None) == (self.text is None):
            raise ValueError("give either number or text")
        return self


class Todos:
    def __init__(self, vault: Vault, timezone: str, today: Callable[[ZoneInfo], date] | None = None) -> None:
        self._vault = vault
        self._zone = ZoneInfo(timezone)
        self._today = today or (lambda zone: datetime.now(zone).date())

    def page(self) -> str:
        try:
            return load_schema(self._vault.root).page(PAGE)
        except SchemaError as exc:
            raise VaultError("not_found", f"this vault has no todo list: {exc}") from exc

    def _read(self) -> tuple[str, str, str | None]:
        path = self.page()
        try:
            content, sha256 = self._vault.read(path)
        except VaultError as exc:
            if exc.code != "not_found":
                raise
            return path, "", None
        return path, content, sha256

    def items(self, params: ListParams) -> dict[str, Any]:
        path, content, _ = self._read()
        items = [item.as_dict() for item in parse(content) if params.include_done or not item.checked]
        return {"page": path, "items": items}

    def add(self, params: AddParams, provenance: Provenance) -> dict[str, Any]:
        path, content, sha256 = self._read()
        for item in parse(content):
            if not item.checked and _same(item.text, params.text):
                return {"page": path, "exists": item.number}
        line = f"- [ ] {params.text}"
        if params.due is not None:
            line += f" due:{params.due.isoformat()}"
        if params.source is not None:
            line += f" [[{params.source}]]"
        if not content:
            content = "---\ntype: brain\n---\n\n"
        elif not content.endswith("\n"):
            content += "\n"
        commit = self._vault.write(path, content + line + "\n", provenance, sha256)
        return {"page": path, "n": len(parse(content)) + 1, "commit": commit}

    def done(self, params: DoneParams, provenance: Provenance) -> dict[str, Any]:
        path, content, sha256 = self._read()
        items = parse(content)
        if params.number is not None:
            found = [item for item in items if item.number == params.number]
        else:
            assert params.text is not None
            found = [item for item in items if not item.checked and _same(item.text, params.text)]
        if not found:
            raise VaultError("not_found", "no such open item: read the list again with todo_list")
        item = found[0]
        if item.checked:
            return {"page": path, "n": item.number, "already_done": item.done or True}
        lines = content.splitlines(keepends=True)
        old = lines[item.line]
        ending = old[len(old.rstrip("\r\n")) :]
        today = self._today(self._zone).isoformat()
        lines[item.line] = "- [x]" + old.rstrip("\r\n").rstrip()[5:] + f" done:{today}" + ending
        commit = self._vault.write(path, "".join(lines), provenance, sha256)
        return {"page": path, "n": item.number, "text": item.text, "done": today, "commit": commit}


def todo_tools(vault: Vault, timezone: str) -> list[Tool]:
    todos = Todos(vault, timezone)

    def guarded(run: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return {"ok": True, **run()}
        except VaultError as exc:
            return {"ok": False, "code": exc.code, "message": exc.message}

    def list_items(params: BaseModel, provenance: Provenance) -> dict[str, Any]:
        assert isinstance(params, ListParams)
        return guarded(lambda: todos.items(params))

    def add(params: BaseModel, provenance: Provenance) -> dict[str, Any]:
        assert isinstance(params, AddParams)
        return guarded(lambda: todos.add(params, provenance))

    def done(params: BaseModel, provenance: Provenance) -> dict[str, Any]:
        assert isinstance(params, DoneParams)
        return guarded(lambda: todos.done(params, provenance))

    return [
        Tool(
            spec=ToolSpec(
                name="todo_list",
                description=(
                    "The owner's todo list, the one place for things to do and deadlines: open items "
                    "with their number `n`, `due` date and `source` note."
                ),
                params=ListParams,
                effect=Effect.READ,
                autonomy=Autonomy.AUTO,
                taints_private=True,
            ),
            handler=list_items,
        ),
        Tool(
            spec=ToolSpec(
                name="todo_add",
                description=(
                    "Add one item to the owner's todo list. An open item with the same text is not "
                    "added twice: the result says `exists` with its number. Undo with vault_undo."
                ),
                params=AddParams,
                effect=Effect.INTERNAL,
                autonomy=Autonomy.AUTO,
            ),
            handler=add,
        ),
        Tool(
            spec=ToolSpec(
                name="todo_done",
                description=(
                    "Mark one item of the todo list as done today, by its number from todo_list or "
                    "by its exact text. Undo with vault_undo."
                ),
                params=DoneParams,
                effect=Effect.INTERNAL,
                autonomy=Autonomy.AUTO,
            ),
            handler=done,
        ),
    ]


__all__ = ["AddParams", "DoneParams", "Item", "ListParams", "Todos", "parse", "todo_tools"]
