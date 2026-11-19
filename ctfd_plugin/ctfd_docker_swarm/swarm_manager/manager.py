import http.client
import os
import secrets
import time
import logging
from urllib.parse import urlsplit

import docker
from docker.errors import APIError, DockerException, NotFound
from docker.types import Resources, RestartPolicy

from .interface import CapacityError, InstanceInfo, InstanceStartupError, InstanceStatus
from .network import ROUTING_NETWORK, create_team_network, network_name_for_team, remove_team_network_if_unused
from .traefik_labels import build_labels

logger = logging.getLogger(__name__)

# Cluster-wide cap on concurrent instances. This is a compute limit (host
# memory), not the same constraint as network.py's per-team network design
# (Swarm's overlay networks get unreliable past ~1000, which per-team
# networks already keep well under). A default here would need to match
# whatever machine this actually runs on - e.g. this dev box has ~8GB
# for Docker, and 200 instances at the default 256MB each would need
# ~51GB, more than 6x what's available. So there's no safe one-size
# default; this must be set per deployment based on real host memory
# and the mem_limit_mb challenges actually use.
MAX_CONCURRENT_INSTANCES = int(os.environ.get("CTF_MAX_CONCURRENT_INSTANCES", "150"))

# Fairness cap: how many different challenges one team can have running at
# once, regardless of which teammate spawned each one. A team's own usage
# never blocks another team - this is separate from MAX_CONCURRENT_INSTANCES
# above, which is the cluster-wide total shared by everyone. Fixed number
# rather than derived from actual team size (CTFd team size isn't fixed on
# every instance, and computing it here would give swarm_manager a real
# CTFd dependency it doesn't otherwise have) - pick a number that's fair
# for your expected team size.
MAX_INSTANCES_PER_TEAM = int(os.environ.get("CTF_MAX_INSTANCES_PER_TEAM", "3"))

# Base domain challenge subdomains are served under, e.g. "chal.ctf" locally
# or "chal.example.com" in production. The real wildcard DNS record is a
# deployment-time task (see docs/TASKS.md step 2); this just needs to match it.
BASE_DOMAIN = os.environ.get("CTF_BASE_DOMAIN", "espark.tn")

# Docker's own default restart policy for a service is condition="any"
# with unlimited attempts - a challenge image that exits cleanly on its
# own (e.g. a misconfigured image, or someone testing with hello-world,
# which just prints a message and exits 0) gets endlessly relaunched
# rather than failing visibly. on-failure + a cap means a real crash
# still self-heals a few times, but a genuinely broken image stops
# retrying and shows up as a real, visible failure instead of silent
# infinite churn.
RESTART_MAX_ATTEMPTS = 3
STARTUP_TIMEOUT_SECONDS = 30

# After the task is running, spawn() waits until Traefik actually routes the
# new subdomain, so the player's first click never hits Traefik's 404. Traefik
# picks up new services on its Swarm poll (refreshSeconds=2 in the stack
# files; 15s by default), measured locally at 0.9-1.8s and 5.7-12.2s.
#
# CTFd reaches Traefik's HTTP entrypoint ("web", on both stacks) through the
# host. The deploy scripts set this and add host.docker.internal:host-gateway
# to the ctfd service.
TRAEFIK_INTERNAL_URL = os.environ.get(
    "CTF_TRAEFIK_INTERNAL_URL",
    f"http://host.docker.internal:{os.environ.get('CTF_PUBLIC_PORT', '80')}",
)
ROUTE_TIMEOUT_SECONDS = 20
ROUTE_PROBE_REQUEST_TIMEOUT = 2
# Traefik's own answer when no router matches the Host header.
_TRAEFIK_NO_ROUTE_BODY = b"404 page not found"
# Traefik's answers when the router exists but the container isn't answering.
_NOT_READY_STATUSES = {502, 503, 504}

# Optional placement constraint used by multi-host deployments. Leaving this
# empty preserves the single-host quickstart behavior.
WORKER_CONSTRAINT = os.environ.get("CTF_SWARM_WORKER_CONSTRAINT", "").strip()

