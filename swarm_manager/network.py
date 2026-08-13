import time

import docker
from docker.errors import APIError, NotFound

TRAEFIK_SERVICE_NAME = "ctf_traefik"
UPDATE_TIMEOUT_SECONDS = 30
OUT_OF_SEQUENCE_RETRIES = 5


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
    Create the team's overlay network if it doesn't exist yet, and make sure
    Traefik is attached to it so it can reach containers on it. Idempotent:
    safe to call on every spawn, even if the team's network already exists.
    """
    client = _client()
    network_name = network_name_for_team(team_id)

    try:
        network = client.networks.get(network_name)
    except NotFound:
        network = _create_network_with_retry(client, network_name)

    _ensure_traefik_attached(client, network.id)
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

    _ensure_traefik_detached(client, network.id)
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


def _ensure_traefik_attached(client: docker.DockerClient, network_id: str) -> None:
    def already_attached(network_ids: set[str]) -> bool:
        return network_id in network_ids

    _update_traefik_networks(client, add=network_id, skip_if=already_attached)


def _ensure_traefik_detached(client: docker.DockerClient, network_id: str) -> None:
    def already_detached(network_ids: set[str]) -> bool:
        return network_id not in network_ids

    _update_traefik_networks(client, remove=network_id, skip_if=already_detached)


def _update_traefik_networks(client, add=None, remove=None, skip_if=None) -> None:
    """
    Change which networks the Traefik service is attached to.

    Swarm service updates use optimistic concurrency: each update targets a
    specific service version, and a second update issued before Swarm has
    finished applying the first one is rejected with "update out of
    sequence" rather than queued. Two of our own calls can race this way
    (e.g. a spawn attaching a network right after a stop detached a
    different one), so re-fetch the service and retry on that specific
    conflict instead of failing the whole operation.
    """
    last_error = None
    for _ in range(OUT_OF_SEQUENCE_RETRIES):
        traefik = client.services.get(TRAEFIK_SERVICE_NAME)
        current = {n["Target"] for n in traefik.attrs["Spec"]["TaskTemplate"]["Networks"]}

        if skip_if and skip_if(current):
            return

        desired = set(current)
        if add:
            desired.add(add)
        if remove:
            desired.discard(remove)

        try:
            traefik.update(networks=list(desired))
        except APIError as exc:
            if "update out of sequence" in str(exc):
                last_error = exc
                time.sleep(0.5)
                continue
            raise
        else:
            _wait_for_traefik_update(client, timeout=UPDATE_TIMEOUT_SECONDS)
            return

    raise RuntimeError(
        f"Could not update Traefik's networks after {OUT_OF_SEQUENCE_RETRIES} attempts"
    ) from last_error


def _wait_for_traefik_update(client: docker.DockerClient, timeout: float) -> None:
    """
    service.update() only changes the desired spec; Swarm then rolls that out
    to the running task asynchronously. Poll until Traefik's UpdateStatus
    reports the rollout finished (or there's no UpdateStatus at all, meaning
    nothing is in progress) before letting the caller continue.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        traefik = client.services.get(TRAEFIK_SERVICE_NAME)
        update_status = traefik.attrs.get("UpdateStatus")
        if not update_status or update_status.get("State") == "completed":
            return
        time.sleep(1)


def _remove_network_with_retry(network, timeout: float) -> None:
    """
    Even after the update rollout completes and the network's own attachment
    list reads empty, the daemon can still reject removal with "in use by
    task" for several more seconds - that field lags the internal state that
    actually gates removal. Polling it isn't reliable, so instead retry the
    removal itself, which is the only true test of whether Docker considers
    the network free.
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
