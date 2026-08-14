"""
CLI harness for swarm_manager - lets you spawn/stop/inspect challenge
instances by hand, without any CTFd involved. Useful for demoing or
debugging the swarm_manager layer on its own.

Usage:
    python scripts/manual_test.py spawn --challenge 1 --team 42 --image traefik/whoami --port 80
    python scripts/manual_test.py status --challenge 1 --team 42
    python scripts/manual_test.py stop --challenge 1 --team 42
    python scripts/manual_test.py list [--team 42]
"""

import argparse
import sys

sys.path.insert(0, "ctfd_plugin/ctfd_docker_swarm")

from swarm_manager.manager import service_name_for, spawn, status, stop, list_instances


def cmd_spawn(args: argparse.Namespace) -> None:
    info = spawn(
        challenge_id=args.challenge,
        team_id=args.team,
        image=args.image,
        container_port=args.port,
        ttl_seconds=args.ttl,
    )
    _print_instance(info)


def cmd_status(args: argparse.Namespace) -> None:
    service_name = service_name_for(args.challenge, args.team)
    info = status(service_name)
    if info is None:
        print(f"no instance found for {service_name!r}")
        return
    _print_instance(info)


def cmd_stop(args: argparse.Namespace) -> None:
    service_name = service_name_for(args.challenge, args.team)
    stop(service_name)
    print(f"stopped {service_name!r}")


def cmd_list(args: argparse.Namespace) -> None:
    instances = list_instances(team_id=args.team)
    if not instances:
        print("no instances running")
        return
    for info in instances:
        _print_instance(info)
        print()


def _print_instance(info) -> None:
    print(f"service_name : {info.service_name}")
    print(f"service_id   : {info.service_id}")
    print(f"subdomain    : {info.subdomain}")
    print(f"status       : {info.status.value}")
    print(f"started_at   : {info.started_at}")
    print(f"expires_at   : {info.expires_at}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manually drive swarm_manager without CTFd")
    subparsers = parser.add_subparsers(dest="command", required=True)

    spawn_parser = subparsers.add_parser("spawn", help="Create a challenge instance")
    spawn_parser.add_argument("--challenge", type=int, required=True)
    spawn_parser.add_argument("--team", type=int, required=True)
    spawn_parser.add_argument("--image", required=True)
    spawn_parser.add_argument("--port", type=int, required=True)
    spawn_parser.add_argument("--ttl", type=int, default=3600)
    spawn_parser.set_defaults(func=cmd_spawn)

    status_parser = subparsers.add_parser("status", help="Show one instance's status")
    status_parser.add_argument("--challenge", type=int, required=True)
    status_parser.add_argument("--team", type=int, required=True)
    status_parser.set_defaults(func=cmd_status)

    stop_parser = subparsers.add_parser("stop", help="Remove a challenge instance")
    stop_parser.add_argument("--challenge", type=int, required=True)
    stop_parser.add_argument("--team", type=int, required=True)
    stop_parser.set_defaults(func=cmd_stop)

    list_parser = subparsers.add_parser("list", help="List running instances")
    list_parser.add_argument("--team", type=int, default=None)
    list_parser.set_defaults(func=cmd_list)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