LABEL_TEAM_ID = "ctf.team_id"
LABEL_CHALLENGE_ID = "ctf.challenge_id"
LABEL_SUBDOMAIN = "ctf.subdomain"
LABEL_STARTED_AT = "ctf.started_at"
LABEL_EXPIRES_AT = "ctf.expires_at"

# Docker's own task states, collapsed down to our four InstanceStatus values.
_TASK_STATE_MAP = {
    "new": InstanceStatus.STARTING,
    "pending": InstanceStatus.STARTING,
    "assigned": InstanceStatus.STARTING,
    "accepted": InstanceStatus.STARTING,
    "preparing": InstanceStatus.STARTING,
    # Every task passes through "ready" between preparing and starting
    # (swarmkit agent/exec/controller.go). Unmapped, it fell through to
    # ERROR, and a startup poll landing on it deleted a healthy service.
    "ready": InstanceStatus.STARTING,
    "starting": InstanceStatus.STARTING,
    "running": InstanceStatus.RUNNING,
    "complete": InstanceStatus.STOPPED,
    "shutdown": InstanceStatus.STOPPED,
    "failed": InstanceStatus.ERROR,
    "rejected": InstanceStatus.ERROR,
    "orphaned": InstanceStatus.ERROR,
}


def _client() -> docker.DockerClient:
    return docker.from_env()


# Atomic cap enforcement (reservations.py). The plugin's load() passes a
# factory that builds it from CTFd's Redis on first use. Left unset, e.g. when
# swarm_manager is used from the command line, spawn() falls back to counting
# services, which is not safe against concurrent spawns.
_reservation_factory = None
_reservations = None


def configure_reservations(factory) -> None:
    global _reservation_factory, _reservations
    _reservation_factory, _reservations = factory, None


def _get_reservations():
    global _reservations
    if _reservations is None and _reservation_factory is not None:
        _reservations = _reservation_factory()
    return _reservations


def _live_services() -> dict:
    """Every challenge service Docker reports, mapped to its team id."""
    services = _client().services.list(filters={"label": LABEL_TEAM_ID})
    return {s.name: s.attrs["Spec"]["Labels"][LABEL_TEAM_ID] for s in services}


def sync_reservations() -> None:
    """Called by the reaper: make the Redis slots match Docker."""
    reservations = _get_reservations()
    if reservations is None:
        return
    removed, added = reservations.reconcile(_live_services())
    if removed or added:
        logger.info("Instance slots reconciled with Docker: %s stale removed, %s missing added",
                    removed, added)


def service_name_for(challenge_id: int, team_id: int) -> str:
    return f"chal-{challenge_id}-team-{team_id}"


def generate_subdomain() -> str:
    """
    Called once per spawn(), never derived from team_id/challenge_id: a
    subdomain like team12-chal3.chal.ctf lets any team guess every other
    team's URL just by incrementing an integer, defeating per-team secrets
    (e.g. randomized flags). Uses a CSPRNG (secrets, not `random`, which
    isn't meant for anything security-sensitive) so the only way to find
    an instance's URL is to already have it.

    token_hex (not token_urlsafe) because DNS labels only allow letters,
    digits, and hyphens - token_urlsafe's alphabet includes "_", which
    would occasionally produce an invalid label.
    """
    return f"{secrets.token_hex(8)}.{BASE_DOMAIN}"


