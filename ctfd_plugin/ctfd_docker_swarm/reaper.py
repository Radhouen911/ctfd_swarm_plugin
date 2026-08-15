import logging
import time

from apscheduler.schedulers.background import BackgroundScheduler

from .swarm_manager.manager import list_instances, stop

logger = logging.getLogger(__name__)

REAPER_INTERVAL_SECONDS = 60


def reap_expired_instances() -> None:
    """
    Stop every running instance whose TTL has passed. Runs on a schedule,
    not triggered by any request, so there's no caller to report errors
    to - log and keep going on any single instance's failure rather than
    letting one bad stop() call kill the whole sweep.
    """
    now = time.time()
    for info in list_instances():
        if info.expires_at >= now:
            continue
        try:
            stop(info.service_name)
            logger.info("swarm reaper: stopped expired instance %s", info.service_name)
        except Exception:
            logger.exception("swarm reaper: failed to stop %s", info.service_name)


def start_reaper() -> BackgroundScheduler:
    scheduler = BackgroundScheduler()
    scheduler.add_job(
        reap_expired_instances,
        "interval",
        seconds=REAPER_INTERVAL_SECONDS,
        id="swarm_reaper",
        replace_existing=True,
    )
    scheduler.start()
    return scheduler
