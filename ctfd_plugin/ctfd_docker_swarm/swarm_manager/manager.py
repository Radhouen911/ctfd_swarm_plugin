import os
import secrets
import time

import docker
from docker.errors import APIError, NotFound
from docker.types import Resources, RestartPolicy

from .interface import CapacityError, InstanceInfo, InstanceStatus
from .network import ROUTING_NETWORK, create_team_network, network_name_for_team, remove_team_network_if_unused
from .traefik_labels import build_labels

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

    service = _create_service_with_retry(
        client,
        image=image,
        name=service_name,
        labels=labels,
        networks=[network_name, ROUTING_NETWORK],
        resources=Resources(
            cpu_limit=int(cpu_limit * 1_000_000_000),
            mem_limit=mem_limit_mb * 1024 * 1024,
        ),
        restart_policy=RestartPolicy(
            condition="on-failure",
            max_attempts=RESTART_MAX_ATTEMPTS,
        ),
    )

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

    if not list_instances(team_id=team_id):
        remove_team_network_if_unused(team_id)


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
    Same idempotency concern as network.py's _create_network_with_retry:
    two rapid spawn() calls for the same (challenge_id, team_id) could both
    pass the existence check above before either finishes creating, and the
    second create() would then fail as a duplicate. Recover by fetching the
    service that was actually created instead of failing the whole spawn.

    Detected by HTTP status, not by matching the exception's message text -
    confirmed by hand that a real duplicate-name conflict does not reliably
    come back as Docker's documented 409: through docker-socket-proxy it
    surfaced as a plain 500 Server Error instead, with no "already exists"
    substring in the message at all, so the original text-matching check
    never caught it and let the error propagate as an unhandled 500 instead
    of the idempotent "return the existing service" behavior this is meant
    to provide. Status code is a stable-enough signal for "the create
    failed and something with this name might already exist" - if a lookup
    right after actually finds nothing, this was some other real failure,
    and it's re-raised rather than silently swallowed.
    """
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            return client.services.create(**create_kwargs)
        except APIError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status in (409, 500):
                try:
                    return client.services.get(create_kwargs["name"])
                except NotFound:
                    last_error = exc
                    time.sleep(0.5)
                    continue
            raise

    raise RuntimeError(
        f"Could not create service {create_kwargs.get('name')!r} after {timeout}s"
    ) from last_error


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
