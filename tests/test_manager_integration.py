"""
Integration tests for swarm_manager/manager.py - hit a real Docker daemon
in Swarm mode. Spawned services join ROUTING_NETWORK (see network.py) so
Traefik can reach them, but nothing here requires Traefik's own service to
exist - only that the shared network itself is reachable.

Run manually with: pytest tests/test_manager_integration.py -v
"""

import time

import docker
import pytest

import swarm_manager.manager as manager
from swarm_manager.interface import CapacityError, InstanceStatus
from swarm_manager.manager import service_name_for, spawn, status, stop, list_instances
from swarm_manager.network import ROUTING_NETWORK, network_name_for_team


def _swarm_available() -> bool:
    try:
        client = docker.from_env()
        client.ping()
        return True
    except Exception:
        return False


requires_swarm = pytest.mark.skipif(
    not _swarm_available(),
    reason="requires a running Docker Swarm (Docker Desktop with Swarm mode initialized)",
)

TEST_IMAGE = "traefik/whoami"


@pytest.fixture
def client():
    return docker.from_env()


@requires_swarm
def test_spawn_then_stop_single_instance(client):
    team_id, challenge_id = 8001, 1
    service_name = service_name_for(challenge_id, team_id)
    try:
        info = spawn(challenge_id, team_id, TEST_IMAGE, container_port=80, ttl_seconds=3600)

        assert info.service_name == service_name
        assert info.status in (InstanceStatus.STARTING, InstanceStatus.RUNNING)
        assert info.expires_at > info.started_at

        fetched = status(service_name)
        assert fetched is not None
        assert fetched.service_id == info.service_id
    finally:
        stop(service_name)


@requires_swarm
def test_spawn_joins_both_team_and_routing_network(client):
    """
    Spawned services must join two networks: their team's isolation
    network (so teammates share it, other teams don't) and the permanent
    shared ROUTING_NETWORK (so Traefik can reach them without ever needing
    its own service spec - and therefore its own restart - touched).
    """
    team_id, challenge_id = 8006, 1
    service_name = service_name_for(challenge_id, team_id)
    try:
        spawn(challenge_id, team_id, TEST_IMAGE, container_port=80, ttl_seconds=3600)

        service = client.services.get(service_name)
        network_ids = {n["Target"] for n in service.attrs["Spec"]["TaskTemplate"]["Networks"]}
        network_names = {client.networks.get(nid).name for nid in network_ids}

        assert network_name_for_team(team_id) in network_names
        assert ROUTING_NETWORK in network_names
    finally:
        stop(service_name)


@requires_swarm
def test_spawn_is_idempotent(client):
    team_id, challenge_id = 8002, 1
    service_name = service_name_for(challenge_id, team_id)
    try:
        first = spawn(challenge_id, team_id, TEST_IMAGE, container_port=80, ttl_seconds=3600)
        second = spawn(challenge_id, team_id, TEST_IMAGE, container_port=80, ttl_seconds=3600)

        assert first.service_id == second.service_id
        matches = client.services.list(filters={"name": service_name})
        assert len(matches) == 1
    finally:
        stop(service_name)


@requires_swarm
def test_status_returns_none_for_unknown_service():
    assert status("no-such-service") is None


@requires_swarm
def test_stop_is_safe_when_service_never_existed():
    stop("no-such-service")


@requires_swarm
def test_network_survives_until_teams_last_instance_stops(client):
    """
    Regression test for the team-network-sharing design: stop() must only
    remove a team's network once none of their instances are left, not on
    every stop(). Spawns two challenges for one team, stops one, checks the
    network is still there, stops the other, checks it's gone.
    """
    team_id = 8003
    service_a = service_name_for(1, team_id)
    service_b = service_name_for(2, team_id)
    network_name = network_name_for_team(team_id)

    try:
        spawn(1, team_id, TEST_IMAGE, container_port=80, ttl_seconds=3600)
        spawn(2, team_id, TEST_IMAGE, container_port=80, ttl_seconds=3600)

        stop(service_a)
        assert client.networks.get(network_name) is not None

        stop(service_b)
        _assert_network_eventually_gone(client, network_name)
    finally:
        stop(service_a)
        stop(service_b)


