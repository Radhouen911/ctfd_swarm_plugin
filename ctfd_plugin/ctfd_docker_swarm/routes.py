import functools
import logging
import os
from datetime import datetime, timezone

from docker.errors import DockerException
from flask import Blueprint, abort, jsonify, redirect, render_template, request, url_for

from CTFd.cache import cache
from CTFd.models import Challenges, Solves, db
from CTFd.utils.decorators import (
    admins_only,
    authed_only,
    during_ctf_time_only,
    require_verified_emails,
)
from CTFd.utils.decorators.visibility import check_challenge_visibility
from CTFd.utils.user import get_current_team, get_current_user, is_admin

try:
    # CTFd 3.8.6+: scheduled release (3.8.9) and modules. Not in 3.8.0-3.8.4.
    from CTFd.utils.modules import can_access_challenge
except ImportError:
    can_access_challenge = None

from .models import SwarmChallengeModel
from .swarm_manager.interface import CapacityError, InstanceStartupError
from .swarm_manager.manager import list_instances, service_name_for, spawn, status, stop

logger = logging.getLogger(__name__)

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

PENALTY_MAX_SECONDS = 60
PENALTY_STATE_TTL_SECONDS = 300
PENALTY_MAX_LEVEL = 5

_RECORD_VIOLATION_SCRIPT = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local level = math.min(current + 1, tonumber(ARGV[2]))
local cooldown = math.min(tonumber(ARGV[3]), 5 * (2 ^ (level - 1)))

redis.call('SETEX', KEYS[1], ARGV[1], level)

local existing_ttl = redis.call('TTL', KEYS[2])
if existing_ttl < cooldown then
    redis.call('SETEX', KEYS[2], cooldown, '1')
else
    cooldown = existing_ttl
end

return {cooldown, level}
"""

# Count a request and start the window in one step. INCR and EXPIRE used to be
# two calls, and a failure between them (a crash, a Redis timeout) left a
# counter with no expiry: measured, the player was still blocked 75s later, for
# good. Setting the expiry whenever the counter has none also repairs counters
# the old code left that way, so a player stuck like that recovers. A counter
# that already has an expiry keeps it, so later requests never extend the window.
_INCREMENT_WINDOW_SCRIPT = """
local current = redis.call('INCR', KEYS[1])
if redis.call('TTL', KEYS[1]) < 0 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return current
"""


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


def _penalty_seconds(level: int) -> int:
    """Return Formula B's exponential penalty, capped at one minute."""
    level = min(max(level, 1), PENALTY_MAX_LEVEL)
    return min(PENALTY_MAX_SECONDS, 5 * (2 ** (level - 1)))


def _redis_backend():
    """Return the configured Redis backend or raise a clear configuration error."""
    backend = getattr(cache, "cache", None)
    redis_client = getattr(backend, "_write_client", None)
    key_prefix = getattr(backend, "key_prefix", None)
    if redis_client is None or key_prefix is None:
        raise RuntimeError(
            "Progressive swarm rate limiting requires CTFd's Redis cache backend"
        )
    return backend, redis_client, key_prefix


def _record_rate_limit_violation(key: str) -> tuple[int, int]:
    """
    Increment the abuse level in Redis and apply the resulting cooldown.
    The penalty key expires after five quiet minutes, which resets the level
    without leaving unbounded state in Redis.
    """
    _, redis_client, prefix = _redis_backend()
    penalty_key = f"{prefix}{key}:penalty"
    blocked_key = f"{prefix}{key}:blocked"

    cooldown, level = redis_client.eval(
        _RECORD_VIOLATION_SCRIPT,
        2,
        penalty_key,
        blocked_key,
        PENALTY_STATE_TTL_SECONDS,
        PENALTY_MAX_LEVEL,
        PENALTY_MAX_SECONDS,
    )
    return int(cooldown), int(level)


def _rate_limit_response(retry_after: int, level: int):
    response = jsonify(
        success=False,
        error="Too many repeated requests. Please wait before trying again.",
        retry_after=retry_after,
        penalty_level=level,
    )
    response.headers["Retry-After"] = str(retry_after)
    return response, 429