def spawn(challenge_id: int, team_id: int, image: str, container_port: int,
          ttl_seconds: int, cpu_limit: float = 0.5, mem_limit_mb: int = 256) -> InstanceInfo:
    client = _client()
    service_name = service_name_for(challenge_id, team_id)

    try:
        existing = client.services.get(service_name)
        return _service_to_info(existing)
    except NotFound:
        pass

    reservations = _get_reservations()
    if reservations is not None:
        reservations.ensure_synced(_live_services)
        reserved_here = reservations.reserve(
            service_name, team_id, MAX_CONCURRENT_INSTANCES, MAX_INSTANCES_PER_TEAM
        )
    else:
        _check_caps_by_counting(team_id)
        reserved_here = False

    # From here on, any failure hands the slot back. If the service did get
    # created and survives the failure, the reaper's reconcile adds its slot
    # back within a minute.
    try:
        return _create_instance(client, service_name, challenge_id, team_id, image,
                                container_port, ttl_seconds, cpu_limit, mem_limit_mb)
    except BaseException:
        if reserved_here:
            try:
                reservations.release(service_name, team_id)
            except RuntimeError:
                logger.exception("Could not release the slot of failed spawn %s", service_name)
        raise


def _check_caps_by_counting(team_id: int) -> None:
    """Only when no reservation store is configured. Not safe under concurrency."""
    current_count = len(list_instances())
    if current_count >= MAX_CONCURRENT_INSTANCES:
        raise CapacityError(
            f"cluster is at capacity ({current_count}/{MAX_CONCURRENT_INSTANCES} "
            "running instances) - try again once some instances are stopped"
        )

    team_count = len(list_instances(team_id=team_id))
    if team_count >= MAX_INSTANCES_PER_TEAM:
        raise CapacityError(
            f"your team already has {team_count}/{MAX_INSTANCES_PER_TEAM} instances "
            "running - stop one before starting another"
        )


def _create_instance(client, service_name, challenge_id, team_id, image, container_port,
                     ttl_seconds, cpu_limit, mem_limit_mb) -> InstanceInfo:
    network_name = create_team_network(team_id)
    subdomain = generate_subdomain()

    now = time.time()
    labels = build_labels(service_name, subdomain, container_port)
    labels.update({
        LABEL_TEAM_ID: str(team_id),
        LABEL_CHALLENGE_ID: str(challenge_id),
        LABEL_SUBDOMAIN: subdomain,
        LABEL_STARTED_AT: str(now),
        LABEL_EXPIRES_AT: str(now + ttl_seconds),
    })

    service_kwargs = {
        "image": image,
        "name": service_name,
        "labels": labels,
        "networks": [network_name, ROUTING_NETWORK],
        "resources": Resources(
            cpu_limit=int(cpu_limit * 1_000_000_000),
            mem_limit=mem_limit_mb * 1024 * 1024,
        ),
        "restart_policy": RestartPolicy(
            condition="on-failure",
            max_attempts=RESTART_MAX_ATTEMPTS,
        ),
    }
    if WORKER_CONSTRAINT:
        # docker-py's services.create() accepts Swarm placement constraints
        # as a top-level constraints list, not as a Placement object.
        service_kwargs["constraints"] = [WORKER_CONSTRAINT]

    service = _create_service_with_retry(client, **service_kwargs)
    try:
        _wait_until_service_running(service, timeout=STARTUP_TIMEOUT_SECONDS)
    except InstanceStartupError:
        try:
            service.remove()
        except NotFound:
            pass
        except APIError:
            logger.exception("Failed to remove failed challenge service %s", service_name)
        raise
    _wait_until_routed(service_name, subdomain, timeout=ROUTE_TIMEOUT_SECONDS)

    return _service_to_info(service)


def stop(service_name: str) -> None:
    client = _client()

    try:
        service = client.services.get(service_name)
    except NotFound:
        return

    team_id = int(service.attrs["Spec"]["Labels"][LABEL_TEAM_ID])

    service.remove()
    _wait_until_service_gone(client, service_name, timeout=30.0)

    # Free the slot. Best effort like the network cleanup below: if Redis is
    # unreachable, the reaper's reconcile drops the stale slot later.
    reservations = _get_reservations()
    if reservations is not None:
        try:
            reservations.release(service_name, team_id)
        except RuntimeError:
            logger.exception("Stopped %s but could not release its slot", service_name)

    # The instance is gone at this point, so the stop has succeeded from the
    # player's side. Network cleanup is best effort: a failure here is
    # logged, not raised, so the caller doesn't report a stopped instance as
    # a failed stop. A leftover network is harmless - the next spawn for
    # this team reuses it (create_team_network is idempotent), and cleanup
    # is tried again the next time the team's last instance stops.
    try:
        if not list_instances(team_id=team_id):
            remove_team_network_if_unused(team_id)
    except (DockerException, RuntimeError):
        logger.exception(
            "Stopped %s but could not clean up team %s's network", service_name, team_id
        )


