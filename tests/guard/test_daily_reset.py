import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from second_brain.guard.daily_reset import DailyReset, crossed, last_boundary

ZONE = ZoneInfo("Europe/Lisbon")


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=ZONE)


def test_last_boundary_is_today_after_the_hour_and_yesterday_before() -> None:
    assert last_boundary(at(6, 9), 4) == at(6, 4)
    assert last_boundary(at(6, 3), 4) == at(5, 4)


def test_crossed_only_when_a_boundary_lies_between_two_messages() -> None:
    assert crossed(at(5, 23), at(6, 9), 4)
    assert not crossed(at(6, 5), at(6, 9), 4)
    assert not crossed(at(6, 1), at(6, 3), 4)
    assert crossed(at(1, 10), at(6, 3), 4)
    assert not crossed(None, at(6, 9), 4)


@dataclass
class FakeEvent:
    source: Any
    text: str = "ciao"


@dataclass
class FakeGateway:
    updated_at: datetime | None = None
    running: bool = False
    resets: list[FakeEvent] = field(default_factory=list)

    def __post_init__(self) -> None:
        entry = SimpleNamespace(updated_at=self.updated_at)
        self.session_store = SimpleNamespace(_entries={"key": entry})

    def _session_key_for_source(self, _source: Any) -> str:
        return "key"

    def _is_session_running(self, _key: str) -> bool:
        return self.running

    async def _handle_reset_command(self, event: FakeEvent) -> str:
        self.resets.append(event)
        return "new session"


def run(reset: DailyReset, event: FakeEvent, gateway: FakeGateway) -> None:
    asyncio.run(reset(event=event, gateway=gateway))


def test_a_message_after_the_hour_resets_a_conversation_from_yesterday() -> None:
    gateway = FakeGateway(updated_at=datetime(2020, 1, 1, tzinfo=ZONE))
    run(DailyReset(4, "Europe/Lisbon", ("owner",)), FakeEvent(SimpleNamespace(user_id="owner")), gateway)
    assert len(gateway.resets) == 1
    assert gateway.resets[0].text == ""


def test_a_second_message_the_same_day_does_not_reset_again() -> None:
    gateway = FakeGateway(updated_at=datetime(2020, 1, 1, tzinfo=ZONE))
    reset = DailyReset(4, "Europe/Lisbon", ("owner",))
    event = FakeEvent(SimpleNamespace(user_id="owner"))
    run(reset, event, gateway)
    run(reset, event, gateway)
    assert len(gateway.resets) == 1


def test_a_naive_store_time_is_read_in_the_owner_zone() -> None:
    gateway = FakeGateway(updated_at=datetime(2020, 1, 1))
    run(DailyReset(4, "Europe/Lisbon", ("owner",)), FakeEvent(SimpleNamespace(user_id="owner")), gateway)
    assert len(gateway.resets) == 1


def test_no_reset_for_someone_else_a_command_or_a_running_turn() -> None:
    old = datetime(2020, 1, 1, tzinfo=ZONE)
    stranger = FakeGateway(updated_at=old)
    run(DailyReset(4, "Europe/Lisbon", ("owner",)), FakeEvent(SimpleNamespace(user_id="other")), stranger)
    command = FakeGateway(updated_at=old)
    run(
        DailyReset(4, "Europe/Lisbon", ("owner",)),
        FakeEvent(SimpleNamespace(user_id="owner"), "/new"),
        command,
    )
    busy = FakeGateway(updated_at=old, running=True)
    run(DailyReset(4, "Europe/Lisbon", ("owner",)), FakeEvent(SimpleNamespace(user_id="owner")), busy)
    assert stranger.resets == command.resets == busy.resets == []


def test_a_failing_gateway_never_breaks_dispatch() -> None:
    class Broken(FakeGateway):
        def _session_key_for_source(self, _source: Any) -> str:
            raise RuntimeError("boom")

    run(DailyReset(4, "Europe/Lisbon", ("owner",)), FakeEvent(SimpleNamespace(user_id="owner")), Broken())


def test_a_group_conversation_is_never_reset() -> None:
    gateway = FakeGateway(updated_at=datetime(2020, 1, 1, tzinfo=ZONE))
    source = SimpleNamespace(user_id="owner", chat_type="group")
    run(DailyReset(4, "Europe/Lisbon", ("owner",)), FakeEvent(source), gateway)
    assert gateway.resets == []