def _assert_network_eventually_gone(client, network_name: str, timeout: float = 10.0) -> None:
    """
    stop()'s network cleanup only guarantees the daemon's removal endpoint
    reported success - a separate, immediately-following get() call isn't
    guaranteed to observe that yet (same Docker Desktop consistency lag
    covered in test_network_integration.py). Give it a short grace window.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            client.networks.get(network_name)
        except docker.errors.NotFound:
            return
        time.sleep(0.5)

    pytest.fail(f"network {network_name!r} still visible {timeout}s after removal")


@requires_swarm
def test_list_instances_filters_by_team(client):
    team_a, team_b = 8004, 8005
    service_a = service_name_for(1, team_a)
    service_b = service_name_for(1, team_b)

    try:
        spawn(1, team_a, TEST_IMAGE, container_port=80, ttl_seconds=3600)
        spawn(1, team_b, TEST_IMAGE, container_port=80, ttl_seconds=3600)

        team_a_only = list_instances(team_id=team_a)
        assert [i.service_name for i in team_a_only] == [service_a]

        team_b_only = list_instances(team_id=team_b)
        assert [i.service_name for i in team_b_only] == [service_b]
    finally:
        stop(service_a)
        stop(service_b)


@requires_swarm
def test_spawn_rejects_new_instances_past_capacity(monkeypatch):
    """
    A genuinely new instance must be rejected once the cluster-wide cap is
    reached, but re-fetching a team's own already-running instance must
    still work even while at capacity - it doesn't make the cluster any
    fuller, so it shouldn't be blocked by a check meant to stop growth.
    """
    monkeypatch.setattr(manager, "MAX_CONCURRENT_INSTANCES", 2)

    team_a, team_b, team_c = 8101, 8102, 8103
    service_a = service_name_for(1, team_a)
    service_b = service_name_for(1, team_b)
    service_c = service_name_for(1, team_c)

    try:
        spawn(1, team_a, TEST_IMAGE, container_port=80, ttl_seconds=3600)
        spawn(1, team_b, TEST_IMAGE, container_port=80, ttl_seconds=3600)

        with pytest.raises(CapacityError):
            spawn(1, team_c, TEST_IMAGE, container_port=80, ttl_seconds=3600)

        # re-fetching an existing instance must still work at capacity
        info = spawn(1, team_a, TEST_IMAGE, container_port=80, ttl_seconds=3600)
        assert info.service_name == service_a
    finally:
        stop(service_a)
        stop(service_b)
        stop(service_c)


@requires_swarm
def test_spawn_rejects_new_instances_past_per_team_cap(monkeypatch):
    """
    A team hitting MAX_INSTANCES_PER_TEAM must be blocked from starting a
    genuinely new (different-challenge) instance, but another team's usage
    must not count against them, and re-fetching one of the team's own
    already-running instances must still work even while at their cap.
    """
    monkeypatch.setattr(manager, "MAX_INSTANCES_PER_TEAM", 2)

    team_a, team_b = 8201, 8202
    service_a1 = service_name_for(1, team_a)
    service_a2 = service_name_for(2, team_a)
    service_a3 = service_name_for(3, team_a)
    service_b1 = service_name_for(1, team_b)

    try:
        spawn(1, team_a, TEST_IMAGE, container_port=80, ttl_seconds=3600)
        spawn(2, team_a, TEST_IMAGE, container_port=80, ttl_seconds=3600)

        # team_b spawning is unaffected by team_a already being at its cap
        spawn(1, team_b, TEST_IMAGE, container_port=80, ttl_seconds=3600)

        with pytest.raises(CapacityError):
            spawn(3, team_a, TEST_IMAGE, container_port=80, ttl_seconds=3600)

        # re-fetching one of team_a's existing instances must still work
        info = spawn(1, team_a, TEST_IMAGE, container_port=80, ttl_seconds=3600)
        assert info.service_name == service_a1
    finally:
        stop(service_a1)
        stop(service_a2)
        stop(service_a3)
        stop(service_b1)
