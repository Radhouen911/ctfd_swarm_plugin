from CTFd.models import Challenges, db


class SwarmChallengeModel(Challenges):
    """
    Per-challenge Docker Swarm config, set once by the admin when creating
    the challenge. Joined-table inheritance off Challenges (same pattern as
    CTFd/plugins/dynamic_challenges): the shared columns (name, category,
    value, etc.) stay on the challenges table, these live in their own
    table joined by id, and CTFd picks the right one to load based on the
    challenges.type column matching SwarmChallenge.id ("swarm").
    """

    __mapper_args__ = {"polymorphic_identity": "swarm"}
    id = db.Column(
        db.Integer, db.ForeignKey("challenges.id", ondelete="CASCADE"), primary_key=True
    )

    docker_image = db.Column(db.String(256), nullable=False)
    container_port = db.Column(db.Integer, nullable=False)
    ttl_seconds = db.Column(db.Integer, nullable=False, default=3600)
    cpu_limit = db.Column(db.Float, nullable=False, default=0.5)
    mem_limit_mb = db.Column(db.Integer, nullable=False, default=256)
