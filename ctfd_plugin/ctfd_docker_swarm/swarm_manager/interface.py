"""
Contract between swarm_manager (Dev A) and the CTFd plugin (Dev B).

Dev B only ever imports and calls these functions/dataclasses.
Dev A owns the implementation in manager.py, traefik_labels.py, network.py.
Do not change these signatures without agreement from both devs.
"""

from dataclasses import dataclass
from enum import Enum


class CapacityError(Exception):
    """Raised by spawn() when the cluster-wide instance cap is reached."""


class InstanceStatus(str, Enum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPED = "stopped"
    ERROR = "error"


@dataclass
class InstanceInfo:
    service_id: str          # Docker service ID
    service_name: str        # e.g. chal-3-team-12
    subdomain: str            # e.g. team12-chal3.chal.ctf
    status: InstanceStatus
    started_at: float         # unix timestamp
    expires_at: float         # unix timestamp


def spawn(challenge_id: int, team_id: int, image: str, container_port: int,
          ttl_seconds: int, cpu_limit: float = 0.5, mem_limit_mb: int = 256) -> InstanceInfo:
    """
    Create a Swarm service for this challenge/team, attach Traefik labels
    and overlay network, and return its info. Must be idempotent per
    (challenge_id, team_id): if an instance already exists, return it
    instead of creating a duplicate.

    Raises CapacityError if the cluster-wide instance cap is already
    reached and this would be a genuinely new instance (the idempotent
    case above is never blocked - a team re-fetching their own already
    running instance can't make the cluster any fuller).
    """
    raise NotImplementedError


def stop(service_name: str) -> None:
    """Remove the Swarm service and detach/cleanup network resources."""
    raise NotImplementedError


def stop_immediately(service_name: str) -> None:
    """Remove the Swarm service and return without waiting for cleanup."""
    raise NotImplementedError


def status(service_name: str) -> InstanceInfo | None:
    """Return current info for a service, or None if it doesn't exist."""
    raise NotImplementedError


def list_instances(team_id: int | None = None) -> list[InstanceInfo]:
    """List all known instances, optionally filtered by team. Used by the reaper."""
    raise NotImplementedError