def status(service_name: str) -> InstanceInfo | None:
    client = _client()
    try:
        service = client.services.get(service_name)
    except NotFound:
        return None
    return _service_to_info(service)


def list_instances(team_id: int | None = None) -> list[InstanceInfo]:
    client = _client()
    label_filter = f"{LABEL_TEAM_ID}={team_id}" if team_id is not None else LABEL_TEAM_ID
    services = client.services.list(filters={"label": label_filter})
    return [_service_to_info(service) for service in services]


def _wait_until_service_gone(client: docker.DockerClient, service_name: str, timeout: float) -> None:
    """
    service.remove() returning doesn't guarantee list_instances() run right
    after will reflect it yet - same read/write lag we hit throughout
    network.py. stop() needs that guarantee before deciding whether the
    team has any instances left, so poll until the service is really gone.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            client.services.get(service_name)
        except NotFound:
            return
        time.sleep(0.5)


def _create_service_with_retry(client: docker.DockerClient, timeout: float = 15.0, **create_kwargs):
    """
    Two DIFFERENT, unrelated races can make services.create() fail here,
    and they need two different recoveries - conflating them (an earlier
    version of this function caught any 500 and only ever retried via
    services.get()) silently masked the second one behind a useless
    "could not create service after 15.0s" timeout instead of fixing it
    or surfacing the real cause. Both were found by hand against a real
    deployment, not assumed:

    1. Duplicate name: two near-simultaneous spawn() calls for the same
       (challenge_id, team_id) can both pass the existence check above
       before either finishes creating, so the second create() collides
       on the same service name. Recovered by fetching the service that
       was actually created - same idempotency concern as
       network.py's _create_network_with_retry.

    2. Network removed out from under this call: spawn() calls
       create_team_network() long before this create() actually runs.
       If a concurrent stop() for the SAME team's other instance runs in
       that gap and (incorrectly, from its point of view) sees zero
       remaining instances for the team, it deletes the team's network -
       then this create() fails with "network <name> not found" because
       the network create_team_network() confirmed moments ago is now
       gone. Recovered by recreating the network and retrying the
       create - looking up an existing service here would never find
       one, since the service genuinely was never created.

    Each is matched on its own specific, real error text (not a shared
    HTTP status), so a genuinely different, unrelated failure is never
    misclassified as one of these two and silently retried into a
    useless timeout instead of surfacing.
    """
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            return client.services.create(**create_kwargs)
        except APIError as exc:
            message = str(exc).lower()

            if "already exists" in message:
                try:
                    return client.services.get(create_kwargs["name"])
                except NotFound:
                    last_error = exc
                    time.sleep(0.5)
                    continue

            if "network" in message and "not found" in message:
                last_error = exc
                for network_name in create_kwargs.get("networks", []):
                    if network_name == ROUTING_NETWORK:
                        continue
                    try:
                        client.networks.get(network_name)
                    except NotFound:
                        client.networks.create(network_name, driver="overlay", attachable=True)
                time.sleep(0.5)
                continue

            raise

    raise RuntimeError(
        f"Could not create service {create_kwargs.get('name')!r} after {timeout}s"
    ) from last_error


def _wait_until_service_running(service, timeout: float) -> None:
    """
    Wait for Swarm to start the newly created task before returning its URL.
    If the image has a HEALTHCHECK, Swarm keeps the task in "starting" until
    it passes (confirmed locally), so this also waits for the app itself.
    Whether Traefik routes it yet is checked separately, by _wait_until_routed.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        instance_status = _status_from_tasks(service.tasks())
        if instance_status == InstanceStatus.RUNNING:
            return
        if instance_status == InstanceStatus.ERROR:
            tasks = service.tasks()
            latest = max(tasks, key=lambda task: task["CreatedAt"]) if tasks else {}
            logger.error(
                "Challenge service %s failed while starting: %s",
                service.name,
                latest.get("Status", {}).get("Err")
                or latest.get("Status", {}).get("Message")
                or "no task error provided",
            )
            raise InstanceStartupError(
                "The challenge could not start. Please try again later walla kallem radhouen"
            )
        time.sleep(0.5)

    logger.error(
        "Challenge service %s did not start within %ss",
        service.name,
        timeout,
    )
    raise InstanceStartupError(
        "The challenge took too long to start. Please try again later."
    )


