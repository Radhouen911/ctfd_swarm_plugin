from flask import Blueprint

from CTFd.plugins import register_admin_plugin_menu_bar, register_plugin_assets_directory
from CTFd.plugins.challenges import CHALLENGE_CLASSES, BaseChallenge
from CTFd.plugins.migrations import upgrade

from .models import SwarmChallengeModel
from .reaper import start_reaper
from .routes import swarm_bp


class SwarmChallenge(BaseChallenge):
    id = "swarm"
    name = "swarm"
    templates = {
        "create": "/plugins/ctfd_docker_swarm/assets/create.html",
        "update": "/plugins/ctfd_docker_swarm/assets/update.html",
        "view": "/plugins/ctfd_docker_swarm/assets/view.html",
    }
    scripts = {
        "create": "/plugins/ctfd_docker_swarm/assets/create.js",
        "update": "/plugins/ctfd_docker_swarm/assets/update.js",
        "view": "/plugins/ctfd_docker_swarm/assets/view.js",
    }
    route = "/plugins/ctfd_docker_swarm/assets/"
    blueprint = Blueprint(
        "ctfd_docker_swarm", __name__, template_folder="templates", static_folder="assets"
    )
    challenge_model = SwarmChallengeModel

    @classmethod
    def read(cls, challenge):
        """
        BaseChallenge.read() only returns the base Challenges columns as an
        explicit dict - our docker_image/container_port/etc. exist on the
        DB row (create() saves them fine via **data on the model) but
        won't reach the admin/player-facing JS unless added here too.
        """
        challenge = SwarmChallengeModel.query.filter_by(id=challenge.id).first()
        data = super().read(challenge)
        data.update(
            {
                "docker_image": challenge.docker_image,
                "container_port": challenge.container_port,
                "ttl_seconds": challenge.ttl_seconds,
                "cpu_limit": challenge.cpu_limit,
                "mem_limit_mb": challenge.mem_limit_mb,
            }
        )
        return data


def load(app):
    upgrade(plugin_name="ctfd_docker_swarm")
    CHALLENGE_CLASSES["swarm"] = SwarmChallenge
    register_plugin_assets_directory(app, base_path="/plugins/ctfd_docker_swarm/assets/")
    app.register_blueprint(swarm_bp)
    register_admin_plugin_menu_bar(title="Swarm Instances", route="/admin/swarm")
    start_reaper()
