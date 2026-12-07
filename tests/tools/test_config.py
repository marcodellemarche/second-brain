"""Tests for the brain_tools config: what it accepts, what it refuses, which tools it enables."""

from __future__ import annotations

import copy
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel

from second_brain.core.types import Autonomy, Effect, ToolSpec
from second_brain.tools import registry as registry_module
from second_brain.tools.config import (
    CONFIG_ENV,
    ToolsConfig,
    ToolsConfigError,
    build_registry,
)
from second_brain.tools.registry import ExtensionError, ExtensionSettings, Tool
from second_brain.tools.vault import Provenance, Vault, VaultConfig

CALENDAR = {
    "assistant_calendar_id": "assistant-calendar@example.test",
    "main_calendar_id": "main-calendar@example.test",
    "timezone": "Europe/Rome",
    "token_file": "/run/secrets/calendar-token",
}
LINKS = {
    "base_url": "https://cloud.example.test",
    "vault_folder": "vault",
    "archive_folder": "archive",
}


class FakeBackend:
    """Enough of a calendar backend for the tools to be built; no test here calls it."""

    def list_events(self, calendar_id: str, date_from: Any, date_to: Any) -> list[Any]:
        return []

    def get_event(self, calendar_id: str, event_id: str) -> Any:
        raise NotImplementedError

    def create_event(self, calendar_id: str, draft: Any, *, send_updates: str = "none") -> Any:
        raise NotImplementedError

    def update_event(self, calendar_id: str, event_id: str, draft: Any, *, send_updates: str = "none") -> Any:
        raise NotImplementedError

    def delete_event(self, calendar_id: str, event_id: str, *, send_updates: str = "none") -> None:
        raise NotImplementedError

    def add_attendees(
        self, calendar_id: str, event_id: str, attendees: Any, *, send_updates: str = "none"
    ) -> Any:
        raise NotImplementedError


@pytest.fixture
def vault_root(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    return root


def _minimal(vault_root: Path, tmp_path: Path) -> dict[str, Any]:
    return {
        "vault": {"root": str(vault_root)},
        "token_file": str(tmp_path / "token"),
        "listen": "127.0.0.1:8765",
    }


def _full(vault_root: Path, tmp_path: Path) -> dict[str, Any]:
    (tmp_path / "archive").mkdir(exist_ok=True)
    (tmp_path / "media").mkdir(exist_ok=True)
    return {
        **_minimal(vault_root, tmp_path),
        "calendar": copy.deepcopy(CALENDAR),
        "weather": {"enabled": True},
        "links": copy.deepcopy(LINKS),
        "archive": {
            "root": str(tmp_path / "archive"),
            "inbox_media_dir": str(tmp_path / "media"),
        },
        "reader": {"attachment_dirs": [str(tmp_path / "media")]},
    }


def _write(tmp_path: Path, payload: dict[str, Any]) -> Path:
    path = tmp_path / "tools.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return path


def _no_entry_points(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry_module, "entry_points", lambda group: [])


def _names(config: ToolsConfig, monkeypatch: pytest.MonkeyPatch) -> set[str]:
    _no_entry_points(monkeypatch)
    registry = build_registry(config, calendar_backend=FakeBackend())
    return {spec.name for spec in registry.specs()}


# --- loading -------------------------------------------------------------------------------


def test_minimal_config_loads(vault_root: Path, tmp_path: Path) -> None:
    config = ToolsConfig.from_yaml(_write(tmp_path, _minimal(vault_root, tmp_path)))
    assert config.vault.root == vault_root
    assert config.calendar is None
    assert config.weather is None
    assert config.links is None
    assert config.archive is None


def test_listen_defaults_to_loopback(vault_root: Path, tmp_path: Path) -> None:
    payload = _minimal(vault_root, tmp_path)
    payload.pop("listen")
    config = ToolsConfig.from_yaml(_write(tmp_path, payload))
    assert (config.listen.host, config.listen.port) == ("127.0.0.1", 8765)


def test_full_config_loads(vault_root: Path, tmp_path: Path) -> None:
    config = ToolsConfig.from_yaml(_write(tmp_path, _full(vault_root, tmp_path)))
    assert config.calendar is not None
    assert config.calendar.token_file == Path("/run/secrets/calendar-token")
    assert config.weather is not None and config.weather.enabled is True
    assert config.links is not None
    assert config.archive is not None


def test_unknown_key_is_rejected(vault_root: Path, tmp_path: Path) -> None:
    payload = _minimal(vault_root, tmp_path)
    payload["telepathy"] = {"enabled": True}
    with pytest.raises(ToolsConfigError, match="invalid tools config"):
        ToolsConfig.from_yaml(_write(tmp_path, payload))


def test_unknown_key_in_a_section_is_rejected(vault_root: Path, tmp_path: Path) -> None:
    payload = _full(vault_root, tmp_path)
    payload["links"]["password"] = "hunter2"
    with pytest.raises(ToolsConfigError, match="secrets are never in this file"):
        ToolsConfig.from_yaml(_write(tmp_path, payload))


@pytest.mark.parametrize("name", ["token", "secret", "password", "api_key"])
def test_inline_secret_is_rejected(vault_root: Path, tmp_path: Path, name: str) -> None:
    payload = _full(vault_root, tmp_path)
    payload["calendar"][name] = "not-in-a-file"
    with pytest.raises(ToolsConfigError, match="secrets are never in this file"):
        ToolsConfig.from_yaml(_write(tmp_path, payload))


def test_token_file_path_is_accepted(vault_root: Path, tmp_path: Path) -> None:
    payload = _full(vault_root, tmp_path)
    payload["calendar"]["token_file"] = "/run/secrets/token"
    config = ToolsConfig.from_yaml(_write(tmp_path, payload))
    assert config.calendar is not None
    assert config.calendar.token_file == Path("/run/secrets/token")


def test_missing_vault_is_rejected(tmp_path: Path) -> None:
    payload = _minimal(tmp_path / "vault", tmp_path)
    payload.pop("vault")
    with pytest.raises(ToolsConfigError, match="invalid tools config"):
        ToolsConfig.from_yaml(_write(tmp_path, payload))


def test_config_path_comes_from_the_environment(vault_root: Path, tmp_path: Path) -> None:
    path = _write(tmp_path, _minimal(vault_root, tmp_path))
    config = ToolsConfig.load({CONFIG_ENV: str(path)})
    assert config.vault.root == vault_root


def test_missing_config_env_is_an_error() -> None:
    with pytest.raises(ToolsConfigError, match=f"{CONFIG_ENV} is not set"):
        ToolsConfig.load({})


def test_unreadable_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ToolsConfigError, match="cannot read tools config"):
        ToolsConfig.from_yaml(tmp_path / "nope.yaml")


