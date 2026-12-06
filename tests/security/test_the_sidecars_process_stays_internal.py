"""The one sidecars process reads the vault, so it never gets a way out or a secret it does not sign with.

An instance sidecar that needs the internet or a credential stays a service of its own: nothing it
declares reaches the shared process, and `sb check` fails a compose file that widened it by hand.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from second_brain.cli.answers import Answers
from second_brain.cli.check import static_checks
from second_brain.cli.init import init
from second_brain.ext import ExtensionSettings, SidecarContext, SidecarSpec

SAMPLE = Path(__file__).parent.parent / "cli" / "answers.sample.yaml"


def _feed(settings: ExtensionSettings, context: SidecarContext) -> list[SidecarSpec]:
    return [
        SidecarSpec(
            name="feed",
            command=["python", "-m", "example_instance.feed"],
            hosts=["feed.example.test"],
            credentials=["feed_token"],
            webhook=True,
            data=True,
        )
    ]


class _EntryPoint:
    name = "example"

    def load(self) -> Callable[..., list[SidecarSpec]]:
        return _feed


@pytest.fixture
def instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("second_brain.sidecars.extension.entry_points", lambda group: [_EntryPoint()])
    raw = yaml.safe_load(SAMPLE.read_text(encoding="utf-8"))
    raw["vault_dir"] = str(tmp_path / "vault")
    raw["media_dir"] = str(tmp_path / "media")
    raw["archive_dir"] = str(tmp_path / "archive")
    raw["tools"]["extensions"] = {"example": {}}
    answers_file = tmp_path / "answers.yaml"
    answers_file.write_text(yaml.safe_dump(raw), encoding="utf-8")
    directory = tmp_path / "instance"
    init(Answers.from_yaml(answers_file), directory)
    return directory


def _services(instance: Path) -> dict[str, Any]:
    return yaml.safe_load((instance / "compose.yaml").read_text(encoding="utf-8"))["services"]


def _check(instance: Path) -> tuple[str, str]:
    result = next(result for result in static_checks(instance) if result.name == "compose.sidecars")
    return result.status, result.reason


def test_an_instance_sidecar_with_hosts_and_secrets_does_not_widen_the_shared_process(instance: Path) -> None:
    services = _services(instance)
    shared = services["sidecars"]
    assert shared["networks"] == ["internal"]
    assert not {"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"} & set(shared["environment"])
    assert sorted(shared["secrets"]) == ["webhook_ingest", "webhook_schedule"]
    assert "/vault:ro" in " ".join(shared["volumes"])
    # What the instance sidecar asked for, it got in a container of its own.
    assert "egress-net" in services["feed"]["networks"]
    assert "feed_token" in services["feed"]["secrets"]
    assert not [mount for mount in services["feed"]["volumes"] if mount.endswith(":/vault:ro")]
    assert _check(instance)[0] == "pass"


@pytest.mark.parametrize(
    ("widen", "expected"),
    [
        (lambda service: service["networks"].append("egress-net"), "not on internal alone"),
        (lambda service: service["environment"].update(HTTPS_PROXY="http://egress:3128"), "egress proxy"),
        (lambda service: service["secrets"].append("tools_token"), "tools_token"),
        (lambda service: service["secrets"].append("feed_token"), "feed_token"),
        (lambda service: service.pop("init"), "without init"),
    ],
)
def test_a_widened_sidecars_service_fails_the_check(
    instance: Path, widen: Callable[[dict[str, Any]], object], expected: str
) -> None:
    path = instance / "compose.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    widen(data["services"]["sidecars"])
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    status, reason = _check(instance)

    assert status == "fail"
    assert expected in reason


def test_a_compose_without_the_sidecars_service_fails_the_check(instance: Path) -> None:
    path = instance / "compose.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    del data["services"]["sidecars"]
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    assert _check(instance)[0] == "fail"
