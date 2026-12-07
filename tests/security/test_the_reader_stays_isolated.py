"""The reader parses hostile content and talks to the internet, so it holds nothing worth taking.

`sb init` gives it no secret, no volume and no seat on the network Hermes and the gate share, and
`sb check` fails a compose file that changed any of that by hand, or that lets anyone but brain-tools
reach it.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from second_brain.cli.answers import Answers, ReaderAnswers
from second_brain.cli.check import live_checks, static_checks
from second_brain.cli.init import init

SAMPLE = Path(__file__).parent.parent / "cli" / "answers.sample.yaml"


def _instance(tmp_path: Path, reader: bool | dict[str, Any]) -> Path:
    raw = yaml.safe_load(SAMPLE.read_text(encoding="utf-8"))
    raw["vault_dir"] = str(tmp_path / "vault")
    raw["media_dir"] = str(tmp_path / "media")
    raw["archive_dir"] = str(tmp_path / "archive")
    raw["tools"]["reader"] = reader
    answers_file = tmp_path / "answers.yaml"
    answers_file.write_text(yaml.safe_dump(raw), encoding="utf-8")
    directory = tmp_path / "instance"
    init(Answers.from_yaml(answers_file), directory)
    return directory


@pytest.fixture
def instance(tmp_path: Path) -> Path:
    return _instance(tmp_path, reader=True)


def _compose(instance: Path) -> dict[str, Any]:
    return yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))


def _edit(instance: Path, mutate: Callable[[dict[str, Any]], None]) -> None:
    data = _compose(instance)
    mutate(data)
    (instance / "compose.yaml").write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _check(instance: Path) -> tuple[str, str]:
    result = next(result for result in static_checks(instance) if result.name == "compose.reader")
    return result.status, result.reason


def test_the_rendered_reader_holds_nothing_and_sits_beside_brain_tools_only(instance: Path) -> None:
    compose = _compose(instance)
    reader = compose["services"]["reader"]
    assert reader["networks"] == ["reader-link", "reader-net"]
    assert "secrets" not in reader and "volumes" not in reader
    assert reader["read_only"] is True and reader["init"] is True
    assert reader["cap_drop"] == ["ALL"]
    assert not {"HTTP_PROXY", "HTTPS_PROXY"} & set(reader.get("environment", {}))
    assert compose["networks"]["reader-link"] == {"internal": True}
    on_link = {name for name, service in compose["services"].items() if "reader-link" in service["networks"]}
    assert on_link == {"reader", "brain-tools"}
    assert "reader-link" not in compose["services"]["hermes"]["networks"]
    assert _check(instance)[0] == "pass"


def test_brain_tools_and_the_guard_get_the_two_tools(instance: Path) -> None:
    tools = yaml.safe_load((instance / "config/brain-tools.yaml").read_text(encoding="utf-8"))
    assert tools["reader"]["url"] == "http://reader:8790"
    guard = yaml.safe_load((instance / "config/brain-guard.yaml").read_text(encoding="utf-8"))
    assert guard["mcp_tools"]["read_link"]["user_urls_only"] is True
    assert guard["mcp_tools"]["read_document"]["attachment"] is True
    assert guard["attachment_inbox"] == "/attachments"


def test_no_reader_means_no_reader_anywhere(tmp_path: Path) -> None:
    instance = _instance(tmp_path, reader=False)
    compose = _compose(instance)
    assert "reader" not in compose["services"]
    assert not {"reader-link", "reader-net"} & set(compose["networks"])
    assert "reader" not in yaml.safe_load((instance / "config/brain-tools.yaml").read_text(encoding="utf-8"))
    assert _check(instance)[0] == "pass"


@pytest.mark.parametrize(
    ("mutate", "said"),
    [
        (lambda data: data["services"]["reader"]["networks"].append("internal"), "internal"),
        (lambda data: data["services"]["reader"]["networks"].append("egress-net"), "egress-net"),
        (lambda data: data["services"]["reader"].update(secrets=["tools_token"]), "secrets"),
        (lambda data: data["services"]["reader"].update(volumes=["data:/data"]), "volumes"),
        (lambda data: data["services"]["reader"].update(read_only=False), "read-only"),
        (lambda data: data["services"]["reader"].pop("init"), "init"),
        (lambda data: data["services"]["reader"].update(cap_drop=[]), "capabilities"),
        (lambda data: data["services"]["reader"].update(security_opt=[]), "privileges"),
        (lambda data: data["services"]["hermes"]["networks"].append("reader-link"), "hermes"),
        (lambda data: data["networks"]["reader-link"].update(internal=False), "internal: true"),
        (lambda data: data["services"]["brain-tools"]["networks"].pop("reader-link"), "nobody"),
        (lambda data: data["networks"]["reader-net"].pop("enable_ipv6"), "enable_ipv6: false"),
        (lambda data: data["networks"]["reader-net"].update(enable_ipv6=True), "enable_ipv6: false"),
    ],
)
def test_sb_check_fails_a_reader_widened_by_hand(instance: Path, mutate, said: str) -> None:
    _edit(instance, mutate)
    status, reason = _check(instance)
    assert status == "fail"
    assert said in reason


def test_sb_check_fails_when_the_tools_expect_a_reader_that_is_not_there(instance: Path) -> None:
    _edit(instance, lambda data: data["services"].pop("reader"))
    status, reason = _check(instance)
    assert status == "fail" and "no reader service" in reason


def _runner(codes: dict[str, int]):
    def run(argv):
        joined = " ".join(argv)
        code = next((value for marker, value in codes.items() if marker in joined), 0)
        stdout = "" if "ps" not in argv else '{"Service":"reader","State":"running","Health":"healthy"}\n'
        return subprocess.CompletedProcess(list(argv), code, stdout=stdout, stderr="")

    return run


def _live(instance: Path, codes: dict[str, int]) -> tuple[str, str]:
    results = live_checks(instance, runner=_runner(codes), docker="docker")
    result = next(result for result in results if result.name == "live.reader")
    return result.status, result.reason


def test_live_the_reader_is_reached_by_brain_tools_and_not_by_hermes(instance: Path) -> None:
    assert (
        _live(
            instance,
            {"exec -T hermes": 3, "exec -T reader": 3},
        )[0]
        == "pass"
    )


def test_live_fails_when_hermes_can_reach_the_reader(instance: Path) -> None:
    status, reason = _live(instance, {})
    assert status == "fail" and "hermes can reach the reader" in reason


def test_live_fails_when_brain_tools_cannot_reach_the_reader(instance: Path) -> None:
    status, reason = _live(
        instance,
        {"exec -T brain-tools": 3},
    )
    assert status == "fail" and "cannot reach" in reason


def test_live_is_skipped_without_a_reader(tmp_path: Path) -> None:
    status, _ = _live(_instance(tmp_path, reader=False), {})
    assert status == "skip"


def test_the_brain_s_own_addresses_reach_the_reader(tmp_path: Path) -> None:
    instance = _instance(tmp_path, {"blocked": ["203.0.113.7", "home.example.net"]})
    reader = _compose(instance)["services"]["reader"]
    assert reader["environment"]["READER_BLOCKED"] == "203.0.113.7,home.example.net"
    assert _compose(instance)["networks"]["reader-net"]["enable_ipv6"] is False


@pytest.mark.parametrize("entry", ["not a host!", "a,b"])
def test_a_bad_own_address_is_refused_by_the_answers(tmp_path: Path, entry: str) -> None:
    with pytest.raises(ValueError):
        ReaderAnswers(blocked=[entry])


def _status(instance: Path, name: str) -> tuple[str, str]:
    result = next(result for result in static_checks(instance) if result.name == name)
    return result.status, result.reason


def test_the_tool_server_listens_only_on_its_fixed_internal_address(instance: Path) -> None:
    compose = _compose(instance)
    assert compose["networks"]["internal"]["ipam"]["config"] == [
        {"subnet": "172.30.250.0/24", "ip_range": "172.30.250.128/25"}
    ]
    brain_tools = compose["services"]["brain-tools"]
    assert brain_tools["networks"]["internal"] == {"ipv4_address": "172.30.250.10"}
    assert "172.30.250.10',8765" in " ".join(brain_tools["healthcheck"]["test"])
    tools = yaml.safe_load((instance / "config/brain-tools.yaml").read_text(encoding="utf-8"))
    assert tools["listen"] == {"host": "172.30.250.10", "port": 8765}
    assert _status(instance, "tools.listen")[0] == "pass"


@pytest.mark.parametrize("host", ["0.0.0.0", "172.30.250.11"])
def test_sb_check_fails_a_tool_server_open_on_the_reader_s_network(instance: Path, host: str) -> None:
    path = instance / "config/brain-tools.yaml"
    tools = yaml.safe_load(path.read_text(encoding="utf-8"))
    tools["listen"] = {"host": host, "port": 8765}
    path.write_text(yaml.safe_dump(tools), encoding="utf-8")
    status, reason = _status(instance, "tools.listen")
    assert status == "fail" and "reader-link" in reason


def test_without_a_reader_the_tool_server_keeps_listening_on_the_internal_network(tmp_path: Path) -> None:
    instance = _instance(tmp_path, reader=False)
    tools = yaml.safe_load((instance / "config/brain-tools.yaml").read_text(encoding="utf-8"))
    assert tools["listen"] == {"host": "0.0.0.0", "port": 8765}
    assert "ipam" not in _compose(instance)["networks"]["internal"]


@pytest.mark.parametrize("subnet", ["8.8.8.0/24", "172.30.250.0/28", "fd00::/64", "not a subnet"])
def test_the_internal_subnet_must_be_private_and_wide_enough(tmp_path: Path, subnet: str) -> None:
    raw = yaml.safe_load(SAMPLE.read_text(encoding="utf-8"))
    raw["internal_subnet"] = subnet
    with pytest.raises(ValueError):
        Answers.model_validate(raw)


def test_live_fails_when_the_reader_can_open_the_tool_server(instance: Path) -> None:
    status, reason = _live(instance, {"exec -T hermes": 3})
    assert status == "fail" and "tool server" in reason
