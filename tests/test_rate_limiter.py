import importlib
import sys
import types

import pytest


def _load_routes_module(monkeypatch):
    cache_module = types.ModuleType("CTFd.cache")
    cache_module.cache = types.SimpleNamespace()

    decorators_module = types.ModuleType("CTFd.utils.decorators")
    decorators_module.admins_only = lambda function: function
    decorators_module.authed_only = lambda function: function
    decorators_module.during_ctf_time_only = lambda function: function
    decorators_module.require_verified_emails = lambda function: function

    visibility_module = types.ModuleType("CTFd.utils.decorators.visibility")
    visibility_module.check_challenge_visibility = lambda function: function

    user_module = types.ModuleType("CTFd.utils.user")
    user_module.get_current_team = lambda: None
    user_module.get_current_user = lambda: types.SimpleNamespace(id=1)
    user_module.is_admin = lambda: False

    models_module = types.ModuleType("ctfd_docker_swarm.models")
    models_module.SwarmChallengeModel = object

    ctfd_models_module = types.ModuleType("CTFd.models")
    ctfd_models_module.db = types.SimpleNamespace(session=types.SimpleNamespace(close=lambda: None))
    ctfd_models_module.Challenges = object
    ctfd_models_module.Solves = object

    ctfd_module = types.ModuleType("CTFd")
    utils_module = types.ModuleType("CTFd.utils")
    package_module = types.ModuleType("ctfd_docker_swarm")
    package_module.__path__ = ["ctfd_plugin/ctfd_docker_swarm"]

    monkeypatch.setitem(sys.modules, "CTFd", ctfd_module)
    monkeypatch.setitem(sys.modules, "CTFd.cache", cache_module)
    monkeypatch.setitem(sys.modules, "CTFd.models", ctfd_models_module)
    monkeypatch.setitem(sys.modules, "CTFd.utils", utils_module)
    monkeypatch.setitem(sys.modules, "CTFd.utils.decorators", decorators_module)
    monkeypatch.setitem(sys.modules, "CTFd.utils.decorators.visibility", visibility_module)
    monkeypatch.setitem(sys.modules, "CTFd.utils.user", user_module)
    monkeypatch.setitem(sys.modules, "ctfd_docker_swarm", package_module)
    monkeypatch.setitem(sys.modules, "ctfd_docker_swarm.models", models_module)

    sys.modules.pop("ctfd_docker_swarm.routes", None)
    return importlib.import_module("ctfd_docker_swarm.routes"), cache_module.cache


class FakeRedis:
    def __init__(self):
        self.penalty_level = 0
        self.blocked_ttl = 0
        self.calls = []

    def eval(self, script, key_count, penalty_key, blocked_key, state_ttl, max_level, max_seconds):
        self.calls.append(
            (script, key_count, penalty_key, blocked_key, state_ttl, max_level, max_seconds)
        )
        self.penalty_level = min(self.penalty_level + 1, int(max_level))
        cooldown = min(
            int(max_seconds), 5 * (2 ** (self.penalty_level - 1))
        )
        self.blocked_ttl = max(self.blocked_ttl, cooldown)
        return self.blocked_ttl, self.penalty_level


def test_penalty_formula_caps_before_large_exponent(monkeypatch):
    routes, _ = _load_routes_module(monkeypatch)

    assert [routes._penalty_seconds(level) for level in range(1, 7)] == [
        5,
        10,
        20,
        40,
        60,
        60,
    ]
    assert routes._penalty_seconds(10**100) == 60


def test_record_violation_uses_atomic_redis_script_and_escalates(monkeypatch):
    routes, cache = _load_routes_module(monkeypatch)
    redis_client = FakeRedis()
    cache.cache = types.SimpleNamespace(
        _write_client=redis_client,
        key_prefix="ctf:",
    )

    assert routes._record_rate_limit_violation("swarm_rl:1:2:spawn") == (5, 1)
    assert routes._record_rate_limit_violation("swarm_rl:1:2:spawn") == (10, 2)
    assert routes._record_rate_limit_violation("swarm_rl:1:2:spawn") == (20, 3)
    assert routes._record_rate_limit_violation("swarm_rl:1:2:spawn") == (40, 4)
    assert routes._record_rate_limit_violation("swarm_rl:1:2:spawn") == (60, 5)
    assert routes._record_rate_limit_violation("swarm_rl:1:2:spawn") == (60, 5)

    script, key_count, penalty_key, blocked_key, state_ttl, max_level, max_seconds = (
        redis_client.calls[-1]
    )
    assert "SETEX" in script
    assert "TTL" in script
    assert key_count == 2
    assert penalty_key == "ctf:swarm_rl:1:2:spawn:penalty"
    assert blocked_key == "ctf:swarm_rl:1:2:spawn:blocked"
    assert state_ttl == 300
    assert max_level == 5
    assert max_seconds == 60


def test_redis_backend_failure_is_explicit(monkeypatch):
    routes, cache = _load_routes_module(monkeypatch)
    cache.cache = object()

    with pytest.raises(RuntimeError, match="requires CTFd's Redis cache backend"):
        routes._record_rate_limit_violation("swarm_rl:1:2:spawn")
