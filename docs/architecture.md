# Architecture

How the plugin turns a click on **Spawn Instance** into a running container on its
own subdomain, and how it cleans up after itself. The diagrams are Mermaid, which
GitHub renders in place.

- [Components](#components)
- [Spawning an instance](#spawning-an-instance)
- [Networks](#networks)
- [Instance caps](#instance-caps)
- [Instance lifecycle](#instance-lifecycle)
- [Two-server deployment](#two-server-deployment)
- [Where state lives](#where-state-lives)

## Components

```mermaid
flowchart LR
    player([Player browser])

    subgraph ctfd_host["CTFd (docker compose)"]
        ctfd["CTFd + swarm plugin<br/>routes, reaper"]
        redis[("Redis<br/>CTFd cache, rate limits,<br/>instance slots")]
        db[("MariaDB<br/>challenge settings")]
        proxy["docker-socket-proxy<br/>services, tasks, networks only"]
    end

    subgraph swarm["Docker Swarm"]
        manager["Swarm manager<br/>Docker API"]
        traefik["Traefik<br/>Swarm provider"]
        chal1["chal-1-team-7"]
        chal2["chal-2-team-9"]
    end

    player -- "challenge page,<br/>spawn, stop, status" --> ctfd
    player -- "http(s)://{random}.{CTF_BASE_DOMAIN}" --> traefik
    ctfd --> redis
    ctfd --> db
    ctfd -- "Docker API over TCP" --> proxy
    proxy -- "docker.sock, read-only" --> manager
    manager -- "runs" --> chal1
    manager -- "runs" --> chal2
    traefik -. "reads labels every 2s" .-> manager
    traefik --> chal1
    traefik --> chal2
    ctfd -. "readiness probe" .-> traefik
```

- **CTFd plugin** (`ctfd_plugin/ctfd_docker_swarm/`) adds the `swarm` challenge type, the
  player routes, an admin page at `/admin/swarm`, and a background reaper.
- **`swarm_manager/`** holds all the Docker and Traefik logic. It has no CTFd dependency, so
  `scripts/manual_test.py` can drive it from the command line.
- **docker-socket-proxy** is the only way CTFd reaches Docker. It allows the services,
  tasks and networks endpoints and nothing else, so CTFd never holds the raw socket.
- **Traefik** runs as a Swarm service. It discovers challenges from labels on their
  services, so the plugin never edits Traefik's config and never restarts it.
- **Redis** is CTFd's own cache. The plugin also keeps its rate-limit counters and its
  instance slots there.

## Spawning an instance

```mermaid
sequenceDiagram
    autonumber
    actor P as Player
    participant C as CTFd plugin
    participant R as Redis
    participant D as Docker (via proxy)
    participant T as Traefik

    P->>C: POST /swarm/spawn/{challenge}
    Note over C: login, challenge visible, CTF running,<br/>email verified, rate limit,<br/>not locked, prerequisites solved
    C->>D: service chal-{challenge}-team-{team} exists?
    alt already running
        D-->>C: existing service
        C-->>P: same link and expiry
    else new instance
        C->>R: reserve a slot (Lua: global cap + team cap)
        R-->>C: ok, or cap reached (503)
        C->>D: create network net-team-{team} if missing
        C->>D: create service: image, labels, CPU/memory limits,<br/>networks net-team-{team} + ctf-public
        loop up to 30s
            C->>D: task state?
        end
        Note over C,D: an image HEALTHCHECK keeps the task<br/>"starting" until it passes
        loop up to 20s
            C->>T: GET / with Host: {subdomain}
        end
        Note over C,T: Traefik's 404 means not routed yet.<br/>A timeout only logs a warning.
        C-->>P: link http(s)://{subdomain}:{port}/ and expiry
    end
    P->>T: open the link
    T->>D: forward to the task on ctf-public
```

A failed spawn removes its service and gives its slot back. The player gets a 503 with a
`code` (`instance_start_failed` or `swarm_unavailable`) and the panel shows the message.

The subdomain is 16 random hex characters under `CTF_BASE_DOMAIN`, so one team cannot
guess another team's link.

## Networks

Every challenge container joins two overlay networks:

- **`net-team-<team>`** is shared by that team's own instances, so a multi-part
  challenge can talk to its siblings. Other teams are not on it.
- **`ctf-public`** is the single network Traefik sits on. Traefik reaches every challenge
  through it, so its own service spec never changes when instances come and go.

Each instance uses two addresses on `ctf-public`, so its subnet sets a hard ceiling on
concurrent instances: about 124 on Docker's default /24, about 2,000 on the /20 the
deploy scripts create.

## Instance caps

```mermaid
flowchart TD
    spawn["spawn()"] --> synced{"swarm:synced<br/>key present?"}
    synced -- "no (Redis lost its data)" --> rebuild["rebuild slots from<br/>Docker's services"]
    synced -- yes --> reserve
    rebuild --> reserve["Lua script, one atomic step:<br/>held already? total < global cap?<br/>team < team cap? then ZADD"]
    reserve -- "cap reached" --> refuse["503 with the cap message"]
    reserve -- "slot taken" --> create["create the service"]
    create -- fails --> release["release the slot"]
    create -- ok --> running["instance running"]
    running -- "stop or TTL" --> release

    reaper["reaper, every 60s"] --> reconcile["reconcile Redis with Docker:<br/>drop slots older than 120s with no service,<br/>add services missing a slot"]
```

Counting services and then creating one would let a burst of concurrent spawns all
pass the check. A Lua script runs as one step in Redis, so checking both caps and taking
the slot cannot interleave with another spawn. Docker stays the source of truth. The
reaper repairs any drift every minute, and the 120s grace keeps the slot of a service
that is still being created.

Two sorted sets hold the slots, with service names as members:

| Key                   | Holds                                  |
| --------------------- | -------------------------------------- |
| `swarm:slots`       | every reserved instance (global count) |
| `swarm:team:<team>` | one team's instances (team count)      |

Caps come from `CTF_MAX_CONCURRENT_INSTANCES` (default 150) and
`CTF_MAX_INSTANCES_PER_TEAM` (default 3).

## Instance lifecycle

```mermaid
stateDiagram-v2
    [*] --> starting: Spawn
    starting --> running: task running (healthcheck passed)
    starting --> removed: error or 30s timeout
    running --> removed: Stop (player or admin)
    running --> removed: TTL expired, reaper
    running --> running: crash, restart (max 3)
    removed --> [*]: slot released
```

- The expiry time is a label on the service (`ctf.expires_at`). The reaper runs every
  60 seconds and stops every instance past it, so an instance can outlive its TTL by up
  to a minute.
- Stop removes the service, waits until Docker reports it gone, releases the slot, then
  removes `net-team-<team>` if the team has no instance left. A spawn that fails does
  not remove the network yet.

## Two-server deployment

```mermaid
flowchart LR
    player([Players])
    subgraph vps1["VPS 1: Swarm manager"]
        ctfd["CTFd + plugin"]
        proxy["docker-socket-proxy"]
        manager["Swarm manager API"]
        traefik["Traefik"]
    end
    subgraph vps2["VPS 2: worker, label ctf-role=challenge"]
        c1["challenge instances"]
    end
    player --> ctfd
    player --> traefik
    ctfd --> proxy --> manager
    manager -- "schedules tasks" --> c1
    traefik -- "ctf-public overlay<br/>(VXLAN, UDP 4789)" --> c1
```

`scripts/deploy-two-vps.sh` labels the worker and sets
`CTF_SWARM_WORKER_CONSTRAINT=node.labels.ctf-role==challenge`, so challenge containers
never run next to CTFd. Swarm needs TCP 2377, TCP/UDP 7946 and UDP 4789 open between the
two private addresses.

## Where state lives

There is no instance table in the database.

| What                                                  | Where                                                               |
| ----------------------------------------------------- | ------------------------------------------------------------------- |
| Challenge settings: image, port, TTL, CPU, memory     | CTFd's database, `SwarmChallengeModel` (joined to `challenges`) |
| Instance team, challenge, subdomain, start and expiry | `ctf.*` labels on the Docker service                              |
| Routing                                               | `traefik.*` labels on the same service                            |
| Instance slots for the caps                           | Redis sorted sets, rebuilt from Docker if lost                      |
| Rate-limit counters, per player and endpoint          | Redis keys with a TTL                                               |

Because the labels are the record, `status`, the admin page and the reaper all read
Docker directly, and nothing can drift out of sync with what is really running.