def test_token_is_read_from_its_file(vault_root: Path, tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("  test-token  \n", encoding="utf-8")
    config = ToolsConfig.from_yaml(_write(tmp_path, _minimal(vault_root, tmp_path)))
    assert config.read_token() == "test-token"


def test_empty_token_file_is_an_error(vault_root: Path, tmp_path: Path) -> None:
    (tmp_path / "token").write_text("\n", encoding="utf-8")
    config = ToolsConfig.from_yaml(_write(tmp_path, _minimal(vault_root, tmp_path)))
    with pytest.raises(ToolsConfigError, match="is empty"):
        config.read_token()


# --- registry ------------------------------------------------------------------------------


def test_minimal_registry_has_only_the_vault_call_and_todo_tools(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = ToolsConfig.from_yaml(_write(tmp_path, _minimal(vault_root, tmp_path)))
    assert _names(config, monkeypatch) == {
        "vault_read",
        "vault_log",
        "vault_write",
        "vault_move",
        "vault_delete",
        "vault_undo",
        "call_transcript",
        "todo_list",
        "todo_add",
        "todo_done",
    }


def test_full_registry_has_every_group(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = ToolsConfig.from_yaml(_write(tmp_path, _full(vault_root, tmp_path)))
    assert _names(config, monkeypatch) == {
        "vault_read",
        "vault_log",
        "vault_write",
        "vault_move",
        "vault_delete",
        "vault_undo",
        "call_transcript",
        "todo_list",
        "todo_add",
        "todo_done",
        "calendar_list",
        "calendar_create",
        "calendar_update",
        "calendar_delete",
        "calendar_main_write",
        "calendar_invite",
        "weather",
        "nextcloud_link",
        "archive_categories",
        "archive_store",
        "archive_discard",
        "read_link",
        "read_document",
    }


def test_a_jobs_section_is_rejected(vault_root: Path, tmp_path: Path) -> None:
    payload = _minimal(vault_root, tmp_path)
    payload["jobs"] = {"store_path": str(tmp_path / "jobs.sqlite3"), "kinds": {}}
    with pytest.raises(ToolsConfigError):
        ToolsConfig.from_yaml(_write(tmp_path, payload))


def test_disabled_weather_is_not_registered(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _full(vault_root, tmp_path)
    payload["weather"] = {"enabled": False}
    config = ToolsConfig.from_yaml(_write(tmp_path, payload))
    assert "weather" not in _names(config, monkeypatch)


def test_each_optional_section_is_independent(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _minimal(vault_root, tmp_path)
    payload["links"] = LINKS
    config = ToolsConfig.from_yaml(_write(tmp_path, payload))
    assert _names(config, monkeypatch) == {
        "vault_read",
        "vault_log",
        "vault_write",
        "vault_move",
        "vault_delete",
        "vault_undo",
        "call_transcript",
        "todo_list",
        "todo_add",
        "todo_done",
        "nextcloud_link",
    }


def test_the_shipped_specs_declare_their_taints(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_entry_points(monkeypatch)
    config = ToolsConfig.from_yaml(_write(tmp_path, _full(vault_root, tmp_path)))
    registry = build_registry(config, calendar_backend=FakeBackend())
    taints = {spec.name: (spec.taints_untrusted, spec.taints_private) for spec in registry.specs()}
    assert taints.pop("vault_read") == (False, True)
    assert taints.pop("vault_log") == (False, True)
    assert taints.pop("todo_list") == (False, True)
    assert taints.pop("calendar_list") == (True, True)
    assert taints.pop("read_link") == (True, False)
    assert taints.pop("read_document") == (True, False)
    assert set(taints.values()) == {(False, False)}


def test_instance_entry_points_are_loaded(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Params(BaseModel):
        path: str

    class _EntryPoint:
        name = "instance"

        def load(self) -> Any:
            def handler(params: BaseModel, provenance: Provenance) -> dict[str, Any]:
                return {"ok": True}

            spec = ToolSpec(
                name="ask_team",
                description="Ask the team.",
                params=_Params,
                effect=Effect.EXTERNAL,
                autonomy=Autonomy.ASK,
            )
            return [Tool(spec=spec, handler=handler)]

    monkeypatch.setattr(registry_module, "entry_points", lambda group: [_EntryPoint()])
    config = ToolsConfig.from_yaml(_write(tmp_path, _minimal(vault_root, tmp_path)))
    registry = build_registry(config)
    assert "ask_team" in {spec.name for spec in registry.specs()}


# --- instance tools: their settings and their secrets ---------------------------------------


class _InstanceEntryPoint:
    """An entry point whose factory takes the package's settings, like an instance tool does."""

    name = "mytools"

    def __init__(self, credentials: tuple[str, ...]) -> None:
        self._credentials = credentials

    def load(self) -> Any:
        def factory(settings: ExtensionSettings) -> list[Tool]:
            return [self._tool(settings)]

        return factory

    def _tool(self, settings: ExtensionSettings) -> Tool:
        class _Params(BaseModel):
            tracking_number: str

        def handler(params: BaseModel, provenance: Provenance) -> dict[str, Any]:
            return {"base_url": settings.config.get("base_url")}

        spec = ToolSpec(
            name="parcel_status",
            description="Current delivery status of a parcel.",
            params=_Params,
            effect=Effect.READ,
            autonomy=Autonomy.AUTO,
            credentials=self._credentials,
        )
        return Tool(spec=spec, handler=handler)


def _extensions_config(
    vault_root: Path,
    tmp_path: Path,
    *,
    secrets_dir: Path | None = None,
    extensions: dict[str, Any] | None = None,
) -> ToolsConfig:
    payload = _minimal(vault_root, tmp_path)
    payload["secrets_dir"] = str(secrets_dir or tmp_path / "secrets")
    if extensions is not None:
        payload["extensions"] = extensions
    return ToolsConfig.from_yaml(_write(tmp_path, payload))


def test_the_extension_settings_hold_the_section_and_the_secrets_dir(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[ExtensionSettings] = []

    class _EntryPoint:
        name = "mytools"

        def load(self) -> Any:
            def factory(settings: ExtensionSettings) -> list[Tool]:
                seen.append(settings)
                return []

            return factory

    monkeypatch.setattr(registry_module, "entry_points", lambda group: [_EntryPoint()])
    secrets = tmp_path / "secrets"
    config = _extensions_config(
        vault_root, tmp_path, secrets_dir=secrets, extensions={"mytools": {"base_url": "u"}}
    )
    build_registry(config)
    assert seen == [ExtensionSettings("mytools", {"base_url": "u"}, secrets)]


def test_a_package_without_a_section_gets_an_empty_one(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[ExtensionSettings] = []

    class _EntryPoint:
        name = "mytools"

        def load(self) -> Any:
            def factory(settings: ExtensionSettings) -> list[Tool]:
                seen.append(settings)
                return []

            return factory

    monkeypatch.setattr(registry_module, "entry_points", lambda group: [_EntryPoint()])
    build_registry(_extensions_config(vault_root, tmp_path))
    assert seen[0].config == {}


def test_the_secrets_dir_defaults_to_run_secrets(vault_root: Path, tmp_path: Path) -> None:
    payload = _minimal(vault_root, tmp_path)
    config = ToolsConfig.from_yaml(_write(tmp_path, payload))
    assert config.secrets_dir == Path("/run/secrets")
    assert config.extensions == {}


def test_an_inline_secret_inside_extensions_is_rejected(vault_root: Path, tmp_path: Path) -> None:
    payload = _minimal(vault_root, tmp_path)
    payload["extensions"] = {"mytools": {"parcel_api_key": "not-in-a-file"}}
    with pytest.raises(ToolsConfigError, match="secrets are never in this file"):
        ToolsConfig.from_yaml(_write(tmp_path, payload))


def test_a_missing_credential_stops_the_registry(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        registry_module, "entry_points", lambda group: [_InstanceEntryPoint(("parcel_api_key",))]
    )
    config = _extensions_config(vault_root, tmp_path)
    with pytest.raises(ExtensionError, match="parcel_status"):
        build_registry(config)


def test_a_missing_credential_is_named_in_the_error(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        registry_module, "entry_points", lambda group: [_InstanceEntryPoint(("parcel_api_key",))]
    )
    config = _extensions_config(vault_root, tmp_path)
    with pytest.raises(ExtensionError, match="parcel_api_key"):
        build_registry(config)


def test_a_credential_that_can_be_read_lets_the_registry_build(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "parcel_api_key").write_text("test-key", encoding="utf-8")
    monkeypatch.setattr(
        registry_module, "entry_points", lambda group: [_InstanceEntryPoint(("parcel_api_key",))]
    )
    config = _extensions_config(vault_root, tmp_path, secrets_dir=secrets)
    registry = build_registry(config)
    assert "parcel_status" in {spec.name for spec in registry.specs()}


def test_check_credentials_false_skips_the_check(
    vault_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        registry_module, "entry_points", lambda group: [_InstanceEntryPoint(("parcel_api_key",))]
    )
    config = _extensions_config(vault_root, tmp_path)
    registry = build_registry(config, check_credentials=False)
    assert "parcel_status" in {spec.name for spec in registry.specs()}


def test_the_calendar_takes_exactly_one_token_source(tmp_path: Path) -> None:
    base = {
        "vault": {"root": str(tmp_path)},
        "token_file": str(tmp_path / "tools_token"),
        "calendar": {
            "assistant_calendar_id": "a@example.test",
            "main_calendar_id": "m@example.test",
            "timezone": "Europe/Rome",
        },
    }

    def load(calendar: dict) -> ToolsConfig:
        path = tmp_path / "tools.yaml"
        path.write_text(yaml.safe_dump({**base, "calendar": calendar}), encoding="utf-8")
        return ToolsConfig.from_yaml(path)

    with pytest.raises(ToolsConfigError, match="exactly one"):
        load(base["calendar"])
    with pytest.raises(ToolsConfigError, match="exactly one"):
        load({**base["calendar"], "token_file": "t", "service_account_file": "k"})

    config = load({**base["calendar"], "service_account_file": "k"})
    assert config.calendar is not None
    assert config.calendar.service_account_file is not None


def test_a_remote_section_builds_a_vault_remote(vault_root: Path, tmp_path: Path) -> None:
    payload = _minimal(vault_root, tmp_path)
    payload["remote"] = {
        "url": "https://github.com/example/brain.git",
        "branch": "main",
        "prefix": "notes",
        "pull": True,
        "token_file": "/run/secrets/vault_remote_token",
        "poll_seconds": 60,
    }
    config = ToolsConfig.from_yaml(_write(tmp_path, payload))

    assert config.remote is not None
    assert config.remote.url == "https://github.com/example/brain.git"
    assert config.remote.prefix == "notes"
    assert config.remote.pull is True
    assert config.remote.poll_seconds == 60
    remote = config.remote.remote(Vault(VaultConfig(root=vault_root)))
    assert remote.prefix == "notes"


def test_a_remote_section_defaults_to_the_data_volume(vault_root: Path, tmp_path: Path) -> None:
    payload = _minimal(vault_root, tmp_path)
    payload["remote"] = {
        "url": "https://github.com/example/brain.git",
        "token_file": "/run/secrets/vault_remote_token",
    }
    remote = ToolsConfig.from_yaml(_write(tmp_path, payload)).remote

    assert remote is not None
    assert (remote.branch, remote.prefix, remote.pull) == ("main", "vault", False)
    assert remote.workdir == Path("/data/remote")
    assert remote.state_file == Path("/data/remote.json")
    assert remote.poll_seconds == 300


def test_a_remote_url_that_is_not_https_is_refused(vault_root: Path, tmp_path: Path) -> None:
    payload = _minimal(vault_root, tmp_path)
    payload["remote"] = {"url": "http://example.test/brain.git", "token_file": "/run/secrets/token"}

    with pytest.raises(ToolsConfigError, match="must be https"):
        ToolsConfig.from_yaml(_write(tmp_path, payload))
