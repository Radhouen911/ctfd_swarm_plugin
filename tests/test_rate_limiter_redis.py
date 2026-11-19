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
def make_limited(monkeypatch, redis_client):
    """
    Build a view wrapped in the real decorator. Returns (call, counter key);
    call() makes one request and returns its HTTP status.
    """
    routes, cache = _load_routes_module(monkeypatch)
    prefix = f"test_{uuid.uuid4().hex}_"
    cache.cache = types.SimpleNamespace(_write_client=redis_client, key_prefix=prefix)
    app = flask.Flask(__name__)

    def make(limit=5, interval=10, escalate=True, method="POST"):
        @routes.ratelimit_by_team(limit=limit, interval=interval, escalate=escalate)
        def view():
            return "ok"

        def call():
            with app.test_request_context("/swarm/x/1", method=method):
                result = view()
                return 200 if result == "ok" else result[1]

        # user 1, team None -> falls back to the user id (see _team_id_for_current_user)
        return call, f"{prefix}swarm_rl:1:1:None"

    yield make
    for key in redis_client.scan_iter(f"{prefix}*"):
        redis_client.delete(key)


@pytest.fixture
def limited(make_limited):
    """Spawn/Stop settings: 5 per 10s, escalating penalty."""
    return make_limited()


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


# --- Status: GET, no escalating penalty (review item 9.3) ----------------------

def test_get_requests_are_counted_too(make_limited):
    call, _ = make_limited(limit=3, escalate=False, method="GET")
    assert [call() for _ in range(4)] == [200, 200, 200, 429]


def test_without_escalation_no_penalty_is_recorded(make_limited, redis_client):
    call, counter = make_limited(limit=3, escalate=False, method="GET")
    for _ in range(10):
        call()
    assert not redis_client.exists(f"{counter}:blocked")
    assert not redis_client.exists(f"{counter}:penalty")


def test_without_escalation_the_window_end_lets_requests_through(make_limited, redis_client):
    call, counter = make_limited(limit=3, escalate=False, method="GET")
    for _ in range(5):
        call()
    assert call() == 429
    redis_client.delete(counter)  # the window ended
    assert call() == 200
