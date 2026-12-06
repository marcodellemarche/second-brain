"""The one sidecars process: which loops it runs, and that one loop ending stops them all."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from second_brain.sidecars.config import SidecarsConfig, SidecarsConfigError
from second_brain.sidecars.runner import Loop, LoopEnded, Runner, build_loops


def _config(tmp_path: Path, sections: str) -> SidecarsConfig:
    secret = tmp_path / "ingest.secret"
    secret.write_text("fake-ingest-secret\n", encoding="utf-8")
    path = tmp_path / "sidecars.yaml"
    path.write_text(
        f"""
vault_dir: {tmp_path}
webhook_base_url: http://hermes.invalid:8644/webhooks
route_secrets:
  ingest: {secret}
{sections}
""",
        encoding="utf-8",
    )
    return SidecarsConfig.from_yaml(path)


ALL_SECTIONS = """
vault_watcher: {}
call_router:
  watch_dir: calls
scheduler:
  schedule:
    timezone: Europe/Rome
    entries:
      - {name: digest, route: ingest, at: "07:00"}
  state_file: STATE
"""


def test_every_configured_section_is_a_loop(tmp_path: Path) -> None:
    config = _config(tmp_path, ALL_SECTIONS.replace("STATE", str(tmp_path / "state.json")))

    loops = build_loops(config, lambda _seconds: None)

    assert [loop.name for loop in loops] == ["vault_watcher", "call_router", "scheduler"]


def test_an_absent_section_does_not_run(tmp_path: Path) -> None:
    config = _config(tmp_path, "vault_watcher: {}\n")

    assert [loop.name for loop in build_loops(config, lambda _seconds: None)] == ["vault_watcher"]


def test_a_config_without_any_section_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SidecarsConfigError, match="nothing to run"):
        build_loops(_config(tmp_path, ""), lambda _seconds: None)


def test_the_loops_sleep_on_the_wait_they_are_given(tmp_path: Path) -> None:
    config = _config(tmp_path, "vault_watcher:\n  poll_seconds: 7\n")
    waits: list[float] = []
    [loop] = build_loops(config, lambda seconds: (waits.append(seconds), loop.stop()))

    loop.run()

    assert waits == [7]


class _Blocking:
    """A loop that runs until stopped, like the real ones."""

    def __init__(self, name: str) -> None:
        self.stopped = threading.Event()
        self.loop = Loop(name, self.stopped.wait, self.stopped.set)


def _crashing() -> None:
    raise RuntimeError("boom")


def test_a_crashing_loop_stops_the_others_and_the_run_fails() -> None:
    survivor = _Blocking("survivor")
    runner = Runner([survivor.loop, Loop("crasher", _crashing, lambda: None)], threading.Event())

    with pytest.raises(LoopEnded, match="crasher ended: RuntimeError"):
        runner.run()

    assert survivor.stopped.is_set()


def test_a_loop_that_returns_on_its_own_also_fails_the_run() -> None:
    survivor = _Blocking("survivor")
    runner = Runner([survivor.loop, Loop("quitter", lambda: None, lambda: None)], threading.Event())

    with pytest.raises(LoopEnded, match="quitter returned"):
        runner.run()

    assert survivor.stopped.is_set()


def test_a_stop_ends_every_loop_and_the_run_succeeds() -> None:
    first, second = _Blocking("first"), _Blocking("second")
    stopping = threading.Event()
    runner = Runner([first.loop, second.loop], stopping)
    threading.Timer(0.05, runner.stop).start()

    runner.run()

    assert first.stopped.is_set() and second.stopped.is_set()
    assert stopping.is_set()


def test_a_runner_needs_a_loop() -> None:
    with pytest.raises(ValueError, match="no loop"):
        Runner([], threading.Event())


def test_the_process_exits_cleanly_on_sigterm(tmp_path: Path) -> None:
    _config(tmp_path, "vault_watcher:\n  poll_seconds: 3600\n")
    env = {**os.environ, "SIDECARS_CONFIG": str(tmp_path / "sidecars.yaml")}
    process = subprocess.Popen(
        [sys.executable, "-m", "second_brain.sidecars"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 10
        assert process.stdout is not None
        while time.monotonic() < deadline:
            if b"running vault_watcher" in process.stdout.readline():
                break
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 0
    finally:
        process.kill()


def test_the_process_fails_without_a_usable_config(tmp_path: Path) -> None:
    env = {**os.environ, "SIDECARS_CONFIG": str(tmp_path / "missing.yaml")}

    result = subprocess.run(
        [sys.executable, "-m", "second_brain.sidecars"], env=env, capture_output=True, timeout=30
    )

    assert result.returncode != 0
    assert b"cannot read sidecars config" in result.stderr
