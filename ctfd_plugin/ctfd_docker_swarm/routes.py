from flask import Blueprint, jsonify

from CTFd.utils.decorators import authed_only
from CTFd.utils.user import get_current_team, get_current_user

from .models import SwarmChallengeModel
from .swarm_manager.interface import CapacityError
from .swarm_manager.manager import service_name_for, spawn, status, stop

swarm_bp = Blueprint("ctfd_docker_swarm_routes", __name__)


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


def _instance_to_dict(info):
    if info is None:
        return None
    return {
        "service_name": info.service_name,
        "subdomain": info.subdomain,
        "status": info.status.value,
        "started_at": info.started_at,
        "expires_at": info.expires_at,
    }


@swarm_bp.route("/swarm/spawn/<int:challenge_id>", methods=["POST"])
@authed_only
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
