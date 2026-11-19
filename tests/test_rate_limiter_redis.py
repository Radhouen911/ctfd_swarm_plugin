"""
The per-player request window (ratelimit_by_team) against a real Redis.

INCR and EXPIRE now run in one Lua script, which only a real Redis can show.
Uses SWARM_TEST_REDIS_URL (default redis://localhost:6379/15) and is skipped
when it isn't reachable. Every key gets a unique prefix, deleted afterwards.
CTFd itself is stubbed the same way as in test_rate_limiter.py.
"""
import os
import types
import uuid

import pytest

redis = pytest.importorskip("redis")
flask = pytest.importorskip("flask")

from test_rate_limiter import _load_routes_module

REDIS_URL = os.environ.get("SWARM_TEST_REDIS_URL", "redis://localhost:6379/15")


@pytest.fixture(scope="module")
def redis_client():
    client = redis.Redis.from_url(REDIS_URL, socket_connect_timeout=1)
    try:
        client.ping()
    except redis.exceptions.RedisError:
        pytest.skip(f"no Redis at {REDIS_URL}")
    yield client
    client.close()


@pytest.fixture
def limited(monkeypatch, redis_client):
    """A view wrapped in the real decorator (5 per 10s), plus its counter key."""
    routes, cache = _load_routes_module(monkeypatch)
    prefix = f"test_{uuid.uuid4().hex}_"
    cache.cache = types.SimpleNamespace(_write_client=redis_client, key_prefix=prefix)
    app = flask.Flask(__name__)

    @routes.ratelimit_by_team(limit=5, interval=10)
    def view():
        return "ok"

    def post():
        with app.test_request_context("/swarm/spawn/1", method="POST"):
            result = view()
            return 200 if result == "ok" else result[1]

    # user 1, team None -> falls back to the user id (see _team_id_for_current_user)
    counter = f"{prefix}swarm_rl:1:1:None"
    yield post, counter
    for key in redis_client.scan_iter(f"{prefix}*"):
        redis_client.delete(key)


def test_window_allows_the_limit_then_refuses(limited):
    post, _ = limited
    assert [post() for _ in range(6)] == [200, 200, 200, 200, 200, 429]


def test_first_request_starts_the_window_and_later_ones_dont_extend_it(limited, redis_client):
    post, counter = limited
    post()
    assert 9 <= redis_client.ttl(counter) <= 10
    redis_client.expire(counter, 4)  # as if 6s of the window had passed
    post()
    assert redis_client.ttl(counter) <= 4


def test_counter_left_without_expiry_recovers(limited, redis_client):
    post, counter = limited
    redis_client.set(counter, 50)  # what a failure between INCR and EXPIRE used to leave
    assert redis_client.ttl(counter) == -1

    assert post() == 429
    assert 9 <= redis_client.ttl(counter) <= 10  # the window now ends

    redis_client.delete(f"{counter}:blocked")  # skip the penalty cooldown
    redis_client.delete(counter)               # skip waiting out the window
    assert post() == 200