def ratelimit_by_team(limit: int, interval: int, escalate: bool = True):
    """
    CTFd's own CTFd.utils.decorators.ratelimit keys by IP address, which
    is right for the pre-auth routes it's used on elsewhere in CTFd
    (login, register - no session/team exists yet to key on there). Our
    spawn/stop routes are authenticated, repeated in-game actions instead
    - much closer to flag submission, which CTFd itself keys by
    user/team, not IP. IP-keying here would mean every team behind the
    same NAT/PAT (e.g. a university network) shares one limit, so one
    team spam-clicking could 429 unrelated teams on the same network.

    One counter per player and endpoint (the key holds both user_id and
    team_id, but it's a single counter), so each player has their own
    budget and a team of N gets N times one player's. There is no separate
    team-wide counter: owner's decision (review item 9.1), since only web
    challenges are instanced and a whole team hammering the instancer is
    rare.

    Counts with Redis INCR, atomic on the server, instead of get-then-set,
    which lets concurrent requests read the same value and all pass.
    Verified by hand against a real Redis: 30 genuinely concurrent requests
    at limit=5 produced exactly 5 allowed and 30 distinct counter values.
    INCR and the window's EXPIRE run in one Lua script
    (_INCREMENT_WINDOW_SCRIPT), so a counter can't be left without an
    expiry.

    With escalate=True (Spawn, Stop), requests that exceed the normal window
    receive an escalating Redis-backed cooldown: 5, 10, 20, 40, then 60
    seconds. Repeated requests while blocked increase the penalty level. The
    penalty state expires after five quiet minutes. With escalate=False
    (Status, which the panel calls on every challenge open), a request over
    the limit just gets a 429 until the current window ends.

    Counts every request to the wrapped route, whatever its method. It used
    to skip anything but POST, which is why the GET status route couldn't be
    limited.
    """

    def decorator(f):
        @functools.wraps(f)
        def wrapped(*args, **kwargs):
            team_id = _team_id_for_current_user()
            user_id = get_current_user().id
            key = f"swarm_rl:{user_id}:{team_id}:{request.endpoint}"
            _, redis_client, key_prefix = _redis_backend()
            blocked_key = f"{key_prefix}{key}:blocked"

            if escalate and redis_client.exists(blocked_key):
                retry_after, penalty_level = _record_rate_limit_violation(key)
                return _rate_limit_response(retry_after, penalty_level)

            # On the raw Redis client, not cache.set()/add(): those store
            # values through cachelib's pickle serializer, and INCR on such a
            # value fails with "value is not an integer or out of range"
            # (found by hand). cache.inc() wrote the same key, key_prefix + key,
            # so counters from before this change keep working.
            current = redis_client.eval(
                _INCREMENT_WINDOW_SCRIPT, 1, key_prefix + key, interval
            )

            if current > limit:
                if not escalate:
                    # No penalty: wait out what's left of this window.
                    retry_after = max(int(redis_client.ttl(key_prefix + key)), 1)
                    return _rate_limit_response(retry_after, 0)
                retry_after, penalty_level = _record_rate_limit_violation(key)
                return _rate_limit_response(retry_after, penalty_level)

            return f(*args, **kwargs)

        return wrapped

    return decorator


def _abort_unless_player_may_spawn(challenge):
    """
    Refuse what CTFd's own challenge endpoint (/api/v1/challenges/<id>)
    refuses, with the same codes. Without this, a player could POST a
    guessed id and get an instance of a hidden or locked challenge, or of
    one whose prerequisites they hadn't solved (measured: all three got
    instances while CTFd's API answered 404, 404 and 403). Admins skip it,
    like in CTFd, so they can test challenges before release. The CTF's
    start/end, visibility and email verification are left to CTFd's own
    decorators on the route.
    """
    if is_admin():
        return
    if challenge.state in ("hidden", "locked"):
        abort(404)
    user = get_current_user()
    if can_access_challenge is not None and not can_access_challenge(challenge, user):
        abort(404)

    prerequisites = (challenge.requirements or {}).get("prerequisites", [])
    if prerequisites:
        # Like CTFd, ignore prerequisites pointing at deleted challenges.
        existing = {
            cid for (cid,) in Challenges.query.with_entities(Challenges.id)
            .filter(Challenges.id.in_(prerequisites))
        }
        solved = {
            cid for (cid,) in Solves.query.with_entities(Solves.challenge_id)
            .filter_by(account_id=user.account_id)
        }
        if not existing <= solved:
            abort(403)


