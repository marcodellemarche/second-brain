"""Run every configured sidecar in one process, one thread each.

A sidecar whose section is absent from the config does not run. When one loop ends for any reason
other than a stop, the others are stopped too and the process exits with an error: Docker restarts
the whole container, instead of leaving a container that is up with one of its loops gone.
"""

from __future__ import annotations

import logging
import queue
import signal
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from second_brain.sidecars.call_router import CallRouter
from second_brain.sidecars.config import SidecarsConfig, SidecarsConfigError
from second_brain.sidecars.scheduler import Scheduler
from second_brain.sidecars.vault_watcher import VaultWatcher

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Loop:
    """One sidecar: `run` blocks until `stop` is called."""

    name: str
    run: Callable[[], None]
    stop: Callable[[], None]


class LoopEnded(RuntimeError):
    """A loop returned or raised while nobody asked it to stop."""


def build_loops(config: SidecarsConfig, wait: Callable[[float], object]) -> list[Loop]:
    """The loops of the sections the config has. `wait` is their sleep, so a stop wakes them up."""
    loops: list[Loop] = []
    if config.vault_watcher is not None:
        section = config.vault_watcher
        watcher = VaultWatcher(
            config.vault_dir,
            ignore=section.ignore,
            quiet_seconds=section.quiet_seconds,
            send=config.sender(section.route),
            brain_email=section.brain_email,
            poll_seconds=section.poll_seconds,
            skip_dirs=[config.call_router.watch_dir] if config.call_router is not None else [],
            sleep=wait,
        )
        loops.append(Loop("vault_watcher", watcher.run_forever, watcher.stop))
    if config.call_router is not None:
        section = config.call_router
        router = CallRouter(
            section.resolved_watch_dir(config.vault_dir),
            section.rules,
            send=config.sender(section.route),
            poll_seconds=section.poll_seconds,
            settle_seconds=section.settle_seconds,
            sleep=wait,
        )
        loops.append(Loop("call_router", router.run_forever, router.stop))
    if config.scheduler is not None:
        section = config.scheduler
        routes = {entry.route for entry in section.schedule.entries}
        scheduler = Scheduler(
            section.schedule,
            {route: config.sender(route) for route in routes},
            state_file=section.state_file,
            poll_seconds=section.poll_seconds,
            sleep=wait,
        )
        loops.append(Loop("scheduler", scheduler.run_forever, scheduler.stop))
    if not loops:
        raise SidecarsConfigError("the sidecars config has no section, so there is nothing to run")
    return loops


class Runner:
    """Run the loops until a stop, or until one of them ends on its own."""

    def __init__(self, loops: Sequence[Loop], stopping: threading.Event) -> None:
        if not loops:
            raise ValueError("no loop to run")
        self._loops = list(loops)
        self._stopping = stopping
        self._ended: queue.SimpleQueue[tuple[str, BaseException | None]] = queue.SimpleQueue()

    @property
    def loops(self) -> list[Loop]:
        return list(self._loops)

    def stop(self) -> None:
        self._stopping.set()
        for loop in self._loops:
            loop.stop()

    def run(self) -> None:
        """Block until a stop or until one loop ends; raise `LoopEnded` in the second case."""
        threads = [
            threading.Thread(target=self._run_one, args=(loop,), name=loop.name) for loop in self._loops
        ]
        for thread in threads:
            thread.start()
        name, error = self._next_ended()
        unexpected = not self._stopping.is_set()
        self.stop()
        for thread in threads:
            thread.join()
        if unexpected:
            raise LoopEnded(f"{name} ended: {error!r}" if error is not None else f"{name} returned")

    def _next_ended(self) -> tuple[str, BaseException | None]:
        # A short timeout, so the main thread keeps getting back to the interpreter, where the
        # SIGTERM handler runs.
        while True:
            try:
                return self._ended.get(timeout=0.5)
            except queue.Empty:
                continue

    def _run_one(self, loop: Loop) -> None:
        try:
            loop.run()
        except BaseException as exc:
            log.exception("%s crashed", loop.name)
            self._ended.put((loop.name, exc))
        else:
            self._ended.put((loop.name, None))


def main() -> int:  # pragma: no cover - process entry point
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(threadName)s %(message)s")
    stopping = threading.Event()
    runner = Runner(build_loops(SidecarsConfig.load(), stopping.wait), stopping)
    log.info("running %s", ", ".join(loop.name for loop in runner.loops))

    def _stop(*_args: object) -> None:
        runner.stop()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        runner.run()
    except LoopEnded as exc:
        log.error("stopping every sidecar: %s", exc)
        return 1
    return 0


__all__ = ["Loop", "LoopEnded", "Runner", "build_loops", "main"]
