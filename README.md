# CTFd Docker Swarm Plugin

CTFd plugin that lets players spawn per-team/per-challenge Docker Swarm
instances on demand ("Spawn Instance" button), routed via Traefik on
per-instance subdomains, with TTL-based auto-cleanup.

## Layout

- `swarm_manager/` — Docker Swarm + Traefik integration (Dev A). Pure
  Python module, no CTFd dependency. Contract: `swarm_manager/interface.py`.
- `ctfd_plugin/ctfd_docker_swarm/` — CTFd plugin: challenge type, routes,
  DB model, reaper job (Dev B).
- `traefik/` — Traefik stack file + local dev DNS/TLS notes.
- `docs/TASKS.md` — detailed task breakdown for both devs.

## Status

Architecture + task scaffolding. Implementation not started.
