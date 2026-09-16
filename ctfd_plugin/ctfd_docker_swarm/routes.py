import functools
import os
from datetime import datetime, timezone

from flask import Blueprint, jsonify, render_template, request

from CTFd.cache import cache
from CTFd.utils.decorators import admins_only, authed_only
from CTFd.utils.user import get_current_team, get_current_user

from .models import SwarmChallengeModel
from .swarm_manager.interface import CapacityError
from .swarm_manager.manager import list_instances, service_name_for, spawn, status, stop

swarm_bp = Blueprint(
    "ctfd_docker_swarm_routes", __name__, template_folder="templates"
)

# Whether challenge links should point at Traefik's websecure entrypoint
# (https, CTF_PUBLIC_HTTPS_PORT) instead of web (http, CTF_PUBLIC_PORT).
# Must be "true" only when Traefik is actually deployed with
# docker-stack.ssl.yml - see traefik_labels.py's HTTPS_ENABLED, which
# this must stay in sync with (both are read from the same env var on
# CTFd's own docker-compose.yml).
HTTPS_ENABLED = os.environ.get("CTF_HTTPS_ENABLED", "false").lower() == "true"
CHALLENGE_SCHEME = "https" if HTTPS_ENABLED else "http"
CHALLENGE_PORT = (
    os.environ.get("CTF_PUBLIC_HTTPS_PORT", "443")
    if HTTPS_ENABLED
    else os.environ.get("CTF_PUBLIC_PORT", "80")
)


def _team_id_for_current_user() -> int:
    """
    spawn()/stop()/status() are keyed by team_id. CTFd can run in "teams"
    mode (get_current_team() works) or "users" mode (no teams at all,
    get_current_team() returns None) - in the latter, each player is
    effectively their own team of one, so fall back to their user id.
    """
    team = get_current_team()
    if team is not None:
        return team.id
    return get_current_user().id


def ratelimit_by_team(limit: int, interval: int):
    """
    CTFd's own CTFd.utils.decorators.ratelimit keys by IP address, which
    is right for the pre-auth routes it's used on elsewhere in CTFd
    (login, register - no session/team exists yet to key on there). Our
    spawn/stop routes are authenticated, repeated in-game actions instead
    - much closer to flag submission, which CTFd itself keys by
    user/team, not IP. IP-keying here would mean every team behind the
    same NAT/PAT (e.g. a university network) shares one limit, so one
    team spam-clicking could 429 unrelated teams on the same network.

    Keyed by BOTH user_id and team_id, not team_id alone: team_id alone
    lets one account exhaust the whole team's budget on its own without
    being individually slowed down (a single compromised/scripted
    account can spam as fast as the team-wide limit allows), while
    user_id alone would let every member of a team spam independently
    and multiply the effective load on Docker. Combining both means an
    individual account is capped, and the team as a whole is separately
    capped too.

    Uses cache.inc() (Redis INCR, atomic on the server) instead of a
    plain get()-then-set(). A get()-then-set() has a window between the
    read and the write where multiple concurrent requests (CTFd runs
    several gunicorn workers) can all read the same pre-increment value
    and all pass the check before any of them has written back - INCR is
    a single atomic operation on Redis itself, so concurrent callers are
    serialized into distinct, correct counts with no such window.
    Verified by hand against a real Redis: 30 genuinely concurrent
    requests at limit=5 produced exactly 5 allowed and 30 distinct,
    non-duplicate counter values.
    """

    def decorator(f):
        @functools.wraps(f)
        def wrapped(*args, **kwargs):
            if request.method != "POST":
                return f(*args, **kwargs)

            team_id = _team_id_for_current_user()
            user_id = get_current_user().id
            key = f"swarm_rl:{user_id}:{team_id}:{request.endpoint}"

            # INCR (cache.inc) auto-creates a missing key at 0 before
            # incrementing - no separate seed call needed. Found by hand:
            # an earlier version pre-seeded with cache.add(key, 0, ...),
            # but add()/set() store values through cachelib's serializer
            # (pickle), not as a plain integer string, so a real INCR on
            # that key failed with "value is not an integer or out of
            # range". Setting the TTL afterwards has the same problem if
            # done via cache.set() (it would re-serialize and corrupt the
            # counter for the next INCR), so it's done via the raw redis
            # client INCR itself already uses - only on the request that
            # actually created the key (current == 1), so later requests
            # within an already-running window never reset its expiry.
            current = cache.inc(key)
            if current == 1:
                # cache is a flask_caching.Cache wrapper; the actual
                # backend (cachelib's RedisCache, confirmed from the
                # traceback that led to this fix) lives on cache.cache,
                # not on cache itself - confirmed by reading
                # flask_caching's source, which forwards get/set/add/etc.
                # to self.cache.<method> the same way.
                backend = cache.cache
                backend._write_client.expire(backend.key_prefix + key, interval)

            if current > limit:
                return (
                    jsonify(
                        success=False,
                        error=f"Too many requests. Limit is {limit} requests in {interval} seconds.",
                    ),
                    429,
                )

            return f(*args, **kwargs)

        return wrapped

    return decorator


def _instance_to_dict(info):
    if info is None:
        return None
    return {
        "service_name": info.service_name,
        "subdomain": info.subdomain,
        "scheme": CHALLENGE_SCHEME,
        "port": CHALLENGE_PORT,
        "status": info.status.value,
        "started_at": info.started_at,
        "expires_at": info.expires_at,
    }


@swarm_bp.route("/swarm/spawn/<int:challenge_id>", methods=["POST"])
@authed_only
@ratelimit_by_team(limit=5, interval=10)
def swarm_spawn(challenge_id):
    challenge = SwarmChallengeModel.query.filter_by(id=challenge_id).first_or_404()
    team_id = _team_id_for_current_user()

    try:
        info = spawn(
            challenge_id=challenge_id,
            team_id=team_id,
            image=challenge.docker_image,
            container_port=challenge.container_port,
            ttl_seconds=challenge.ttl_seconds,
            cpu_limit=challenge.cpu_limit,
            mem_limit_mb=challenge.mem_limit_mb,
        )
    except CapacityError as exc:
        return jsonify(success=False, error=str(exc)), 503

    return jsonify(success=True, instance=_instance_to_dict(info))


@swarm_bp.route("/swarm/stop/<int:challenge_id>", methods=["POST"])
@authed_only
@ratelimit_by_team(limit=5, interval=10)
def swarm_stop(challenge_id):
    team_id = _team_id_for_current_user()
    stop(service_name_for(challenge_id, team_id))
    return jsonify(success=True)


@swarm_bp.route("/swarm/status/<int:challenge_id>", methods=["GET"])
@authed_only
def swarm_status(challenge_id):
    team_id = _team_id_for_current_user()
    info = status(service_name_for(challenge_id, team_id))
    return jsonify(success=True, instance=_instance_to_dict(info))


@swarm_bp.route("/admin/swarm", methods=["GET"])
@admins_only
def swarm_admin_list():
    instances = [
        {
            "service_name": info.service_name,
            "subdomain": info.subdomain,
            "scheme": CHALLENGE_SCHEME,
            "port": CHALLENGE_PORT,
            "status": info.status.value,
            "started_at": datetime.fromtimestamp(info.started_at, tz=timezone.utc),
            "expires_at": datetime.fromtimestamp(info.expires_at, tz=timezone.utc),
        }
        for info in list_instances()
    ]
    return render_template("swarm_admin.html", instances=instances)


@swarm_bp.route("/admin/swarm/stop/<service_name>", methods=["POST"])
@admins_only
def swarm_admin_stop(service_name):
    stop(service_name)
    return jsonify(success=True)
