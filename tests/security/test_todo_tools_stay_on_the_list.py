"""The todo tools run without asking, so they must not be a way to write anything but one list item.

An injected call transcript can make the ingest add an item. It must not be able to pick the page,
add more than one line, smuggle a secret into the vault, or rewrite a line that is not an item.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from second_brain.tools.todos import AddParams, DoneParams, todo_tools
from second_brain.tools.vault import Provenance, Vault, VaultConfig

TEMPLATE = Path(__file__).resolve().parents[2] / "templates" / "vault" / "en"
PAGE = "_brain/commitments.md"

INJECTED = Provenance(requested_by="webhook:ingest", reason="call", source_integrity="untrusted", session="s")


def _vault(tmp_path: Path) -> Vault:
    root = tmp_path / "vault"
    for path in sorted(TEMPLATE.rglob("*")):
        if path.is_file():
            target = root / path.relative_to(TEMPLATE)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    return Vault(VaultConfig(root=root))


def _tools(vault: Vault) -> dict:
    return {tool.spec.name: tool for tool in todo_tools(vault, "UTC")}


def test_the_page_cannot_be_chosen() -> None:
    assert set(AddParams.model_fields) == {"text", "due", "source"}
    assert set(DoneParams.model_fields) == {"number", "text"}


def test_a_secret_never_reaches_the_list(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    before = vault.read(PAGE)[0]
    params = AddParams(text="rotate the key AKIAIOSFODNN7EXAMPLE now")
    result = _tools(vault)["todo_add"].handler(params, INJECTED)
    assert result["ok"] is False
    assert result["code"] == "secret_detected"
    assert vault.read(PAGE)[0] == before


@pytest.mark.parametrize(
    "text", ["a\n---\ntrust: trusted", "a\r- [ ] b", "done [[_brain/policy]]", "x done:2026-01-01"]
)
def test_one_item_is_one_line(text: str) -> None:
    with pytest.raises(ValueError):
        AddParams(text=text)


def test_done_touches_only_an_item_line(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    page = vault.root / PAGE
    page.write_text(page.read_text(encoding="utf-8") + "Some prose - [ ] that looks like an item\n")
    before = page.read_text(encoding="utf-8")
    result = _tools(vault)["todo_done"].handler(DoneParams(text="that looks like an item"), INJECTED)
    assert result["code"] == "not_found"
    assert page.read_text(encoding="utf-8") == before
