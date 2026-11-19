"""
Instance caps under concurrency (swarm_manager/reservations.py).

The caps rely on a Lua script running as one step inside Redis, which only a
real Redis can show, so these tests need one. They use SWARM_TEST_REDIS_URL
(default redis://localhost:6379/15) and are skipped when it isn't reachable,
for example:

    docker run -d --rm -p 6379:6379 redis:7-alpine

Every key gets a unique prefix and only those keys are deleted afterwards.
"""
import os
import threading
import time
import uuid

import pytest

redis = pytest.importorskip("redis")

import swarm_manager.manager as manager
from docker.errors import NotFound
from swarm_manager.interface import CapacityError, InstanceStartupError
from swarm_manager.reservations import RECONCILE_GRACE_SECONDS, Reservations

REDIS_URL = os.environ.get("SWARM_TEST_REDIS_URL", "redis://localhost:6379/15")


@pytest.fixture(scope="module")
def redis_client():
    client = redis.Redis.from_url(REDIS_URL, socket_connect_timeout=1)
    try:
        client.ping()
    except redis.exceptions.RedisError:
        pytest.skip(f"no Redis at {REDIS_URL}")
    yield client
    client.close()


@pytest.fixture
def store(redis_client):
    prefix = f"test_{uuid.uuid4().hex}_"
    yield Reservations(redis_client, prefix)
    for key in redis_client.scan_iter(f"{prefix}*"):
        redis_client.delete(key)


def name(challenge, team):
    return manager.service_name_for(challenge, team)


# --- Reservations on their own ------------------------------------------------

def test_team_cap_refuses_with_the_team_message(store):
    for chal in (1, 2, 3):
        assert store.reserve(name(chal, 7), 7, global_cap=100, team_cap=3) is True
    with pytest.raises(CapacityError, match="your team already has 3/3"):
        store.reserve(name(4, 7), 7, global_cap=100, team_cap=3)


def test_global_cap_refuses_with_the_cluster_message(store):
    for team in (1, 2):
        store.reserve(name(1, team), team, global_cap=2, team_cap=3)
    with pytest.raises(CapacityError, match=r"cluster is at capacity \(2/2"):
        store.reserve(name(1, 3), 3, global_cap=2, team_cap=3)


def test_second_click_for_the_same_instance_takes_no_extra_slot(store):
    assert store.reserve(name(1, 7), 7, global_cap=1, team_cap=1) is True
    assert store.reserve(name(1, 7), 7, global_cap=1, team_cap=1) is False


def test_release_frees_the_slot(store):
    store.reserve(name(1, 7), 7, global_cap=1, team_cap=1)
    store.release(name(1, 7), 7)
    assert store.reserve(name(2, 8), 8, global_cap=1, team_cap=1) is True


def test_concurrent_reservations_never_pass_the_caps(store):
    results = []
    barrier = threading.Barrier(40)

    def take(team):
        barrier.wait()
        try:
            store.reserve(name(1, team), team, global_cap=20, team_cap=3)
            results.append("ok")
        except CapacityError:
            results.append("refused")

    threads = [threading.Thread(target=take, args=(team,)) for team in range(1, 41)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results.count("ok") == 20
    assert results.count("refused") == 20


def test_reconcile_drops_old_slots_without_a_service(store):
    store.reserve(name(1, 7), 7, global_cap=10, team_cap=3)

    later = time.time() + RECONCILE_GRACE_SECONDS + 1
    assert store.reconcile({}, now=later) == (1, 0)
    # The team's slot went too: the team can use all 3 again.
    for chal in (2, 3, 4):
        store.reserve(name(chal, 7), 7, global_cap=10, team_cap=3)


def test_reconcile_keeps_recent_slots_still_being_created(store):
    store.reserve(name(1, 7), 7, global_cap=1, team_cap=1)
    assert store.reconcile({}) == (0, 0)
    with pytest.raises(CapacityError):
        store.reserve(name(1, 8), 8, global_cap=1, team_cap=1)


def test_reconcile_adds_services_redis_lost(store):
    assert store.reconcile({name(1, 7): "7", name(2, 7): "7"}) == (0, 2)
    with pytest.raises(CapacityError, match="2/2"):
        store.reserve(name(3, 7), 7, global_cap=10, team_cap=2)


def test_ensure_synced_rebuilds_only_when_redis_lost_its_data(store, redis_client):
    calls = []

    def live():
        calls.append(1)
        return {name(1, 7): "7"}

    store.ensure_synced(live)
    store.ensure_synced(live)
    assert len(calls) == 1

    for key in redis_client.scan_iter(f"{store._slots_key.rsplit('swarm:', 1)[0]}*"):
        redis_client.delete(key)  # what a Redis restart without persistence does
    store.ensure_synced(live)
    assert len(calls) == 2


def test_unreachable_redis_is_a_runtime_error():
    dead = Reservations(redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.5))
    with pytest.raises(RuntimeError, match="Could not reach Redis"):
        dead.reserve(name(1, 1), 1, global_cap=1, team_cap=1)


