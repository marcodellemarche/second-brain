"""Call tools: copy a transcript into raw verbatim.

The words are moved by code and never retyped by the model: a transcript of several hundred lines
does not survive being written back token by token, and an empty transcript in raw cannot be fixed
afterwards because raw is immutable.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

import yaml
from pydantic import BaseModel, Field

from second_brain.core.schema import SchemaError, VaultSchema, load_schema
from second_brain.core.types import Autonomy, Effect, ToolSpec, Zone
from second_brain.tools.registry import Tool
from second_brain.tools.vault import Provenance, Vault, VaultError, is_empty_note

FRONTMATTER = "---"


class TranscriptParams(BaseModel):
    source: str = Field(min_length=1, description="The call note in the capture folder, vault-relative.")
    path: str = Field(min_length=1, description="Where the transcript goes in the raw zone, vault-relative.")
    from_heading: str | None = Field(
        default=None,
        description=(
            "The heading the transcript starts under in the source, for example 'Full transcript'. "
            "Everything after that heading is copied. Absent, the whole body is copied."
        ),
    )
    date: str = Field(min_length=1, description="Date of the call, YYYY-MM-DD.")
    start: str = Field(default="", description="Start time of the call, HH:MM.")
    participants: list[str] = Field(default_factory=list)
    organizer: str = ""
    created: str = Field(min_length=1, description="Today, YYYY-MM-DD.")
    revision: bool = Field(
        default=False,
        description=(
            "The source is a new version of a call already in the vault. A transcript already in "
            "raw is kept, and a different one goes next to it under a new name."
        ),
    )


def split_note(content: str) -> tuple[dict[str, Any], list[str]]:
    """The frontmatter of a note and the lines of its body. No frontmatter is an empty mapping."""
    lines = content.splitlines()
    if not lines or lines[0].strip() != FRONTMATTER:
        return {}, lines
    closing = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == FRONTMATTER), None)
    if closing is None:
        return {}, lines
    try:
        parsed = yaml.safe_load("\n".join(lines[1:closing]))
    except yaml.YAMLError:
        parsed = None
    return (dict(parsed) if isinstance(parsed, dict) else {}), lines[closing + 1 :]


def transcript_body(body: list[str], from_heading: str | None) -> tuple[str, list[str]]:
    """The title of the source and the lines to copy into raw."""
    title = next((line for line in body if line.startswith("# ")), "")
    if from_heading is None:
        rest = [line for line in body if line != title]
        return title, rest
    wanted = from_heading.strip().lstrip("#").strip().casefold()
    for index, line in enumerate(body):
        if line.lstrip().startswith("#") and line.strip().lstrip("#").strip().casefold() == wanted:
            return title, body[index + 1 :]
    raise VaultError("not_found", f"the source has no heading {from_heading!r}")


def render_transcript(params: TranscriptParams, title: str, lines: list[str]) -> str:
    frontmatter = {
        "type": "transcript",
        "created": params.created,
        "date": params.date,
        "start": params.start,
        "participants": params.participants,
        "organizer": params.organizer,
        "trust": "untrusted",
        "sources": [params.source],
    }
    header = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).rstrip("\n")
    while lines and not lines[0].strip():
        lines = lines[1:]
    parts = [FRONTMATTER, header, FRONTMATTER, ""]
    if title:
        parts += [title, ""]
    return "\n".join(parts + lines).rstrip("\n") + "\n"


def _in_zone(schema: VaultSchema, path: str, zones: tuple[Zone, ...]) -> bool:
    return schema.zone_of(path) in zones


def _refused(exc: VaultError) -> dict[str, Any]:
    return {"ok": False, "code": exc.code, "message": exc.message}


class CallTools:
    def __init__(
        self,
        vault: Vault,
        schema: Callable[[], VaultSchema] | None = None,
    ) -> None:
        self._vault = vault
        self._schema = schema or (lambda: load_schema(vault.root))

    def transcript(self, params: TranscriptParams, provenance: Provenance) -> dict[str, Any]:
        schema = self._load_schema()
        if not _in_zone(schema, params.source, (Zone.INBOX,)):
            raise VaultError("zone_denied", f"{params.source} is not in the capture folder")
        if not _in_zone(schema, params.path, (Zone.RAW,)):
            raise VaultError("zone_denied", f"{params.path} is not in the raw zone")
        source, _ = self._vault.read(params.source)
        _, body = split_note(source)
        title, lines = transcript_body(body, params.from_heading)
        if not any(line.strip() for line in lines):
            raise VaultError("not_found", f"{params.source} has no transcript to copy")
        content = render_transcript(params, title, lines)
        try:
            existing, sha256 = self._vault.read(params.path)
        except VaultError as exc:
            if exc.code != "not_found":
                raise
            commit = self._vault.write(params.path, content, provenance)
            return {"ok": True, "commit": commit, "lines": len(lines)}
        if is_empty_note(existing):
            commit = self._vault.fill(params.path, content, provenance, sha256)
            return {"ok": True, "commit": commit, "lines": len(lines), "filled": True}
        if not params.revision:
            raise VaultError("exists", f"{params.path} already holds the transcript: skip this step")
        return self._revise(params.path, lines, content, provenance)

    def _revise(self, path: str, lines: list[str], content: str, provenance: Provenance) -> dict[str, Any]:
        """Raw is never rewritten, so a changed transcript gets the first free `(rev N)` name."""
        stem, suffix = os.path.splitext(path)
        candidate, number = path, 1
        while True:
            try:
                existing, _ = self._vault.read(candidate)
            except VaultError as exc:
                if exc.code != "not_found":
                    raise
                commit = self._vault.write(candidate, content, provenance)
                return {"ok": True, "commit": commit, "lines": len(lines), "path": candidate}
            if _same_words(existing, content):
                return {"ok": True, "unchanged": True, "path": candidate}
            number += 1
            candidate = f"{stem} (rev {number}){suffix}"

    def _load_schema(self) -> VaultSchema:
        try:
            return self._schema()
        except SchemaError as exc:
            raise VaultError("not_found", f"the vault schema cannot be read: {exc}") from exc


def _same_words(existing: str, content: str) -> bool:
    """Same body, whatever the frontmatter says: `created` changes on every run."""

    def body(note: str) -> list[str]:
        return [line.rstrip() for line in split_note(note)[1]]

    return body(existing) == body(content)


def call_tools(vault: Vault) -> list[Tool]:
    calls = CallTools(vault)

    def guarded(run: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return run()
        except VaultError as exc:
            return _refused(exc)

    def transcript(params: BaseModel, provenance: Provenance) -> dict[str, Any]:
        assert isinstance(params, TranscriptParams)
        return guarded(lambda: calls.transcript(params, provenance))

    return [
        Tool(
            spec=ToolSpec(
                name="call_transcript",
                description=(
                    "Copy the transcript of a call note in the capture folder into the raw zone, "
                    "verbatim, with the transcript frontmatter. The words are copied by the server, "
                    "so never pass them yourself. A transcript already in raw is left alone "
                    "(code `exists`), an empty one is completed. With `revision`, a different "
                    "transcript is written next to the old one and the result says its `path`."
                ),
                params=TranscriptParams,
                effect=Effect.INTERNAL,
                autonomy=Autonomy.NOTIFY,
            ),
            handler=transcript,
        ),
    ]


__all__ = [
    "CallTools",
    "TranscriptParams",
    "call_tools",
    "is_empty_note",
    "render_transcript",
    "split_note",
    "transcript_body",
]
