"""
Integration tests for swarm_manager/network.py - these hit a real Docker
daemon in Swarm mode with a running ctf_traefik service, unlike the pure
unit tests for traefik_labels.py. Skipped automatically if that
environment isn't available (e.g. Docker Desktop isn't running).

Run manually with: pytest tests/test_network_integration.py -v
"""

import time

import docker
import pytest

from swarm_manager.network import (
    TRAEFIK_SERVICE_NAME,
    create_team_network,
    network_name_for_team,
    remove_team_network_if_unused,
)


def _swarm_with_traefik_available() -> bool:
    try:
        client = docker.from_env()
        client.services.get(TRAEFIK_SERVICE_NAME)
        return True
    except Exception:
        return False


requires_swarm = pytest.mark.skipif(
    not _swarm_with_traefik_available(),
    reason="requires a running Docker Swarm with the ctf_traefik service (see traefik/docker-stack.yml)",
)


@pytest.fixture
def client():
    return docker.from_env()


@requires_swarm
def test_create_then_remove_single_team_network(client):
    team_id = 9001
    network_name = create_team_network(team_id)

    assert network_name == network_name_for_team(team_id)
    network = client.networks.get(network_name)
    assert network is not None

    traefik = client.services.get(TRAEFIK_SERVICE_NAME)
    traefik_networks = {n["Target"] for n in traefik.attrs["Spec"]["TaskTemplate"]["Networks"]}
    assert network.id in traefik_networks

    remove_team_network_if_unused(team_id)

    _assert_network_eventually_gone(client, network_name)


@requires_swarm
def test_create_is_idempotent(client):
    team_id = 9002
    try:
        first = create_team_network(team_id)
        second = create_team_network(team_id)
        assert first == second

        matches = client.networks.list(names=[network_name_for_team(team_id)])
        assert len(matches) == 1
    finally:
        remove_team_network_if_unused(team_id)


@requires_swarm
def test_rapid_create_and_remove_across_multiple_teams(client):
    """
    Regression test for two races found while building this module:
    - "update out of sequence" when consecutive Traefik service updates
      (attach/detach) are issued before the prior one converges.
    - network removal rejected as "in use by task" even after the
      network's own attachment list already reads empty.
    Both showed up specifically when several teams' networks were
    created/removed back-to-back, which is the realistic case (several
    players spawning around the same time).
    """
    team_ids = [9101, 9102, 9103]
    try:
        for team_id in team_ids:
            create_team_network(team_id)

        for team_id in team_ids:
            remove_team_network_if_unused(team_id)

        for team_id in team_ids:
            _assert_network_eventually_gone(client, network_name_for_team(team_id))
    except Exception:
        for team_id in team_ids:
            remove_team_network_if_unused(team_id)
        raise


@requires_swarm
def test_remove_is_safe_when_network_never_existed(client):
    remove_team_network_if_unused(9999999)


def _assert_network_eventually_gone(client, network_name: str, timeout: float = 10.0) -> None:
    """
    remove_team_network_if_unused() only guarantees the daemon's removal
    endpoint reported success - a separate, immediately-following get() call
    isn't guaranteed to observe that yet (a real Docker Desktop consistency
    lag, not a bug in our retry logic). Give it a short grace window rather
    than asserting instantaneously.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            client.networks.get(network_name)
        except docker.errors.NotFound:
            return
        time.sleep(0.5)

    pytest.fail(f"network {network_name!r} still visible {timeout}s after removal")
