import pytest

import swarm_manager.manager as manager
from swarm_manager.interface import InstanceStartupError, InstanceStatus


class FakeService:
    name = "chal-1-team-1"

    def __init__(self, states):
        self._states = iter(states)
        self._state = next(self._states)

    def tasks(self):
        state = self._state
        try:
            self._state = next(self._states)
        except StopIteration:
            pass
        return [
            {
                "CreatedAt": "2026-10-06T00:00:01Z",
                "Status": {"State": state},
            }
        ]


def test_wait_until_service_running_returns_when_task_is_running(monkeypatch):
    service = FakeService(["pending", "starting", "running"])
    sleeps = []
    monkeypatch.setattr(manager.time, "sleep", sleeps.append)

    manager._wait_until_service_running(service, timeout=1)

    assert sleeps == [0.5, 0.5]


def test_wait_until_service_running_accepts_ready_state(monkeypatch):
    # Swarm's real order: preparing -> ready -> starting -> running.
    service = FakeService(["preparing", "ready", "starting", "running"])
    monkeypatch.setattr(manager.time, "sleep", lambda _: None)

    manager._wait_until_service_running(service, timeout=1)


def test_wait_until_service_running_fails_for_terminal_task():
    service = FakeService(["failed"])

    with pytest.raises(InstanceStartupError, match="could not start"):
        manager._wait_until_service_running(service, timeout=1)


def test_wait_until_service_running_times_out(monkeypatch):
    service = FakeService(["pending"])
    clock = iter([0, 0, 2])
    monkeypatch.setattr(manager.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(manager.time, "sleep", lambda _: None)

    with pytest.raises(InstanceStartupError, match="too long to start"):
        manager._wait_until_service_running(service, timeout=1)


def test_startup_grace_period_is_three_seconds():
    assert manager.STARTUP_GRACE_SECONDS == 3
    assert manager._TASK_STATE_MAP["running"] == InstanceStatus.RUNNING
