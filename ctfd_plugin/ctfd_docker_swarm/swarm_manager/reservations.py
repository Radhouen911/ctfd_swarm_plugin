"""
Instance caps that hold under concurrency.

Counting the running services and then creating one is two steps, so
concurrent spawns all counted before any of them created anything: in a
burst test, 40 spawns against a global cap of 20 all succeeded, and one team
got 6 instances against a team cap of 3.

Redis runs one command at a time, and a Lua script runs as a single step, so
"check both caps and take a slot" can't interleave with another spawn. Slots
live in two sorted sets (member = service name, score = reservation time):

    <prefix>swarm:slots           every reserved instance  -> global count
    <prefix>swarm:team:<team_id>  that team's instances    -> team count

Docker stays the source of truth. reconcile() rebuilds the sets from the
services Docker reports: slots older than RECONCILE_GRACE_SECONDS with no
service are dropped (leaked by a crash), and services missing from Redis are
added back (lost when Redis restarted). The grace keeps a slot whose service
is still being created.

Only needs a redis-py client, so swarm_manager stays free of CTFd. The service
name format (chal-<challenge>-team-<team>) is relied on to find a stale slot's
team. Uses dynamic keys inside Lua, which is fine on a single Redis (what CTFd
runs) but not on Redis Cluster.
"""
import time

from redis.exceptions import RedisError

from .interface import CapacityError

RECONCILE_GRACE_SECONDS = 120

# Returns {code, count}: 0 = slot taken now, 1 = already held (a re-click),
# 2 = cluster full, 3 = team full. count is the total that refused it.
_RESERVE_SCRIPT = """
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then
    return {1, 0}
end
local total = redis.call('ZCARD', KEYS[1])
if total >= tonumber(ARGV[3]) then
    return {2, total}
end
local team = redis.call('ZCARD', KEYS[2])
if team >= tonumber(ARGV[4]) then
    return {3, team}
end
redis.call('ZADD', KEYS[1], ARGV[2], ARGV[1])
redis.call('ZADD', KEYS[2], ARGV[2], ARGV[1])
return {0, 0}
"""

# KEYS: slots, synced marker. ARGV: now, grace, team key prefix, then
# name/team pairs for every live service. Returns {removed, added}.
_RECONCILE_SCRIPT = """
local now, grace, team_prefix = tonumber(ARGV[1]), tonumber(ARGV[2]), ARGV[3]
local live = {}
for i = 4, #ARGV, 2 do
    live[ARGV[i]] = ARGV[i + 1]
end

local removed = 0
for _, name in ipairs(redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now - grace)) do
    if not live[name] then
        redis.call('ZREM', KEYS[1], name)
        local team = string.match(name, '%-team%-(%d+)$')
        if team then
            redis.call('ZREM', team_prefix .. team, name)
        end
        removed = removed + 1
    end
end

local added = 0
for name, team in pairs(live) do
    if not redis.call('ZSCORE', KEYS[1], name) then
        redis.call('ZADD', KEYS[1], now, name)
        redis.call('ZADD', team_prefix .. team, now, name)
        added = added + 1
    end
end

redis.call('SET', KEYS[2], now)
return {removed, added}
"""


class Reservations:
    def __init__(self, redis_client, prefix: str = ""):
        self._redis = redis_client
        self._slots_key = f"{prefix}swarm:slots"
        self._team_prefix = f"{prefix}swarm:team:"
        self._synced_key = f"{prefix}swarm:synced"

    def _team_key(self, team_id) -> str:
        return f"{self._team_prefix}{team_id}"

    def reserve(self, service_name: str, team_id: int, global_cap: int, team_cap: int) -> bool:
        """
        Take a slot for service_name or raise CapacityError. Returns True if
        this call took the slot, False if it was already held (a second click
        for the same instance), so only the caller that took it releases it.
        """
        try:
            code, count = self._redis.eval(
                _RESERVE_SCRIPT, 2, self._slots_key, self._team_key(team_id),
                service_name, time.time(), global_cap, team_cap,
            )
        except RedisError as exc:
            raise RuntimeError("Could not reach Redis to reserve an instance slot") from exc

        if code == 2:
            raise CapacityError(
                f"cluster is at capacity ({count}/{global_cap} running instances) - "
                "try again once some instances are stopped"
            )
        if code == 3:
            raise CapacityError(
                f"your team already has {count}/{team_cap} instances running - "
                "stop one before starting another"
            )
        return code == 0

    def release(self, service_name: str, team_id: int) -> None:
        try:
            pipe = self._redis.pipeline(transaction=True)
            pipe.zrem(self._slots_key, service_name)
            pipe.zrem(self._team_key(team_id), service_name)
            pipe.execute()
        except RedisError as exc:
            raise RuntimeError("Could not reach Redis to release an instance slot") from exc

    def reconcile(self, live: dict, now: float | None = None) -> tuple[int, int]:
        """
        Make Redis match Docker. live maps every existing service name to its
        team id. Returns (stale slots removed, missing slots added).
        """
        args = []
        for name, team in live.items():
            args += [name, str(team)]
        try:
            removed, added = self._redis.eval(
                _RECONCILE_SCRIPT, 2, self._slots_key, self._synced_key,
                now if now is not None else time.time(), RECONCILE_GRACE_SECONDS,
                self._team_prefix, *args,
            )
        except RedisError as exc:
            raise RuntimeError("Could not reach Redis to reconcile instance slots") from exc
        return int(removed), int(added)

    def ensure_synced(self, live_services) -> None:
        """
        Rebuild from Docker before the first reservation after Redis lost its
        data (or on first use), so counts never start from zero while
        instances are running. live_services is called only when needed.
        """
        try:
            synced = self._redis.exists(self._synced_key)
        except RedisError as exc:
            raise RuntimeError("Could not reach Redis to check instance slots") from exc
        if not synced:
            self.reconcile(live_services())
