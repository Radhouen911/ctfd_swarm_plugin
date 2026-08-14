import time

import docker
from docker.errors import APIError, NotFound

# Traefik stays on this network permanently (set once in
# traefik/docker-stack.yml, never changed at runtime). Challenge containers
# join it too, in addition to their team's isolation network, so Traefik
# can always reach them without ever needing its own service spec updated.
# Earlier this worked the other way - Traefik joined every team's network
# as it was created/removed - which meant Traefik's own service restarted
# on every single spawn/stop, cluster-wide, for every team's traffic.
ROUTING_NETWORK = "ctf-public"

UPDATE_TIMEOUT_SECONDS = 30


def _client() -> docker.DockerClient:
    return docker.from_env()


def network_name_for_team(team_id: int) -> str:
    """
    One network per team, not per instance: a team's own containers (across
    every challenge they spawn) share a network, but are fully isolated from
    every other team's network. Keeps total overlay network count bounded by
    team count instead of concurrent-instance count, which matters at CTF
    scale (Swarm overlay networks get unreliable well before ~1000).
    """
    return f"net-team-{team_id}"


def create_team_network(team_id: int) -> str:
    """
    Create the team's overlay network if it doesn't exist yet. Idempotent:
    safe to call on every spawn, even if the team's network already exists.
    """
    client = _client()
    network_name = network_name_for_team(team_id)

    try:
        client.networks.get(network_name)
    except NotFound:
        _create_network_with_retry(client, network_name)

    return network_name


def remove_team_network_if_unused(team_id: int) -> None:
    """
    Remove the team's network once they have no running instances left.
    Caller (manager.py) is responsible for checking that no other services
    from this team still use the network before calling this - removing a
    network still in use by a running service will fail.
    """
    client = _client()
    network_name = network_name_for_team(team_id)

    try:
        network = client.networks.get(network_name)
    except NotFound:
        return

    _remove_network_with_retry(network, timeout=UPDATE_TIMEOUT_SECONDS)


def _create_network_with_retry(client: docker.DockerClient, network_name: str, timeout: float = 15.0):
    """
    docker-py's networks.create() does an internal follow-up GET to return a
    full Network object, and on this Docker Desktop setup that GET can 404
    even though the POST /networks/create that preceded it already
    succeeded (confirmed by inspecting the response: a real network ID came
    back before the 404 was raised). So a NotFound here doesn't mean
    creation failed - re-check by name before assuming we need to retry the
    create itself, otherwise we'd create duplicate networks under load.
    """
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            return client.networks.create(network_name, driver="overlay", attachable=True)
        except NotFound as exc:
            last_error = exc
            try:
                return client.networks.get(network_name)
            except NotFound:
                time.sleep(0.5)
                continue
        except APIError as exc:
            # "already exists": our own get()-then-create() isn't atomic,
            # and the daemon's read/write paths for networks don't appear
            # to be fully consistent with each other on this setup - get()
            # can 404 immediately before create() 409s as a duplicate. Either
            # way, someone else already made it, so just fetch it. That
            # fetch can itself 404 (both read/write paths lagging at once),
            # so retry it too instead of letting it escape.
            if "already exists" in str(exc).lower():
                last_error = exc
                try:
                    return client.networks.get(network_name)
                except NotFound:
                    time.sleep(0.5)
                    continue
            raise

    raise RuntimeError(
        f"Could not create network {network_name!r} after {timeout}s"
    ) from last_error


def _remove_network_with_retry(network, timeout: float) -> None:
    """
    A network can be rejected as "in use by task" for a while after the
    last container using it stops - that's daemon-internal state that lags
    what's actually observable. Polling isn't reliable, so instead retry
    the removal itself, which is the only true test of whether Docker
    considers the network free.
    """
    client = network.client
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            network.remove()
            return
        except APIError as exc:
            message = str(exc).lower()
            if "not found" in message:
                # Docker Desktop can report this as a 500 instead of a 404.
                # Confirm the network is actually gone rather than trusting
                # the message alone - a transient error under load could
                # otherwise look identical to "already removed".
                try:
                    client.networks.get(network.id)
                    last_error = exc
                    time.sleep(1)
                    continue
                except NotFound:
                    return
            if "in use by" in message:
                last_error = exc
                time.sleep(1)
                continue
            raise

    raise RuntimeError(
        f"Could not remove network {network.name!r} after {timeout}s"
    ) from last_error