def _service_to_info(service) -> InstanceInfo:
    labels = service.attrs["Spec"]["Labels"]
    tasks = service.tasks()
    status = _status_from_tasks(tasks)

    return InstanceInfo(
        service_id=service.id,
        service_name=service.name,
        subdomain=labels.get(LABEL_SUBDOMAIN, ""),
        status=status,
        started_at=float(labels.get(LABEL_STARTED_AT, 0)),
        expires_at=float(labels.get(LABEL_EXPIRES_AT, 0)),
    )


def _status_from_tasks(tasks: list) -> InstanceStatus:
    if not tasks:
        return InstanceStatus.STARTING

    # A service can have old, shut-down tasks alongside the current one
    # (e.g. right after an update). The most recently created task is the
    # one that reflects what's actually happening now.
    latest = max(tasks, key=lambda t: t["CreatedAt"])
    docker_state = latest["Status"]["State"]
    return _TASK_STATE_MAP.get(docker_state, InstanceStatus.ERROR)


def _probe_route(subdomain: str) -> str | None:
    """
    Ask Traefik for the new subdomain, the way the player's browser will.
    Returns None once the route is live, otherwise a short reason.

    The answer comes from a challenge container, which may be hostile, so:
    http.client never follows redirects (a 302 to an internal address must
    not make CTFd fetch it), every request has a short timeout, and only the
    status line is used - plus at most 64 bytes of a 404 body, to tell
    Traefik's "no route" apart from the app's own 404.
    """
    target = urlsplit(TRAEFIK_INTERNAL_URL)
    conn = http.client.HTTPConnection(
        target.hostname, target.port or 80, timeout=ROUTE_PROBE_REQUEST_TIMEOUT
    )
    try:
        conn.request("GET", "/", headers={"Host": subdomain})
        response = conn.getresponse()
        if response.status in _NOT_READY_STATUSES:
            return f"HTTP {response.status}"
        if response.status == 404 and response.read(64).startswith(_TRAEFIK_NO_ROUTE_BODY):
            return "no route yet (Traefik 404)"
        # Anything else, a redirect or an app error included, means Traefik
        # routed the request to the app.
        return None
    except (OSError, http.client.HTTPException) as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()


def _wait_until_routed(service_name: str, subdomain: str, timeout: float) -> None:
    """
    Never raises: the container is already running, so on timeout the link is
    returned anyway (owner's decision) and the reason is logged. A persistent
    timeout usually means CTF_TRAEFIK_INTERNAL_URL is wrong, or the app's own
    "/" answers like Traefik's 404 or a 502.
    """
    deadline = time.monotonic() + timeout
    reason = "not checked"
    while time.monotonic() < deadline:
        reason = _probe_route(subdomain)
        if reason is None:
            return
        time.sleep(0.5)

    logger.warning(
        "Challenge service %s is running, but %s was not routed through Traefik "
        "at %s within %ss (last result: %s). Returning the link anyway.",
        service_name,
        subdomain,
        TRAEFIK_INTERNAL_URL,
        timeout,
        reason,
    )
