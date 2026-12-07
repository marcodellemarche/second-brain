"""The deploy images: what the entry point is called, and what each Dockerfile must keep.

These are static checks on the files, not a build: building the images needs the network and the
upstream Hermes image, so what is worth asserting here is that the constraints we care about
(the pinned av, the sealed venv, no password login) are still written down.
"""

from __future__ import annotations

import importlib
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "templates" / "deploy"
GROUP = "hermes_agent.plugins"


def pyproject() -> dict[str, Any]:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)


def dockerfile(name: str) -> str:
    path = DEPLOY / name
    assert path.is_file(), f"{path} is missing"
    return path.read_text(encoding="utf-8")


def test_plugin_entry_point_is_declared() -> None:
    entry_points = pyproject()["project"]["entry-points"][GROUP]
    assert entry_points["brain-guard"] == "second_brain.guard.plugin:register"


def test_plugin_entry_point_resolves_to_a_callable() -> None:
    target = pyproject()["project"]["entry-points"][GROUP]["brain-guard"]
    module_name, _, attribute = target.partition(":")
    resolved = getattr(importlib.import_module(module_name), attribute)
    assert callable(resolved)


@pytest.mark.parametrize(
    "name", ["Dockerfile.hermes", "Dockerfile.brain", "Dockerfile.terminal", "Dockerfile.reader"]
)
def test_every_dockerfile_exists(name: str) -> None:
    assert dockerfile(name).strip()


def test_hermes_image_pins_the_hermes_version() -> None:
    text = dockerfile("Dockerfile.hermes")
    assert "FROM nousresearch/hermes-agent:v0.22.2" in text


def test_hermes_image_installs_into_the_sealed_venv() -> None:
    text = dockerfile("Dockerfile.hermes")
    # The venv has no pip of its own, so ensurepip comes first.
    assert "/opt/hermes/.venv/bin/python -m ensurepip" in text
    assert "/opt/hermes/.venv/bin/python -m pip install" in text
    for package in ("firecrawl-anydoc", "faster-whisper", "poppler-utils"):
        assert package in text


def test_hermes_image_installs_our_package_without_dependencies() -> None:
    # Hermes ships mcp 2.x and the guard needs only pydantic and pyyaml, which it already has.
    text = dockerfile("Dockerfile.hermes")
    assert "--no-deps /build" in text
    assert "pip install --no-cache-dir firecrawl-anydoc" in text


def test_hermes_image_does_not_bake_the_skills() -> None:
    # The skills are a read-only mount under /opt/data/skills/second-brain: a copy here would be a
    # second, unread source.
    text = dockerfile("Dockerfile.hermes")
    assert "COPY skills" not in text
    assert "/opt/second-brain/skills" not in text


def test_hermes_image_creates_the_terminal_cwd_it_checks() -> None:
    # Hermes looks at TERMINAL_CWD inside its own container, although the shell is elsewhere.
    assert "mkdir -p /workspace" in dockerfile("Dockerfile.hermes")


def test_hermes_image_creates_the_guard_dir_for_its_uid() -> None:
    # The named volume takes its initial owner from this directory.
    assert "chown 23001:23001 /guard" in dockerfile("Dockerfile.hermes")


def test_hermes_image_pins_av_below_19() -> None:
    assert '"av==18.1.0"' in dockerfile("Dockerfile.hermes")


def test_hermes_image_points_the_model_cache_at_the_baked_model() -> None:
    text = dockerfile("Dockerfile.hermes")
    assert "HF_HOME=/opt/models/hf" in text
    assert "COPY models/ /opt/models/hf/" in text


def test_terminal_image_is_key_only() -> None:
    text = dockerfile("Dockerfile.terminal")
    assert "PasswordAuthentication no" in text
    assert "PermitRootLogin no" in text
    assert "Port 2222" in text


def test_terminal_image_runs_sshd_as_the_agent_user() -> None:
    text = dockerfile("Dockerfile.terminal")
    # The tmpfs mounts of /home/agent and the workspace carry this uid, so it is fixed here.
    assert "--uid 1000" in text
    # The host key is mounted by the host operator: one made here would change at every rebuild.
    assert "ssh-keygen" not in text
    assert "agent_host_ed25519_key" not in text
    assert "mkdir -p /run/sshd /etc/ssh/authorized_keys" in text
    assert "'HostKey /etc/ssh/terminal_host_key'" in text
    assert "'PidFile none'" in text
    assert "'StrictModes no'" in text
    assert "'AuthorizedKeysFile /etc/ssh/authorized_keys/%u'" in text
    assert "USER agent" in text


def test_brain_image_serves_the_tools_by_default() -> None:
    text = dockerfile("Dockerfile.brain")
    assert "FROM python:3.12-slim" in text
    assert 'CMD ["python", "-m", "second_brain.tools.server"]' in text
    assert "git" in text
    assert "USER brain" in text


def test_brain_image_runs_as_uid_23002_in_a_shared_workdir() -> None:
    text = dockerfile("Dockerfile.brain")
    assert "--uid 23002" in text
    # Not the home: a container running as another uid has to be able to enter it.
    assert "WORKDIR /app" in text
    assert "WORKDIR /home/brain" not in text
    assert "chown 23002:23002 /data" in text
    assert "chown 23001:23001 /guard" in text


def test_the_reader_image_holds_only_its_package_and_the_locked_pdf_parser() -> None:
    text = dockerfile("Dockerfile.reader")
    with (ROOT / "uv.lock").open("rb") as handle:
        locked = next(package for package in tomllib.load(handle)["package"] if package["name"] == "pypdf")
    assert f'"pypdf=={locked["version"]}"' in text
    assert "COPY src/second_brain/reader /app/second_brain/reader" in text
    assert "COPY src /" not in text
    assert "USER reader" in text