# --- Wired into spawn() and stop() --------------------------------------------

class FakeService:
    def __init__(self, store, service_name, labels, state):
        self._store = store
        self.name = self.id = service_name
        self.attrs = {"Spec": {"Labels": labels}}
        self.state = state

    def tasks(self):
        return [{"CreatedAt": "1", "Status": {"State": self.state}}]

    def remove(self):
        self._store.pop(self.name, None)


class FakeDocker:
    def __init__(self, task_state="running"):
        self.store = {}
        self.task_state = task_state
        self.services = self

    def get(self, service_name):
        if service_name in self.store:
            return self.store[service_name]
        raise NotFound("not found")

    def list(self, filters):
        key = filters["label"]
        if "=" in key:
            k, v = key.split("=", 1)
            return [s for s in self.store.values() if s.attrs["Spec"]["Labels"].get(k) == v]
        return [s for s in self.store.values() if key in s.attrs["Spec"]["Labels"]]

    def create(self, **kw):
        service = FakeService(self.store, kw["name"], kw["labels"], self.task_state)
        self.store[kw["name"]] = service
        return service


@pytest.fixture
def wired(store, monkeypatch):
    docker = FakeDocker()
    monkeypatch.setattr(manager, "_client", lambda: docker)
    monkeypatch.setattr(manager, "create_team_network", lambda team_id: f"net-team-{team_id}")
    monkeypatch.setattr(manager, "remove_team_network_if_unused", lambda team_id: None)
    monkeypatch.setattr(manager, "_wait_until_routed", lambda *a, **k: None)
    monkeypatch.setattr(manager, "_wait_until_service_gone", lambda *a, **k: None)
    monkeypatch.setattr(manager.time, "sleep", lambda _: None)
    monkeypatch.setattr(manager, "MAX_CONCURRENT_INSTANCES", 1)
    monkeypatch.setattr(manager, "MAX_INSTANCES_PER_TEAM", 1)
    manager.configure_reservations(lambda: store)
    yield docker
    manager.configure_reservations(None)


def spawn(challenge, team):
    return manager.spawn(challenge_id=challenge, team_id=team, image="x",
                         container_port=80, ttl_seconds=600)


def test_failed_spawn_releases_its_slot(wired):
    wired.task_state = "failed"
    with pytest.raises(InstanceStartupError):
        spawn(1, 7)

    wired.task_state = "running"
    spawn(2, 8)  # the cap of 1 is free again


def test_stop_releases_the_slot(wired):
    spawn(1, 7)
    with pytest.raises(CapacityError):
        spawn(1, 8)
    manager.stop(name(1, 7))
    spawn(1, 8)


def test_spawning_an_existing_instance_takes_no_slot(wired):
    spawn(1, 7)
    spawn(1, 7)  # same instance again: returned as-is, no second slot needed
    assert len(wired.store) == 1


def test_first_spawn_counts_services_already_running(wired):
    # Redis is empty but Docker already runs an instance (e.g. Redis restarted).
    wired.create(name="chal-9-team-9", labels={manager.LABEL_TEAM_ID: "9"})
    with pytest.raises(CapacityError, match="cluster is at capacity"):
        spawn(1, 7)
