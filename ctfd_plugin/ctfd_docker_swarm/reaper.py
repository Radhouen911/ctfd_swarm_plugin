import logging
import time
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler

from .swarm_manager.manager import list_instances, stop, sync_reservations

logger = logging.getLogger(__name__)

REAPER_INTERVAL_SECONDS = 60

# APScheduler's "interval" trigger fires the first run immediately by
# default. Right after this container (re)starts, a sibling container
# like docker-proxy may not be DNS-resolvable yet for a few seconds -
# confirmed on a real deploy: the very first tick failed with
# NameResolutionError, then every tick after succeeded once things
# settled. Delaying the first run avoids racing that window at all,
# rather than just tolerating the failure when it happens.
REAPER_STARTUP_DELAY_SECONDS = 15


def reap_expired_instances() -> None:
    """
    Stop every running instance whose TTL has passed. Runs on a schedule,
    not triggered by any request, so there's no caller to report errors
    to - log and keep going on any single instance's failure rather than
    letting one bad stop() call kill the whole sweep.

    list_instances() itself (not just stop()) needs the same treatment:
    it's a Docker API call too, and can transiently fail - e.g. right
    after this container restarts, before the docker-proxy container's
    DNS entry has fully settled. Without this, that one bad tick surfaces
    as an unhandled APScheduler job exception instead of a quiet retry on
    the next scheduled run 60s later.
    """
    now = time.time()
    try:
        instances = list_instances()
    except Exception:
        logger.exception("swarm reaper: failed to list instances, will retry next run")
        return

    for info in instances:
        if info.expires_at >= now:
            continue
        try:
            stop(info.service_name)
            logger.info("swarm reaper: stopped expired instance %s", info.service_name)
        except Exception:
            logger.exception("swarm reaper: failed to stop %s", info.service_name)

    # After the stops, so the slots of instances just reaped are already gone.
    try:
        sync_reservations()
    except Exception:
        logger.exception("swarm reaper: failed to reconcile instance slots, will retry next run")


def start_reaper() -> BackgroundScheduler:
    scheduler = BackgroundScheduler()
    first_run = datetime.now(timezone.utc) + timedelta(seconds=REAPER_STARTUP_DELAY_SECONDS)
    scheduler.add_job(
        reap_expired_instances,
        "interval",
        seconds=REAPER_INTERVAL_SECONDS,
        id="swarm_reaper",
        replace_existing=True,
        next_run_time=first_run,
    )
    scheduler.start()
    return scheduler
