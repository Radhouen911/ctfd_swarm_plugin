"""
Integration tests for swarm_manager/network.py - these hit a real Docker
daemon in Swarm mode, unlike the pure unit tests for traefik_labels.py.
Skipped automatically if that environment isn't available (e.g. Docker
Desktop isn't running).

Run manually with: pytest tests/test_network_integration.py -v
"""

import time

import docker
import pytest

from swarm_manager.network import (
    create_team_network,
    network_name_for_team,
    remove_team_network_if_unused,
)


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


@pytest.fixture
def client():
    return docker.from_env()


@requires_swarm
def test_create_then_remove_single_team_network(client):
    team_id = 9001
    network_name = create_team_network(team_id)

    assert network_name == network_name_for_team(team_id)
    network = _get_network_with_full_attrs(client, network_name)
    assert network is not None
    assert network.attrs["Driver"] == "overlay"
    assert network.attrs["Attachable"] is True

    remove_team_network_if_unused(team_id)

    _assert_network_eventually_gone(client, network_name)


def _get_network_with_full_attrs(client, network_name: str, timeout: float = 10.0):
    """
    A network fetched immediately after creation can come back with some
    attrs (e.g. Driver) still empty - the same read-lag seen elsewhere in
    this project on this Docker Desktop setup, just surfacing on a
    different field here. Retry until the field we actually need is
    populated rather than trusting the first response.
    """
    deadline = time.monotonic() + timeout
    network = client.networks.get(network_name)
    while time.monotonic() < deadline:
        if network.attrs.get("Driver"):
            return network
        time.sleep(0.5)
        network = client.networks.get(network_name)
    return network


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
    Regression test for a race found while building this module: network
    removal rejected as "in use by task" even after the network's own
    attachment list already reads empty - daemon-internal state that lags
    what's actually observable. Showed up specifically when several teams'
    networks were created/removed back-to-back, which is the realistic
    case (several players spawning around the same time).

    (This used to also cover a Traefik-service-update race, back when
    network.py attached/detached Traefik itself on every team network
    create/remove. That's gone now - Traefik stays on one permanent
    shared network, challenge containers join it directly instead - so
    that race no longer applies here.)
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