def _release_db_connection():
    """
    Hand this request's database connection back to the pool before a long
    Docker wait. Reading the player and the challenge opens a transaction that
    keeps the connection until the request ends, so concurrent spawns used to
    hold the whole pool (30 connections in CTFd 3.8.9 with MariaDB) and every
    other CTFd page waited: 13.4s for the challenge list during 40 spawns.
    Call it only after every value needed from the database has been read.
    """
    db.session.close()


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


def _swarm_unavailable():
    """
    Response for any failure talking to Docker. Call it from inside an
    except block: logger.exception() records the active traceback, so the
    real cause stays in CTFd's logs while the player gets a clean 503.
    DockerException covers both an unreachable daemon/proxy (raised by
    docker.from_env() before any request) and APIError (the daemon answered
    with an error). RuntimeError is what swarm_manager's own retry loops
    raise when they give up.
    """
    logger.exception("Swarm request failed")
    return jsonify(
        success=False,
        error="The challenge service is temporarily unavailable. Please try again later walla kallem radhouen",
        code="swarm_unavailable",
        retryable=True,
    ), 503


@swarm_bp.route("/swarm/spawn/<int:challenge_id>", methods=["POST"])
@authed_only
# The same decorators as CTFd's challenge endpoint: challenges visible to this
# player, the CTF running (before its start, a visible challenge got an
# instance too), and a verified email when required.
@check_challenge_visibility
@during_ctf_time_only
@require_verified_emails
@ratelimit_by_team(limit=5, interval=10)
def swarm_spawn(challenge_id):
    challenge = SwarmChallengeModel.query.filter_by(id=challenge_id).first_or_404()
    _abort_unless_player_may_spawn(challenge)
    team_id = _team_id_for_current_user()
    settings = dict(
        image=challenge.docker_image,
        container_port=challenge.container_port,
        ttl_seconds=challenge.ttl_seconds,
        cpu_limit=challenge.cpu_limit,
        mem_limit_mb=challenge.mem_limit_mb,
    )
    _release_db_connection()

    try:
        info = spawn(challenge_id=challenge_id, team_id=team_id, **settings)
    except CapacityError as exc:
        return jsonify(success=False, error=str(exc)), 503
    except InstanceStartupError as exc:
        return jsonify(
            success=False,
            error=str(exc),
            code="instance_start_failed",
            retryable=True,
        ), 503
    except (DockerException, RuntimeError):
        return _swarm_unavailable()

    return jsonify(success=True, instance=_instance_to_dict(info))


@swarm_bp.route("/swarm/stop/<int:challenge_id>", methods=["POST"])
@authed_only
@ratelimit_by_team(limit=5, interval=10)
def swarm_stop(challenge_id):
    team_id = _team_id_for_current_user()
    _release_db_connection()
    try:
        stop(service_name_for(challenge_id, team_id))
    except (DockerException, RuntimeError):
        return _swarm_unavailable()
    return jsonify(success=True)


@swarm_bp.route("/swarm/status/<int:challenge_id>", methods=["GET"])
@authed_only
# Each status request is a Docker API call through the socket proxy, so a
# player looping on it loaded Docker for everyone (measured: 89/s from one
# player, all 200). 30 per 10s is far above what opening challenges needs.
@ratelimit_by_team(limit=30, interval=10, escalate=False)
def swarm_status(challenge_id):
    team_id = _team_id_for_current_user()
    try:
        info = status(service_name_for(challenge_id, team_id))
    except (DockerException, RuntimeError):
        return _swarm_unavailable()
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
    return redirect(url_for("ctfd_docker_swarm_routes.swarm_admin_list"))
