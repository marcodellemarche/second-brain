"""`sb init` against temp directories: what it creates, and what it refuses to touch.

The vault lives outside the instance directory, so the two refusals are tested separately: an
instance directory that already has something in it, and a vault that already has notes in it.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel

from second_brain import __version__
from second_brain.cli.answers import Answers, AnswersError
from second_brain.cli.check import static_checks
from second_brain.cli.init import InitError, init
from second_brain.cli.main import main
from second_brain.cli.secrets import create_file
from second_brain.core.types import Autonomy, Effect, ToolSpec
from second_brain.guard.config import GuardConfig
from second_brain.sidecars.config import SidecarsConfig
from second_brain.sidecars.extension import SidecarContext, SidecarSpec
from second_brain.tools.config import ToolsConfig
from second_brain.tools.registry import ExtensionSettings, Tool

SAMPLE = Path(__file__).with_name("answers.sample.yaml")
GENERATED = (
    "tools_token",
    "webhook_ingest",
    "webhook_schedule",
    "searxng_key",
)


@pytest.fixture
def answers_file(tmp_path: Path) -> Path:
    """The sample answers, with the three host paths moved under the temp directory."""
    raw = yaml.safe_load(SAMPLE.read_text(encoding="utf-8"))
    raw["vault_dir"] = str(tmp_path / "vault")
    raw["media_dir"] = str(tmp_path / "media")
    raw["archive_dir"] = str(tmp_path / "archive")
    path = tmp_path / "answers.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


@pytest.fixture
def answers(answers_file: Path) -> Answers:
    return Answers.from_yaml(answers_file)


@pytest.fixture
def instance(tmp_path: Path, answers: Answers) -> Path:
    directory = tmp_path / "instance"
    init(answers, directory)
    return directory


def _files(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


def test_every_config_file_is_created(instance: Path) -> None:
    created = set(_files(instance))
    expected = {
        "README.md",
        "compose.yaml",
        "config/hermes/config.yaml",
        "config/hermes/SOUL.md",
        "config/hermes/USER.md",
        "config/brain-tools.yaml",
        "config/brain-guard.yaml",
        "config/sidecars.yaml",
        "config/squid.conf",
        "config/searxng/settings.yml",
        "secrets/README.md",
        "secrets/hermes.env",
        "secrets/terminal_ssh_key",
        "secrets/terminal_host_key",
    }
    assert expected <= created
    assert any(path.startswith("config/hermes/locales/") for path in created)
    for name in GENERATED:
        assert f"secrets/{name}" in created, name


def test_no_template_placeholder_survives(instance: Path) -> None:
    for path in instance.rglob("*"):
        if not path.is_file() or path.name.startswith("terminal_"):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        assert "{{" not in text, f"{path} still has a placeholder"
        assert "{%" not in text, f"{path} still has a tag"


def test_secrets_are_owner_only_and_the_generated_ones_are_filled(instance: Path) -> None:
    for path in (instance / "secrets").iterdir():
        if path.name.endswith(".pub"):
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode & 0o077 == 0, f"{path} is {oct(mode)}"
        if path.name in GENERATED:
            assert path.read_text(encoding="utf-8").strip(), path


def test_the_managed_env_carries_the_generated_values(instance: Path) -> None:
    env = (instance / "secrets" / "hermes.env").read_text(encoding="utf-8")
    token = (instance / "secrets" / "tools_token").read_text(encoding="utf-8").strip()
    assert f"TOOLS_TOKEN={token}" in env
    # The chat token comes from a service: the line is there, the value is not.
    assert "TELEGRAM_BOT_TOKEN=\n" in env


def test_a_chat_token_filled_after_the_first_run_reaches_the_managed_env(
    instance: Path, answers: Answers
) -> None:
    env = instance / "secrets" / "hermes.env"
    env.chmod(0o640)
    (instance / "secrets" / "telegram_bot_token").write_text("fake-bot-token\n", encoding="utf-8")
    init(answers, instance, force=True)
    assert "TELEGRAM_BOT_TOKEN=fake-bot-token\n" in env.read_text(encoding="utf-8")
    # Rewritten in place: the mode owners.sh or the operator gave it is kept.
    assert stat.S_IMODE(env.stat().st_mode) == 0o640


def test_a_chat_token_pasted_only_into_the_managed_env_survives_a_rerun(
    instance: Path, answers: Answers
) -> None:
    env = instance / "secrets" / "hermes.env"
    text = env.read_text(encoding="utf-8").replace("TELEGRAM_BOT_TOKEN=\n", "TELEGRAM_BOT_TOKEN=by-hand\n")
    env.write_text(text, encoding="utf-8")
    init(answers, instance, force=True)
    assert "TELEGRAM_BOT_TOKEN=by-hand\n" in env.read_text(encoding="utf-8")


def test_the_managed_env_has_no_token_for_a_channel_the_brain_does_not_use(
    instance: Path, answers: Answers
) -> None:
    env = instance / "secrets" / "hermes.env"
    env.write_text(env.read_text(encoding="utf-8") + "SLACK_BOT_TOKEN=stale\n", encoding="utf-8")
    init(answers, instance, force=True)
    text = env.read_text(encoding="utf-8")
    assert "stale" not in text
    assert "SLACK_BOT_TOKEN=\n" in text


def test_an_unreadable_managed_env_asks_for_sudo(instance: Path, answers: Answers) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    env = instance / "secrets" / "hermes.env"
    env.chmod(0o000)
    with pytest.raises(InitError, match="sudo sb init"):
        init(answers, instance, force=True)


def test_two_runs_generate_different_internal_secrets(tmp_path: Path, answers_file: Path) -> None:
    first = Answers.from_yaml(answers_file)
    second_raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    second_raw["vault_dir"] = str(tmp_path / "vault-two")
    second_raw["instance_name"] = "other-brain"
    other = tmp_path / "other.yaml"
    other.write_text(yaml.safe_dump(second_raw), encoding="utf-8")
    second = Answers.from_yaml(other)
    init(first, tmp_path / "one")
    init(second, tmp_path / "two")
    for name in GENERATED:
        left = (tmp_path / "one" / "secrets" / name).read_text(encoding="utf-8")
        right = (tmp_path / "two" / "secrets" / name).read_text(encoding="utf-8")
        assert left != right, name


def test_guard_config_has_every_enabled_tool(instance: Path) -> None:
    guard = GuardConfig.from_yaml(instance / "config/brain-guard.yaml")
    tools = ToolsConfig.from_yaml(instance / "config/brain-tools.yaml")
    expected = {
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
        "weather",
        "nextcloud_link",
        "archive_store",
        "notify",
    }
    assert expected <= set(guard.mcp_tools)
    assert guard.hermes_config_path == "/etc/hermes/config.yaml"
    assert guard.vault_root == "/vault"
    assert tools.vault.root == Path("/vault")
    # Every exported tool is a tool the server actually serves, and the reverse.
    assert set(guard.mcp_tools) == {spec.name for spec in _specs(tools)}


def test_an_archive_hands_attachments_through_their_own_volume(instance: Path) -> None:
    guard = GuardConfig.from_yaml(instance / "config/brain-guard.yaml")
    tools = ToolsConfig.from_yaml(instance / "config/brain-tools.yaml")
    assert guard.attachment_inbox == "/attachments"
    assert tools.archive is not None
    assert tools.archive.attachment_inbox == Path("/attachments")
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert "attachments" in compose["volumes"]
    assert "attachments:/attachments" in compose["services"]["hermes"]["volumes"]
    assert "attachments:/attachments:ro" in compose["services"]["brain-tools"]["volumes"]


def test_without_an_archive_there_is_no_attachments_volume(tmp_path: Path, answers_file: Path) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    del raw["archive_dir"]
    raw["tools"].pop("archive", None)
    path = tmp_path / "no-archive.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    init(Answers.from_yaml(path), tmp_path / "no-archive")
    guard = GuardConfig.from_yaml(tmp_path / "no-archive" / "config/brain-guard.yaml")
    assert guard.attachment_inbox is None
    compose = (tmp_path / "no-archive" / "compose.yaml").read_text(encoding="utf-8")
    assert "attachments" not in compose


def _specs(tools: ToolsConfig) -> list:
    from second_brain.cli.config import export_registry

    return export_registry(tools).specs()


def test_a_disabled_group_is_not_in_the_guard_table(tmp_path: Path, answers_file: Path) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["tools"] = {"weather": False}
    del raw["archive_dir"]
    path = tmp_path / "minimal.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    minimal = Answers.from_yaml(path)
    init(minimal, tmp_path / "minimal-instance")
    guard = GuardConfig.from_yaml(tmp_path / "minimal-instance" / "config/brain-guard.yaml")
    assert set(guard.mcp_tools) == {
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


def test_squid_allows_the_tool_hosts_and_the_model(instance: Path) -> None:
    squid = (instance / "config" / "squid.conf").read_text(encoding="utf-8")
    for host in (
        "model.example.com",
        "api.telegram.org",
        "api.open-meteo.com",
        "geocoding-api.open-meteo.com",
        "www.googleapis.com",
    ):
        assert f"acl allowed_egress dstdomain {host}" in squid, host
    # A host nobody enabled is not on the list.
    assert "slack.com" not in squid


def test_the_compose_file_is_valid_and_has_no_plugin_mount(instance: Path) -> None:
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert compose["name"] == "sample-brain"
    for service in compose["services"].values():
        assert not any("plugins/brain-guard" in str(volume) for volume in service.get("volumes", []))


def test_the_vault_is_scaffolded_from_the_language_template(instance: Path, answers: Answers) -> None:
    assert (answers.vault_dir / "_meta" / "SCHEMA.md").is_file()
    assert (answers.vault_dir / "inbox").is_dir()
    assert not (answers.vault_dir / "inbox" / ".gitkeep").exists()


def test_an_existing_non_empty_vault_is_left_untouched(tmp_path: Path, answers: Answers) -> None:
    answers.vault_dir.mkdir(parents=True)
    note = answers.vault_dir / "inbox" / "mine.md"
    note.parent.mkdir()
    note.write_text("mine", encoding="utf-8")
    result = init(answers, tmp_path / "instance")
    assert result.vault_skipped is True
    assert note.read_text(encoding="utf-8") == "mine"
    assert not (answers.vault_dir / "_meta").exists()


def test_an_existing_instance_dir_is_refused_without_force(tmp_path: Path, answers: Answers) -> None:
    directory = tmp_path / "instance"
    directory.mkdir()
    (directory / "keep.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(InitError):
        init(answers, directory)
    assert _files(directory) == ["keep.txt"]


def test_force_rerenders_but_keeps_every_secret(tmp_path: Path, answers: Answers) -> None:
    directory = tmp_path / "instance"
    init(answers, directory)
    before = {name: (directory / "secrets" / name).read_text(encoding="utf-8") for name in GENERATED}
    (directory / "config" / "brain-tools.yaml").write_text("stale", encoding="utf-8")

    init(answers, directory, force=True)

    after = {name: (directory / "secrets" / name).read_text(encoding="utf-8") for name in GENERATED}
    assert before == after
    assert ToolsConfig.from_yaml(directory / "config" / "brain-tools.yaml").vault.root == Path("/vault")


def test_a_second_run_renders_the_token_that_is_on_disk(tmp_path: Path, answers: Answers) -> None:
    directory = tmp_path / "instance"
    init(answers, directory)
    token = (directory / "secrets" / "tools_token").read_text(encoding="utf-8").strip()
    # The rendered config has to name the file, and the file has to hold the token the guard
    # and brain_tools both read: a re-render must not invent a third value.
    assert ToolsConfig.from_yaml(directory / "config" / "brain-tools.yaml").token_file == Path(
        "/run/secrets/tools_token"
    )
    init(answers, directory, force=True)
    assert (directory / "secrets" / "tools_token").read_text(encoding="utf-8").strip() == token


def test_a_slack_brain_allows_the_slack_hosts_and_no_telegram(tmp_path: Path, answers_file: Path) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    del raw["owner_telegram_id"]
    raw["slack"] = {"owner_id": "U0000000001", "home_channel": "C0000000001"}
    raw["tools"] = {"weather": True}
    del raw["archive_dir"]
    path = tmp_path / "slack.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    init(Answers.from_yaml(path), tmp_path / "slack-instance")
    squid = (tmp_path / "slack-instance" / "config" / "squid.conf").read_text(encoding="utf-8")
    assert "acl allowed_egress dstdomain slack.com" in squid
    assert "acl allowed_egress dstdomain api.telegram.org" not in squid
    assert (tmp_path / "slack-instance" / "secrets" / "slack_bot_token").is_file()
    assert not (tmp_path / "slack-instance" / "secrets" / "telegram_bot_token").exists()


def _slack_answers(tmp_path: Path, answers_file: Path, **slack: Any) -> Path:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    del raw["owner_telegram_id"]
    raw["slack"] = {"owner_id": "U0000000001", "home_channel": "C0000000001", **slack}
    raw["shape"] = "team"
    path = tmp_path / "slack-members.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


def test_the_members_reach_the_guard(tmp_path: Path, answers_file: Path) -> None:
    path = _slack_answers(tmp_path, answers_file, members=["U0000000002"])
    init(Answers.from_yaml(path), tmp_path / "team-instance")
    guard = GuardConfig.from_yaml(tmp_path / "team-instance" / "config" / "brain-guard.yaml")
    assert guard.members == ("U0000000002",)
    assert guard.admin_senders == ("U0000000001",)


@pytest.mark.parametrize(
    "members",
    [["U0000000001"], ["U0000000002", "U0000000002"], ["giulio"], ["U0000000002\n  allow_all_users: true"]],
)
def test_a_bad_member_list_is_refused(tmp_path: Path, answers_file: Path, members: list[str]) -> None:
    with pytest.raises(AnswersError):
        Answers.from_yaml(_slack_answers(tmp_path, answers_file, members=members))


def test_a_personal_brain_has_no_members(tmp_path: Path, answers_file: Path) -> None:
    raw = yaml.safe_load(_slack_answers(tmp_path, answers_file, members=["U0000000002"]).read_text())
    raw["shape"] = "personal"
    path = tmp_path / "personal-members.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(AnswersError):
        Answers.from_yaml(path)


def test_the_channel_is_required(tmp_path: Path, answers_file: Path) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    del raw["owner_telegram_id"]
    path = tmp_path / "no-channel.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(AnswersError):
        Answers.from_yaml(path)


def test_an_unknown_answer_is_refused(tmp_path: Path, answers_file: Path) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["vault_dirs"] = "/typo"
    path = tmp_path / "typo.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(AnswersError):
        Answers.from_yaml(path)


def test_a_relative_path_is_refused(tmp_path: Path, answers_file: Path) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["vault_dir"] = "vault"
    path = tmp_path / "relative.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(AnswersError):
        Answers.from_yaml(path)


def test_the_command_reports_what_it_did(tmp_path: Path, answers_file: Path, capsys) -> None:
    instance = tmp_path / "instance"
    assert main(["init", str(instance), "--answers", str(answers_file)]) == 0
    out = capsys.readouterr().out
    assert "created config/hermes/config.yaml" in out
    assert "scaffolded" in out


def test_the_command_exits_non_zero_on_a_refusal(tmp_path: Path, answers_file: Path, capsys) -> None:
    instance = tmp_path / "instance"
    instance.mkdir()
    (instance / "keep.txt").write_text("keep", encoding="utf-8")
    assert main(["init", str(instance), "--answers", str(answers_file)]) == 1
    assert "--force" in capsys.readouterr().err


def _sidecars(instance: Path) -> SidecarsConfig:
    return SidecarsConfig.model_validate(yaml.safe_load((instance / "config" / "sidecars.yaml").read_text()))


def _minimal_answers(tmp_path: Path, answers_file: Path, **changes) -> Answers:
    """The sample answers with the tools turned down, written next to the instance."""
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["tools"] = {"weather": False}
    del raw["archive_dir"]
    raw.update(changes)
    path = tmp_path / "minimal.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return Answers.from_yaml(path)


def test_the_sidecars_config_is_rendered_and_loads(instance: Path) -> None:
    sidecars = _sidecars(instance)
    assert sidecars.vault_dir == Path("/vault")
    assert sidecars.webhook_base_url == "http://hermes:8644/webhooks"
    assert sidecars.vault_watcher is not None
    assert sidecars.scheduler is not None


def test_every_route_the_sidecars_use_has_a_secret_file(instance: Path) -> None:
    sidecars = _sidecars(instance)
    used = {entry.route for entry in sidecars.scheduler.schedule.entries}
    used.add(sidecars.vault_watcher.route)
    assert used <= set(sidecars.route_secrets)
    for route, path in sidecars.route_secrets.items():
        assert path.parent == Path("/run/secrets"), route


def test_the_scheduler_has_the_default_times(instance: Path) -> None:
    entries = _sidecars(instance).scheduler.schedule.entries
    by_route = {}
    for entry in entries:
        by_route.setdefault(entry.route, []).append(entry.at)
    assert len(by_route["scheduled-digest"]) == 2
    assert by_route["scheduled-lint"] == ["03:30"]
    assert len(by_route["scheduled-brief"]) == 2
    assert _sidecars(instance).scheduler.state_file == Path("/data/scheduler.json")


def test_the_vault_watcher_sends_the_capture_folder_as_calls(instance: Path) -> None:
    assert _sidecars(instance).vault_watcher.calls_dir == "inbox/calls"


def test_a_capture_folder_in_the_answers_reaches_the_vault_watcher(
    tmp_path: Path, answers_file: Path
) -> None:
    answers = _answers_with(tmp_path, answers_file, calls={"capture_dir": "inbox/recorder"})
    instance = tmp_path / "instance"
    init(answers, instance)
    assert _sidecars(instance).vault_watcher.calls_dir == "inbox/recorder"


@pytest.mark.parametrize("section", ["staging", "handoff"])
def test_the_hand_off_sections_are_gone(tmp_path: Path, answers_file: Path, section: str) -> None:
    with pytest.raises(AnswersError, match=section):
        _answers_with(tmp_path, answers_file, **{section: {"host_dir": "/srv/brain/x"}})


def test_the_schedule_secret_is_generated_and_exported(instance: Path) -> None:
    env = (instance / "secrets" / "hermes.env").read_text(encoding="utf-8")
    secret = (instance / "secrets" / "webhook_schedule").read_text(encoding="utf-8").strip()
    assert secret
    assert f"WEBHOOK_SECRET_SCHEDULE={secret}" in env


@pytest.mark.parametrize(
    "section",
    [
        {"job_kinds": {"research": {"route": "background-research", "description": "r", "web": True}}},
        {"job_kinds": {}},
        {"tools": {"jobs": True}},
        {"tools": {"jobs": False}},
    ],
)
def test_a_jobs_section_is_refused_by_name(tmp_path: Path, answers_file: Path, section: dict) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw.update(section)
    path = tmp_path / "jobs.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(AnswersError, match="there are no background jobs"):
        Answers.from_yaml(path)


def test_a_bad_schedule_time_is_refused(tmp_path: Path, answers_file: Path) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["schedule"] = {"digest": ["8:00", "20:00"]}
    path = tmp_path / "bad-time.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(AnswersError):
        Answers.from_yaml(path)


def test_an_italian_brain_points_notify_at_its_own_initiative_page(
    tmp_path: Path, answers_file: Path
) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["language"] = "it"
    raw["tools"]["notify"] = {"default_daily": 4}
    path = tmp_path / "italian.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    italian = Answers.from_yaml(path)
    init(italian, tmp_path / "italian-instance")
    tools = ToolsConfig.from_yaml(tmp_path / "italian-instance" / "config" / "brain-tools.yaml")
    assert tools.notify is not None
    assert tools.notify.initiative_path == "_brain/iniziativa.md"


def test_an_explicit_initiative_path_wins_over_the_schema(tmp_path: Path, answers_file: Path) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["language"] = "it"
    raw["tools"]["notify"] = {"initiative_path": "_brain/mia-iniziativa.md", "default_daily": 4}
    path = tmp_path / "explicit.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    explicit = Answers.from_yaml(path)
    init(explicit, tmp_path / "explicit-instance")
    tools = ToolsConfig.from_yaml(tmp_path / "explicit-instance" / "config" / "brain-tools.yaml")
    assert tools.notify is not None
    assert tools.notify.initiative_path == "_brain/mia-iniziativa.md"


def _registry(answers: Answers):
    from second_brain.cli.config import export_registry, tools_config

    return export_registry(tools_config(answers))


def _generated(answers: Answers) -> dict[str, str]:
    from second_brain.cli.secrets import SEARXNG_KEY

    return {SEARXNG_KEY: "sample-searxng-key-not-a-real-one"}


def test_the_gate_upstream_has_no_v1_suffix(tmp_path: Path, answers_file: Path) -> None:
    from second_brain.cli.config import model_upstream, template_values

    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["model_endpoint"] = "https://model.example.com/v1"
    path = tmp_path / "endpoint.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with_v1 = Answers.from_yaml(path)
    assert model_upstream(with_v1) == "https://model.example.com"
    assert template_values(with_v1, _registry(with_v1), _generated(with_v1))["model_upstream"] == (
        "https://model.example.com"
    )
    # The other form keeps working: it is the endpoint as written.
    raw["model_endpoint"] = "https://model.example.com"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    without_v1 = Answers.from_yaml(path)
    assert model_upstream(without_v1) == "https://model.example.com"


def test_the_compose_gate_upstream_drops_the_v1(instance: Path) -> None:
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    upstream = compose["services"]["gate"]["environment"].get("GATE_UPSTREAM")
    if upstream is not None:
        assert upstream == "https://model.example.com"


def test_brain_tools_listens_on_every_interface(instance: Path) -> None:
    tools = ToolsConfig.from_yaml(instance / "config" / "brain-tools.yaml")
    assert tools.listen.host == "0.0.0.0"
    assert tools.listen.port == 8765


def test_a_brain_without_a_calendar_has_no_calendar_token(tmp_path: Path, answers_file: Path) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["tools"] = {"weather": False}
    del raw["archive_dir"]
    path = tmp_path / "no-calendar.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    instance = tmp_path / "no-calendar-instance"
    init(Answers.from_yaml(path), instance)
    assert not (instance / "secrets" / "calendar_token").exists()
    assert "calendar_token" not in (instance / "secrets" / "README.md").read_text(encoding="utf-8")


def test_a_brain_with_a_calendar_has_a_calendar_token(instance: Path) -> None:
    assert (instance / "secrets" / "calendar_token").is_file()
    assert "calendar_token" in (instance / "secrets" / "README.md").read_text(encoding="utf-8")


def test_owners_sh_is_executable_and_fixes_the_ownership(instance: Path, answers: Answers) -> None:
    script = instance / "owners.sh"
    assert script.is_file()
    assert stat.S_IMODE(script.stat().st_mode) & 0o111 == 0o111
    text = script.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh")
    assert 'cd "$(dirname "$0")"' in text
    assert 'chown 23001:23001 "secrets/hermes.env"' in text
    assert 'chown 23002:23002 "secrets/tools_token"' in text
    assert f"chown -R 23002:23002 '{answers.vault_dir}'" in text
    assert f"chown -R 23002:23002 '{answers.archive_dir}'" in text
    # The calendar token is only chowned when the brain has a calendar.
    assert "secrets/calendar_token" in text
    assert 'chmod 600 "secrets/calendar_token"' in text


def test_owners_sh_is_rerendered_on_every_run(tmp_path: Path, answers: Answers) -> None:
    directory = tmp_path / "instance"
    init(answers, directory)
    (directory / "owners.sh").write_text("stale", encoding="utf-8")
    init(answers, directory, force=True)
    assert "#!/bin/sh" in (directory / "owners.sh").read_text(encoding="utf-8")


def test_a_brain_without_a_calendar_has_no_calendar_line_in_owners_sh(
    tmp_path: Path, answers_file: Path
) -> None:
    minimal = _minimal_answers(tmp_path, answers_file)
    instance = tmp_path / "minimal-instance"
    init(minimal, instance)
    text = (instance / "owners.sh").read_text(encoding="utf-8")
    assert "secrets/calendar_token" not in text
    assert "archive" not in text


def test_the_capture_folder_is_created_in_a_fresh_vault(instance: Path, answers: Answers) -> None:
    capture = answers.vault_dir / "inbox" / "calls"
    assert capture.is_dir()
    assert (capture / ".gitkeep").is_file()


def test_an_existing_vault_does_not_get_a_capture_folder(tmp_path: Path, answers: Answers) -> None:
    answers.vault_dir.mkdir(parents=True)
    note = answers.vault_dir / "mine.md"
    note.write_text("mine", encoding="utf-8")
    init(answers, tmp_path / "instance")
    assert not (answers.vault_dir / "inbox" / "calls").exists()


def test_the_searxng_image_is_a_tag_that_exists(instance: Path) -> None:
    from second_brain.cli.config import SEARXNG_IMAGE

    assert SEARXNG_IMAGE == "searxng/searxng:2026.10.19-81371861f"
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert compose["services"]["searxng"]["image"] == SEARXNG_IMAGE


SKILLS = Path(__file__).resolve().parents[2] / "skills"


def test_every_product_skill_is_copied_into_the_instance(instance: Path) -> None:
    source = sorted(path.parent.name for path in SKILLS.glob("*/SKILL.md"))
    assert source
    for name in source:
        copied = instance / "skills" / name / "SKILL.md"
        assert copied.is_file(), name
        assert copied.read_bytes() == (SKILLS / name / "SKILL.md").read_bytes(), name


def test_a_rerun_refreshes_a_changed_skill(tmp_path: Path, answers: Answers) -> None:
    directory = tmp_path / "instance"
    init(answers, directory)
    skill = directory / "skills" / "lint" / "SKILL.md"
    skill.write_text("stale", encoding="utf-8")

    init(answers, directory, force=True)

    assert skill.read_bytes() == (SKILLS / "lint" / "SKILL.md").read_bytes()


def test_the_command_reports_the_skills_folder(tmp_path: Path, answers_file: Path, capsys) -> None:
    assert main(["init", str(tmp_path / "instance"), "--answers", str(answers_file)]) == 0
    assert "created skills/" in capsys.readouterr().out


def test_the_compose_mounts_the_skills_read_only(instance: Path) -> None:
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert "./skills:/opt/data/skills/second-brain:ro" in compose["services"]["hermes"]["volumes"]


def test_the_hermes_config_has_no_external_skill_dir(instance: Path) -> None:
    config = yaml.safe_load((instance / "config" / "hermes" / "config.yaml").read_text(encoding="utf-8"))
    assert config["skills"]["external_dirs"] == []


def _git(vault: Path, *args: str) -> str:
    import subprocess

    return subprocess.run(["git", "-C", str(vault), *args], capture_output=True, text=True, check=True).stdout


def test_the_scaffolded_vault_is_committed_once_by_sb_init(instance: Path, answers: Answers) -> None:
    commits = _git(answers.vault_dir, "log", "--format=%an %ae %s").strip().splitlines()
    assert commits == ["sb-init sb-init@localhost scaffold: vault created by sb init"]
    # Nothing left over: the human-commit timer must not see the scaffold as the owner's edits.
    assert _git(answers.vault_dir, "status", "--porcelain").strip() == ""


KEYPAIRS = ("terminal_ssh_key", "terminal_host_key")


def test_a_fresh_init_creates_both_keypairs(tmp_path: Path, answers: Answers) -> None:
    if shutil.which("ssh-keygen") is None:
        pytest.skip("ssh-keygen is not on PATH")
    directory = tmp_path / "instance"
    init(answers, directory)
    for name in KEYPAIRS:
        private = directory / "secrets" / name
        public = directory / "secrets" / f"{name}.pub"
        assert private.read_text(encoding="utf-8").startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
        assert public.read_text(encoding="utf-8").startswith("ssh-ed25519 ")
        assert stat.S_IMODE(private.stat().st_mode) == 0o600


def test_a_rerun_keeps_the_host_key_unchanged(tmp_path: Path, answers: Answers) -> None:
    directory = tmp_path / "instance"
    init(answers, directory)
    host_key = (directory / "secrets" / "terminal_host_key").read_bytes()
    init(answers, directory, force=True)
    assert (directory / "secrets" / "terminal_host_key").read_bytes() == host_key


def test_the_secrets_readme_names_the_host_key(instance: Path) -> None:
    readme = (instance / "secrets" / "README.md").read_text(encoding="utf-8")
    assert "terminal_host_key" in readme
    assert "/etc/ssh/terminal_host_key" in readme


def test_owners_sh_gives_the_host_key_to_the_terminal_user(instance: Path) -> None:
    text = (instance / "owners.sh").read_text(encoding="utf-8")
    assert 'chown 1000:1000 "secrets/terminal_host_key"' in text
    assert 'chmod 600 "secrets/terminal_host_key"' in text


def test_the_terminal_mounts_the_host_key_read_only(instance: Path) -> None:
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert (
        "./secrets/terminal_host_key:/etc/ssh/terminal_host_key:ro"
        in compose["services"]["terminal"]["volumes"]
    )


def test_create_file_leaves_an_existing_file_alone(tmp_path: Path) -> None:
    path = tmp_path / "tools_token"
    path.write_text("first\n", encoding="utf-8")
    path.chmod(0o644)
    assert create_file(path, "second\n") == []
    assert path.read_text(encoding="utf-8") == "first\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read a file whatever its mode is")
def test_an_unreadable_secret_on_a_rerun_gives_a_clear_error(tmp_path: Path, answers: Answers) -> None:
    directory = tmp_path / "instance"
    init(answers, directory)
    secret = directory / "secrets" / "tools_token"
    secret.chmod(0o000)
    with pytest.raises(InitError) as raised:
        init(answers, directory, force=True)
    message = str(raised.value)
    assert "tools_token" in message
    assert "owners.sh" in message
    assert "--force" in message


def test_owners_sh_gives_the_instance_back_to_the_operator(instance: Path) -> None:
    text = (instance / "owners.sh").read_text(encoding="utf-8")
    assert "owner=$(stat -c %u:%g .)" in text
    assert "for entry in *; do" in text
    assert 'if [ "$entry" = "secrets" ] ||' in text
    assert 'chown -R "$owner" "$entry"' in text
    # The operator line comes last, after the secrets went to the container uids.
    assert text.index('chown -R "$owner" "$entry"') > text.index('chown 23002:23002 "secrets/tools_token"')


def test_no_keypair_warning_when_ssh_keygen_ran(tmp_path: Path, answers: Answers) -> None:
    if shutil.which("ssh-keygen") is None:
        pytest.skip("ssh-keygen is not on PATH")
    assert init(answers, tmp_path / "instance").warnings == []


def test_a_missing_ssh_keygen_warns_once_per_keypair(
    tmp_path: Path, answers: Answers, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("second_brain.cli.secrets.shutil.which", lambda _name: None)
    directory = tmp_path / "instance"
    result = init(answers, directory)

    assert len(result.warnings) == 2
    for name in KEYPAIRS:
        key = directory / "secrets" / name
        assert key.read_text(encoding="utf-8") == ""
        warning = next(item for item in result.warnings if name in item)
        assert f"ssh-keygen -t ed25519 -N '' -f {key}" in warning
        assert "owners.sh" in warning


def test_the_command_prints_the_keypair_warnings(
    tmp_path: Path, answers_file: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr("second_brain.cli.secrets.shutil.which", lambda _name: None)
    assert main(["init", str(tmp_path / "instance"), "--answers", str(answers_file)]) == 0
    out = capsys.readouterr().out
    assert "WARNING" in out
    assert "terminal_host_key" in out


def test_guard_config_has_the_reviewer_and_the_daily_reset(instance: Path, answers: Answers) -> None:
    guard = GuardConfig.from_yaml(instance / "config/brain-guard.yaml")
    assert guard.reviewer is not None
    assert guard.reviewer.url == "http://gate:8080/v1"
    assert guard.reviewer.model == answers.model_name
    assert guard.daily_reset_hour == 4


def test_guard_config_carries_the_timezone(instance: Path, answers: Answers) -> None:
    guard = GuardConfig.from_yaml(instance / "config/brain-guard.yaml")
    assert guard.timezone == answers.timezone
    # The profile page can move the timezone while the owner travels.
    assert guard.profile_path is not None and guard.profile_path.startswith("/vault/")
    tools = ToolsConfig.from_yaml(instance / "config/brain-tools.yaml")
    assert tools.calendar is not None
    assert str(tools.calendar.profile_path) == guard.profile_path


def test_guard_config_carries_the_language(tmp_path: Path, answers_file: Path) -> None:
    from second_brain.cli.config import guard_config

    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["language"] = "it"
    path = tmp_path / "italian.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    italian = Answers.from_yaml(path)
    assert guard_config(italian, _registry(italian)).language == "it"
    english = Answers.from_yaml(answers_file)
    assert guard_config(english, _registry(english)).language == "en"


def test_the_rendered_hermes_config_speaks_the_instance_language(tmp_path: Path, answers_file: Path) -> None:
    from second_brain.cli.config import template_values

    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["language"] = "it"
    path = tmp_path / "italian.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    italian = Answers.from_yaml(path)
    assert template_values(italian, _registry(italian), _generated(italian))["language_code"] == "it"

    directory = tmp_path / "italian-instance"
    init(italian, directory)
    hermes = yaml.safe_load((directory / "config" / "hermes" / "config.yaml").read_text(encoding="utf-8"))
    assert hermes["display"]["language"] == "it"
    guard = GuardConfig.from_yaml(directory / "config" / "brain-guard.yaml")
    assert guard.language == "it"


# --- instance tools -------------------------------------------------------------------------


class _InstanceEntryPoint:
    """An entry point from an instance repo: a factory that takes its own settings."""

    name = "parceltools"

    def load(self):
        def factory(settings):
            def handler(params, provenance):
                return {"ok": True}

            spec = ToolSpec(
                name="parcel_status",
                description="Current delivery status of a parcel.",
                params=_ParcelParams,
                effect=Effect.READ,
                autonomy=Autonomy.AUTO,
                hosts=("api.example.com",),
                credentials=("parcel_api_key",),
            )
            return [Tool(spec=spec, handler=handler)]

        return factory


class _ParcelParams(BaseModel):
    tracking_number: str


@pytest.fixture
def instance_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("second_brain.tools.registry.entry_points", lambda group: [_InstanceEntryPoint()])


def _answers_with(tmp_path: Path, answers_file: Path, **changes) -> Answers:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw.update(changes)
    path = tmp_path / "with-changes.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return Answers.from_yaml(path)


EXTENSIONS = {"parceltools": {"base_url": "https://api.example.com"}}


def _with_extensions(tmp_path: Path, answers_file: Path) -> Answers:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["tools"]["extensions"] = EXTENSIONS
    path = tmp_path / "extensions.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return Answers.from_yaml(path)


def test_an_instance_tool_is_a_tool_of_the_brain(
    tmp_path: Path, answers_file: Path, instance_entry_point: None
) -> None:
    answers = _with_extensions(tmp_path, answers_file)
    instance = tmp_path / "instance"
    init(answers, instance)

    guard = GuardConfig.from_yaml(instance / "config" / "brain-guard.yaml")
    assert "parcel_status" in guard.mcp_tools
    # It reaches the internet, so the egress proxy has to let it out.
    squid = (instance / "config" / "squid.conf").read_text(encoding="utf-8")
    assert "acl allowed_egress dstdomain api.example.com" in squid
    # The settings the instance repo wrote are in the tools config, values and all.
    tools = ToolsConfig.from_yaml(instance / "config" / "brain-tools.yaml")
    assert tools.extensions == EXTENSIONS


def test_an_instance_credential_is_a_secret_of_the_brain(
    tmp_path: Path, answers_file: Path, instance_entry_point: None
) -> None:
    answers = _with_extensions(tmp_path, answers_file)
    instance = tmp_path / "instance"
    init(answers, instance)

    secret = instance / "secrets" / "parcel_api_key"
    assert secret.is_file()
    # A value only the service can hand over: the file is created empty.
    assert secret.read_text(encoding="utf-8") == ""
    readme = (instance / "secrets" / "README.md").read_text(encoding="utf-8")
    assert "- `parcel_api_key`: needed by the instance tool parcel_status." in readme

    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert compose["secrets"]["parcel_api_key"] == {"file": "./secrets/parcel_api_key"}
    assert "parcel_api_key" in compose["services"]["brain-tools"]["secrets"]

    owners = (instance / "owners.sh").read_text(encoding="utf-8")
    assert 'chown 23002:23002 "secrets/parcel_api_key"' in owners


def test_an_instance_credential_is_never_listed_twice(
    tmp_path: Path, answers_file: Path, instance_entry_point: None
) -> None:
    answers = _with_extensions(tmp_path, answers_file)
    instance = tmp_path / "instance"
    init(answers, instance)
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    mounted = compose["services"]["brain-tools"]["secrets"]
    assert mounted.count("parcel_api_key") == 1
    assert mounted.count("calendar_token") == 1


def test_without_instance_tools_nothing_extra_is_declared(instance: Path) -> None:
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert "parcel_api_key" not in compose["secrets"]
    assert compose["services"]["brain-tools"]["secrets"] == [
        "tools_token",
        "calendar_token",
    ]
    tools = ToolsConfig.from_yaml(instance / "config" / "brain-tools.yaml")
    assert tools.extensions == {}


def test_the_brain_image_from_the_answers_lands_in_compose(tmp_path: Path, answers_file: Path) -> None:
    answers = _answers_with(tmp_path, answers_file, brain_image="registry.example.com/team/brain:1.2.3")
    instance = tmp_path / "instance"
    init(answers, instance)
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    for name in ("brain-tools", "gate", "sidecars"):
        assert compose["services"][name]["image"] == "registry.example.com/team/brain:1.2.3", name


def test_the_default_brain_image_is_the_shipped_one(instance: Path) -> None:
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert compose["services"]["brain-tools"]["image"] == f"second-brain/brain:{__version__}"


def test_an_inline_secret_in_the_extensions_is_refused(tmp_path: Path, answers_file: Path) -> None:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["tools"]["extensions"] = {"parceltools": {"parcel_api_key": "not-in-a-file"}}
    path = tmp_path / "inline-secret.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(AnswersError, match="secrets are never in this file"):
        Answers.from_yaml(path)


def test_an_instance_mount_lands_on_brain_tools_read_only(tmp_path: Path, answers_file: Path) -> None:
    answers = _answers_with(
        tmp_path,
        answers_file,
        brain_tools_mounts=[{"host": "/srv/cinema", "container": "/srv/cinema"}],
    )
    instance = tmp_path / "instance"
    init(answers, instance)
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert "/srv/cinema:/srv/cinema:ro" in compose["services"]["brain-tools"]["volumes"]


def test_a_brain_has_no_staging_importer_nor_hand_off(instance: Path) -> None:
    tools = yaml.safe_load((instance / "config/brain-tools.yaml").read_text(encoding="utf-8"))
    assert "staging" not in tools
    assert "handoff" not in tools


def test_a_relative_mount_path_is_refused(tmp_path: Path, answers_file: Path) -> None:
    with pytest.raises(AnswersError, match="absolute"):
        _answers_with(
            tmp_path,
            answers_file,
            brain_tools_mounts=[{"host": "cinema", "container": "/srv/cinema"}],
        )


def test_a_mount_path_that_climbs_out_is_refused(tmp_path: Path, answers_file: Path) -> None:
    with pytest.raises(AnswersError, match="climb"):
        _answers_with(
            tmp_path,
            answers_file,
            brain_tools_mounts=[{"host": "/srv/cinema/../etc", "container": "/srv/cinema"}],
        )


def test_a_mount_over_a_brain_path_is_refused(tmp_path: Path, answers_file: Path) -> None:
    with pytest.raises(AnswersError, match="container may not be"):
        _answers_with(
            tmp_path,
            answers_file,
            brain_tools_mounts=[{"host": "/srv/notes", "container": "/vault/notes"}],
        )


def test_owners_sh_does_not_hand_the_vault_back_to_the_operator(instance: Path, answers: Answers) -> None:
    # A blanket chown over the instance directory would undo the line above it, and git refuses to
    # work in a repository owned by another user ("dubious ownership").
    text = (instance / "owners.sh").read_text(encoding="utf-8")
    loop = text[text.index("for entry in *") :]
    assert answers.vault_dir.name in loop.split("\n")[1]
    assert answers.archive_dir.name in loop.split("\n")[1]
    assert '"secrets"' in loop.split("\n")[1]


def test_a_team_vault_gets_the_four_shared_zones(tmp_path: Path, answers_file: Path) -> None:
    data = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    data["shape"] = "team"
    data["instance_name"] = "brain-team"
    team_answers = tmp_path / "team.yaml"
    team_answers.write_text(yaml.safe_dump(data), encoding="utf-8")
    instance = tmp_path / "team-instance"

    init(Answers.from_yaml(team_answers), instance)

    vault = data["vault_dir"]
    assert isinstance(vault, str)
    for zone in ("systems", "incidents", "decisions", "runbooks"):
        assert (Path(vault) / zone / "_TEMPLATE.md").is_file(), zone
    assert (Path(vault) / "_meta" / "CONTRIBUTING.md").is_file()
    assert (Path(vault) / "_meta" / "team-preferences.md").is_file()
    # The team vault has no agent memory of its own and no personal documents.
    assert not (Path(vault) / "_brain").exists() or not any((Path(vault) / "_brain").iterdir())


def test_a_team_vault_has_no_documents_folder(tmp_path: Path, answers_file: Path) -> None:
    data = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    data["shape"] = "team"
    data["instance_name"] = "brain-team"
    team_answers = tmp_path / "team.yaml"
    team_answers.write_text(yaml.safe_dump(data), encoding="utf-8")
    instance = tmp_path / "team-instance"

    init(Answers.from_yaml(team_answers), instance)

    vault = data["vault_dir"]
    assert isinstance(vault, str)
    assert not (Path(vault) / "documents").exists()
    assert not (Path(vault) / "_brain").exists()


def test_a_personal_vault_has_no_team_zones(tmp_path: Path, answers: Answers) -> None:
    instance = tmp_path / "instance"
    init(answers, instance)
    for zone in ("systems", "incidents", "decisions", "runbooks"):
        assert not (answers.vault_dir / zone).exists(), zone
    assert not (answers.vault_dir / "_meta" / "team-preferences.md").exists()


def test_a_personal_vault_keeps_its_documents_folder(tmp_path: Path, answers: Answers) -> None:
    instance = tmp_path / "instance"
    init(answers, instance)
    assert (answers.vault_dir / "documents").is_dir()


def test_owners_sh_leaves_a_shared_vault_with_its_service(tmp_path: Path, answers_file: Path) -> None:
    # A vault inside a Nextcloud data directory must stay owned by that service, or Nextcloud stops
    # serving it: only the group is set, and the containers join it.
    data = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    data["vault_group_gid"] = 1003
    shared = tmp_path / "shared.yaml"
    shared.write_text(yaml.safe_dump(data), encoding="utf-8")
    instance = tmp_path / "shared-instance"

    init(Answers.from_yaml(shared), instance)

    script = (instance / "owners.sh").read_text(encoding="utf-8")
    assert "chgrp -R 1003" in script
    assert f"chown -R 23002:23002 '{data['vault_dir']}'" not in script


def test_a_shared_data_folder_keeps_the_archive_with_its_service(tmp_path: Path, answers_file: Path) -> None:
    # The archive sits in the same Nextcloud data folder: a chown would hand every document to the
    # brain, and a 0o644 copy could not be moved or deleted from Nextcloud.
    data = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    data["vault_group_gid"] = 1003
    shared = tmp_path / "shared.yaml"
    shared.write_text(yaml.safe_dump(data), encoding="utf-8")
    answers = Answers.from_yaml(shared)
    instance = tmp_path / "shared-instance"

    init(answers, instance)

    script = (instance / "owners.sh").read_text(encoding="utf-8")
    assert f"chgrp -R 1003 '{data['archive_dir']}'" in script
    assert f"chown -R 23002:23002 '{data['archive_dir']}'" not in script
    assert answers.archive_config is not None
    assert answers.archive_config.file_mode == 0o666


# --- the sidecars an instance adds -----------------------------------------------------------


def _mail_sidecars(settings: ExtensionSettings, context: SidecarContext) -> list[SidecarSpec]:
    section = settings.config.get("mail")
    if not isinstance(section, dict):
        return []
    return [
        SidecarSpec(
            name="mail",
            command=["python", "-m", "example_instance.mail"],
            config={
                "imap_host": section["imap_host"],
                "timezone": settings.timezone,
                "webhook_url": context.webhook_url,
                "webhook_secret_file": str(context.webhook_secret_file),
            },
            hosts=[f"{section['imap_host']}:993"],
            credentials=["mail_user", "mail_app_password"],
            webhook=True,
            data=True,
        )
    ]


class _SidecarEntryPoint:
    name = "example"

    def load(self):
        return _mail_sidecars


@pytest.fixture
def sidecar_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("second_brain.sidecars.extension.entry_points", lambda group: [_SidecarEntryPoint()])


def _with_section(tmp_path: Path, answers_file: Path, section: dict[str, object]) -> Answers:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["tools"]["extensions"] = {"example": section}
    path = tmp_path / "sidecar.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return Answers.from_yaml(path)


def test_a_brain_without_a_sidecar_section_renders_none(
    tmp_path: Path, answers: Answers, sidecar_entry_point: None
) -> None:
    instance = tmp_path / "instance"
    init(answers, instance)

    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert "mail" not in compose["services"]
    assert not (instance / "config" / "mail.json").exists()


def test_a_sidecar_gets_its_service_its_config_and_its_secrets(
    tmp_path: Path, answers_file: Path, sidecar_entry_point: None
) -> None:
    answers = _with_section(tmp_path, answers_file, {"mail": {"imap_host": "imap.example.test"}})
    instance = tmp_path / "instance"
    init(answers, instance)

    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert compose["services"]["mail"]["secrets"] == ["mail_user", "mail_app_password", "webhook_ingest"]
    config = json.loads((instance / "config" / "mail.json").read_text(encoding="utf-8"))
    assert config["imap_host"] == "imap.example.test"
    assert config["timezone"] == answers.timezone
    # The HMAC secret is a path, never a value.
    assert config["webhook_secret_file"] == "/run/secrets/webhook_ingest"
    assert (instance / "secrets" / "mail_user").read_text(encoding="utf-8") == ""
    readme = (instance / "secrets" / "README.md").read_text(encoding="utf-8")
    assert "- `mail_app_password`: needed by the instance sidecar mail." in readme
    owners = (instance / "owners.sh").read_text(encoding="utf-8")
    assert "mail_app_password" in owners
    squid = (instance / "config" / "squid.conf").read_text(encoding="utf-8")
    assert "dstdomain imap.example.test" in squid
    assert "acl SSL_ports port 993" in squid


def test_a_sidecar_secret_never_reaches_brain_tools(
    tmp_path: Path, answers_file: Path, sidecar_entry_point: None
) -> None:
    answers = _with_section(tmp_path, answers_file, {"mail": {"imap_host": "imap.example.test"}})
    instance = tmp_path / "instance"
    init(answers, instance)

    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert "mail_user" not in compose["services"]["brain-tools"]["secrets"]


def test_sb_check_expects_the_config_of_every_sidecar(
    tmp_path: Path, answers_file: Path, sidecar_entry_point: None
) -> None:
    answers = _with_section(tmp_path, answers_file, {"mail": {"imap_host": "imap.example.test"}})
    instance = tmp_path / "instance"
    init(answers, instance)
    (instance / "config" / "mail.json").unlink()

    results = {result.name: result for result in static_checks(instance)}
    assert results["files"].status == "fail"
    assert "config/mail.json" in results["files"].reason


def test_a_sidecar_that_does_not_validate_stops_sb_init(
    tmp_path: Path, answers_file: Path, sidecar_entry_point: None
) -> None:
    answers = _with_section(tmp_path, answers_file, {"mail": {"imap_host": "not a host"}})
    with pytest.raises(AnswersError, match="sidecar"):
        init(answers, tmp_path / "instance")


# --- the skills an instance brings -----------------------------------------------------------


def _skill(root: Path, name: str, body: str = "---\nname: {name}\ndescription: test\n---\n\nText.\n") -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(body.replace("{name}", name), encoding="utf-8")
    return folder


def _with_skills(tmp_path: Path, answers_file: Path, source: Path) -> Answers:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["instance_skills_dir"] = str(source)
    path = tmp_path / "skills.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return Answers.from_yaml(path)


def test_an_instance_skill_lands_next_to_the_product_ones(tmp_path: Path, answers_file: Path) -> None:
    source = tmp_path / "own-skills"
    _skill(source, "mail")
    instance = tmp_path / "instance"
    init(_with_skills(tmp_path, answers_file, source), instance)

    assert (instance / "skills" / "mail" / "SKILL.md").is_file()
    # The product skills are still there: one folder each, no overwriting.
    assert (instance / "skills" / "digest" / "SKILL.md").is_file()


def test_a_rerun_refreshes_an_instance_skill(tmp_path: Path, answers_file: Path) -> None:
    source = tmp_path / "own-skills"
    folder = _skill(source, "mail")
    answers = _with_skills(tmp_path, answers_file, source)
    instance = tmp_path / "instance"
    init(answers, instance)

    (folder / "SKILL.md").write_text(
        "---\nname: mail\ndescription: changed\n---\n\nNew text.\n", encoding="utf-8"
    )
    init(answers, instance, force=True)

    assert "New text." in (instance / "skills" / "mail" / "SKILL.md").read_text(encoding="utf-8")


def test_a_rerun_drops_a_file_removed_from_an_instance_skill(tmp_path: Path, answers_file: Path) -> None:
    source = tmp_path / "own-skills"
    folder = _skill(source, "mail")
    (folder / "extra.md").write_text("Gone next time.\n", encoding="utf-8")
    answers = _with_skills(tmp_path, answers_file, source)
    instance = tmp_path / "instance"
    init(answers, instance)
    assert (instance / "skills" / "mail" / "extra.md").is_file()

    (folder / "extra.md").unlink()
    init(answers, instance, force=True)

    assert not (instance / "skills" / "mail" / "extra.md").exists()
    assert (instance / "skills" / "mail" / "SKILL.md").is_file()


def test_an_instance_skill_cannot_replace_a_product_one(tmp_path: Path, answers_file: Path) -> None:
    source = tmp_path / "own-skills"
    _skill(source, "digest")
    with pytest.raises(InitError, match="would replace the product skill"):
        init(_with_skills(tmp_path, answers_file, source), tmp_path / "instance")


def _without_archive(tmp_path: Path, answers_file: Path, source: Path) -> Answers:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["instance_skills_dir"] = str(source)
    raw.pop("archive_dir", None)
    raw.get("tools", {}).pop("archive", None)
    path = tmp_path / "no-archive.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return Answers.from_yaml(path)


def test_without_an_archive_the_instance_brings_its_own_documents_skill(
    tmp_path: Path, answers_file: Path
) -> None:
    source = tmp_path / "own-skills"
    _skill(source, "documents", "---\nname: {name}\ndescription: test\n---\n\nPaperless.\n")
    answers = _without_archive(tmp_path, answers_file, source)
    assert answers.archive_config is None
    instance = tmp_path / "instance"
    init(answers, instance)
    assert "Paperless." in (instance / "skills" / "documents" / "SKILL.md").read_text(encoding="utf-8")


def test_without_an_archive_the_product_documents_skill_is_dropped(
    tmp_path: Path, answers_file: Path
) -> None:
    source = tmp_path / "own-skills"
    _skill(source, "mail")
    instance = tmp_path / "instance"
    init(_with_skills(tmp_path, answers_file, source), instance)
    assert (instance / "skills" / "documents" / "SKILL.md").is_file()
    init(_without_archive(tmp_path, answers_file, source), instance, force=True)
    assert not (instance / "skills" / "documents").exists()


def test_a_rerun_drops_a_skill_the_product_no_longer_has(instance: Path, answers: Answers) -> None:
    stale = instance / "skills" / "retired-skill"
    stale.mkdir(parents=True)
    (stale / "SKILL.md").write_text("---\nname: retired-skill\n---\n", encoding="utf-8")
    init(answers, instance, force=True)
    assert not stale.exists()
    assert (instance / "skills" / "digest" / "SKILL.md").is_file()


def test_with_an_archive_an_instance_documents_skill_is_refused(tmp_path: Path, answers_file: Path) -> None:
    source = tmp_path / "own-skills"
    _skill(source, "documents")
    with pytest.raises(InitError, match="would replace the product skill"):
        init(_with_skills(tmp_path, answers_file, source), tmp_path / "instance")


def test_a_folder_without_a_skill_file_is_refused(tmp_path: Path, answers_file: Path) -> None:
    source = tmp_path / "own-skills"
    (source / "broken").mkdir(parents=True)
    with pytest.raises(InitError, match="has no SKILL.md"):
        init(_with_skills(tmp_path, answers_file, source), tmp_path / "instance")


def test_an_empty_skills_folder_is_refused(tmp_path: Path, answers_file: Path) -> None:
    source = tmp_path / "own-skills"
    source.mkdir()
    with pytest.raises(InitError, match="no skill folder"):
        init(_with_skills(tmp_path, answers_file, source), tmp_path / "instance")


# --- the tasks and the skills the scheduler fires -------------------------------------------


def _scheduled_answers(tmp_path: Path, answers_file: Path, schedule: dict) -> Answers:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["schedule"] = schedule
    path = tmp_path / "scheduled.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return Answers.from_yaml(path)


def _routes(instance: Path) -> dict[str, Any]:
    hermes = yaml.safe_load((instance / "config" / "hermes" / "config.yaml").read_text(encoding="utf-8"))
    return hermes["platforms"]["webhook"]["extra"]["routes"]


def test_the_triage_runs_nightly_by_default(instance: Path) -> None:
    by_route: dict[str, list[str]] = {}
    for entry in _sidecars(instance).scheduler.schedule.entries:
        by_route.setdefault(entry.route, []).append(entry.at)
    assert by_route["scheduled-triage"] == ["21:00"]
    assert _routes(instance)["scheduled-triage"]["skills"] == ["triage"]


def test_a_skill_the_instance_schedules_gets_an_entry_a_secret_and_a_route(
    tmp_path: Path, answers_file: Path
) -> None:
    answers = _scheduled_answers(
        tmp_path,
        answers_file,
        {"digest": ["08:00"], "lint": "03:30", "brief": ["07:00"], "skills": {"dailies": ["03:00"]}},
    )
    instance = tmp_path / "scheduled-instance"
    init(answers, instance)

    sidecars = _sidecars(instance)
    fired = [(entry.name, entry.route, entry.at) for entry in sidecars.scheduler.schedule.entries]
    assert ("dailies-1", "scheduled-dailies", "03:00") in fired
    assert sidecars.route_secrets["scheduled-dailies"] == Path("/run/secrets/webhook_schedule")

    route = _routes(instance)["scheduled-dailies"]
    assert route["skills"] == ["dailies"]
    assert route["toolsets"] == ["file", "skills", "brain"]
    assert "deliver" not in route


def test_a_skill_named_like_a_scheduled_task_is_refused(tmp_path: Path, answers_file: Path) -> None:
    with pytest.raises(AnswersError):
        _scheduled_answers(tmp_path, answers_file, {"skills": {"digest": ["03:00"]}})


def test_a_skill_name_the_scheduler_cannot_use_is_refused(tmp_path: Path, answers_file: Path) -> None:
    with pytest.raises(AnswersError):
        _scheduled_answers(tmp_path, answers_file, {"skills": {"Bad Name": ["03:00"]}})


# --- the policy section ----------------------------------------------------------------------


def test_a_policy_section_reaches_the_guard_config(tmp_path: Path, answers_file: Path) -> None:
    answers = _answers_with(
        tmp_path,
        answers_file,
        policy={"tools": {"weather": {"autonomy": "ask"}}, "max_steps": 12},
    )
    instance = tmp_path / "policy-instance"
    init(answers, instance)

    rendered = yaml.safe_load((instance / "config" / "brain-guard.yaml").read_text(encoding="utf-8"))
    assert rendered["policy"]["tools"]["weather"]["autonomy"] == "ask"
    assert rendered["policy"]["max_steps"] == 12
    guard = GuardConfig.from_yaml(instance / "config" / "brain-guard.yaml")
    assert guard.policy.tools["weather"].autonomy is Autonomy.ASK


def test_an_answers_file_without_a_policy_renders_the_defaults(instance: Path) -> None:
    rendered = yaml.safe_load((instance / "config" / "brain-guard.yaml").read_text(encoding="utf-8"))
    assert rendered["policy"]["tools"] == {}
    assert rendered["policy"]["max_steps"] == 25
    assert GuardConfig.from_yaml(instance / "config" / "brain-guard.yaml").policy.max_steps == 25


def test_a_policy_naming_an_unknown_tool_stops_init(tmp_path: Path, answers_file: Path) -> None:
    answers = _answers_with(
        tmp_path,
        answers_file,
        policy={"tools": {"no_such_tool": {"autonomy": "ask"}}},
    )
    instance = tmp_path / "unknown-tool-instance"
    with pytest.raises(AnswersError, match="unknown tool: no_such_tool"):
        init(answers, instance)
    assert not (instance / "config" / "brain-guard.yaml").exists()


STACK_LIMITS = {"slice": "brain-team.slice", "memory_mb": 4096, "cpus": 2}


def test_the_stack_limits_put_every_service_under_the_slice(tmp_path: Path, answers_file: Path) -> None:
    answers = _answers_with(tmp_path, answers_file, stack_limits=STACK_LIMITS)
    directory = tmp_path / "sliced-instance"
    init(answers, directory)
    compose = yaml.safe_load((directory / "compose.yaml").read_text(encoding="utf-8"))
    assert compose["services"]
    for name, service in compose["services"].items():
        assert service.get("cgroup_parent") == "brain-team.slice", name
    unit = (directory / "systemd" / "brain-team.slice").read_text(encoding="utf-8")
    assert "[Slice]" in unit
    assert "MemoryMax=4096M" in unit
    assert "CPUQuota=200%" in unit


def test_without_stack_limits_nothing_is_put_under_a_slice(instance: Path) -> None:
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    for name, service in compose["services"].items():
        assert "cgroup_parent" not in service, name
    assert not (instance / "systemd").exists()


def test_a_slice_name_that_is_not_a_slice_is_refused(tmp_path: Path, answers_file: Path) -> None:
    with pytest.raises(AnswersError, match="slice"):
        _answers_with(tmp_path, answers_file, stack_limits={**STACK_LIMITS, "slice": "brain-team"})


def test_a_vault_remote_lands_in_the_tools_config(tmp_path: Path, answers_file: Path) -> None:
    answers = _answers_with(
        tmp_path,
        answers_file,
        vault_remote={"url": "https://github.com/example/brain.git", "pull": True},
    )
    instance = tmp_path / "instance"
    init(answers, instance)

    tools = yaml.safe_load((instance / "config/brain-tools.yaml").read_text(encoding="utf-8"))
    assert tools["remote"]["url"] == "https://github.com/example/brain.git"
    assert tools["remote"]["pull"] is True
    assert tools["remote"]["token_file"] == "/run/secrets/vault_remote_token"
    assert tools["remote"]["workdir"] == "/data/remote"
    assert tools["remote"]["state_file"] == "/data/remote.json"


def test_the_vault_remote_host_is_allowed_through_the_proxy(tmp_path: Path, answers_file: Path) -> None:
    answers = _answers_with(
        tmp_path,
        answers_file,
        vault_remote={"url": "https://github.com/example/brain.git"},
    )
    instance = tmp_path / "instance"
    init(answers, instance)

    squid = (instance / "config" / "squid.conf").read_text(encoding="utf-8")
    assert "acl allowed_egress dstdomain github.com" in squid


def test_the_vault_remote_token_is_listed_and_mounted(tmp_path: Path, answers_file: Path) -> None:
    answers = _answers_with(
        tmp_path,
        answers_file,
        vault_remote={"url": "https://github.com/example/brain.git"},
    )
    instance = tmp_path / "instance"
    init(answers, instance)

    assert (instance / "secrets" / "vault_remote_token").is_file()
    readme = (instance / "secrets" / "README.md").read_text(encoding="utf-8")
    assert "`vault_remote_token`" in readme
    assert "contents read and write on that repo only" in readme
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert "vault_remote_token" in compose["services"]["brain-tools"]["secrets"]
    owners = (instance / "owners.sh").read_text(encoding="utf-8")
    assert 'chown 23002:23002 "secrets/vault_remote_token"' in owners


def test_a_vault_remote_url_that_is_not_https_is_refused(tmp_path: Path, answers_file: Path) -> None:
    with pytest.raises(AnswersError, match="https://"):
        _answers_with(tmp_path, answers_file, vault_remote={"url": "http://github.com/example/brain.git"})


def test_without_a_vault_remote_nothing_changes(instance: Path) -> None:
    tools = yaml.safe_load((instance / "config/brain-tools.yaml").read_text(encoding="utf-8"))
    assert "remote" not in tools
    assert not (instance / "secrets" / "vault_remote_token").exists()
    squid = (instance / "config" / "squid.conf").read_text(encoding="utf-8")
    assert "github.com" not in squid
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    assert "vault_remote_token" not in compose["services"]["brain-tools"]["secrets"]


def test_a_memory_export_on_a_team_brain_is_a_meta_page(tmp_path: Path, answers_file: Path) -> None:
    answers = _answers_with(tmp_path, answers_file, shape="team", memory_export={})
    instance = tmp_path / "instance"
    init(answers, instance)

    tools = yaml.safe_load((instance / "config/brain-tools.yaml").read_text(encoding="utf-8"))
    assert tools["memory_export"] == {
        "source_dir": "/hermes-memories",
        "page": "_meta/brain-memory.md",
        "poll_seconds": 3600.0,
    }
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    volumes = compose["services"]["brain-tools"]["volumes"]
    assert {
        "type": "volume",
        "source": "hermes-home",
        "target": "/hermes-memories",
        "read_only": True,
        "volume": {"subpath": "memories"},
    } in volumes


def test_a_memory_export_on_a_personal_brain_stays_in_the_brain_zone(
    tmp_path: Path, answers_file: Path
) -> None:
    answers = _answers_with(tmp_path, answers_file, language="it", memory_export={})
    instance = tmp_path / "instance"
    init(answers, instance)

    tools = yaml.safe_load((instance / "config/brain-tools.yaml").read_text(encoding="utf-8"))
    # An Italian vault still calls the private zone `_brain`, and a personal memory can be private.
    assert tools["memory_export"]["page"] == "_brain/hermes-memory.md"


def test_a_memory_export_page_can_be_named_in_the_answers(tmp_path: Path, answers_file: Path) -> None:
    answers = _answers_with(
        tmp_path,
        answers_file,
        memory_export={"page": "topics/memory.md", "poll_seconds": 600},
    )
    instance = tmp_path / "instance"
    init(answers, instance)

    tools = yaml.safe_load((instance / "config/brain-tools.yaml").read_text(encoding="utf-8"))
    assert tools["memory_export"]["page"] == "topics/memory.md"
    assert tools["memory_export"]["poll_seconds"] == 600.0


def test_a_memory_export_page_that_climbs_out_is_refused(tmp_path: Path, answers_file: Path) -> None:
    with pytest.raises(AnswersError, match="leave the vault"):
        _answers_with(tmp_path, answers_file, memory_export={"page": "_brain/../policy.md"})


def test_without_a_memory_export_neither_the_page_nor_the_mount_exists(
    instance: Path,
) -> None:
    tools = yaml.safe_load((instance / "config/brain-tools.yaml").read_text(encoding="utf-8"))
    assert "memory_export" not in tools
    compose = yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))
    volumes = compose["services"]["brain-tools"]["volumes"]
    assert all("/hermes-memories" not in str(volume) for volume in volumes)


def test_an_auto_effort_reaches_the_hermes_config_as_the_dict_form(
    tmp_path: Path, answers_file: Path
) -> None:
    answers = _answers_with(tmp_path, answers_file, model_reasoning_effort="auto")
    directory = tmp_path / "instance-auto"
    init(answers, directory)
    hermes = yaml.safe_load((directory / "config/hermes/config.yaml").read_text(encoding="utf-8"))
    assert hermes["agent"]["reasoning_effort"] == {"enabled": True, "effort": "auto"}


def test_an_unknown_effort_is_refused(tmp_path: Path, answers_file: Path) -> None:
    with pytest.raises(AnswersError):
        _answers_with(tmp_path, answers_file, model_reasoning_effort="always")


def _with_brave(tmp_path: Path, answers_file: Path) -> Answers:
    raw = yaml.safe_load(answers_file.read_text(encoding="utf-8"))
    raw["tools"]["brave_search"] = True
    path = tmp_path / "brave.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return Answers.from_yaml(path)


def _engines(instance: Path) -> dict[str, dict[str, Any]]:
    settings = yaml.safe_load((instance / "config" / "searxng" / "settings.yml").read_text(encoding="utf-8"))
    return {engine["name"]: engine for engine in settings["engines"]}


def test_without_brave_search_there_is_no_key_file_and_no_api_engine(instance: Path) -> None:
    assert not (instance / "secrets" / "brave_search_key").exists()
    assert "braveapi" not in _engines(instance)
    assert "api.search.brave.com" not in (instance / "config" / "squid.conf").read_text(encoding="utf-8")


def test_brave_search_with_an_empty_key_keeps_searxng_on_the_other_engines(
    tmp_path: Path, answers_file: Path
) -> None:
    instance = tmp_path / "instance"
    init(_with_brave(tmp_path, answers_file), instance)
    assert (instance / "secrets" / "brave_search_key").read_text(encoding="utf-8") == ""
    assert "`brave_search_key`" in (instance / "secrets" / "README.md").read_text(encoding="utf-8")
    assert "braveapi" not in _engines(instance)


def test_brave_search_with_a_key_turns_the_api_engine_on_and_opens_its_host(
    tmp_path: Path, answers_file: Path
) -> None:
    answers = _with_brave(tmp_path, answers_file)
    instance = tmp_path / "instance"
    init(answers, instance)
    (instance / "secrets" / "brave_search_key").write_text('fake-"key"\n', encoding="utf-8")
    init(answers, instance, force=True)
    engines = _engines(instance)
    assert engines["braveapi"]["api_key"] == 'fake-"key"'
    assert engines["braveapi"]["engine"] == "braveapi"
    assert engines["braveapi"]["inactive"] is False
    settings = yaml.safe_load((instance / "config" / "searxng" / "settings.yml").read_text(encoding="utf-8"))
    assert "braveapi" in settings["use_default_settings"]["engines"]["keep_only"]
    assert "api.search.brave.com" in (instance / "config" / "squid.conf").read_text(encoding="utf-8")
