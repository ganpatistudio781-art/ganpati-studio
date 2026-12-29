"""Optional Redis wakeups for the durable photo job queue."""
import os
import logging
from functools import lru_cache
from threading import Event

log = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def broker():
    url = os.environ.get("STUDIO_REDIS_URL")
    if not url:
        return None
    import redis
    return redis.Redis.from_url(url, socket_connect_timeout=3, socket_timeout=4)


def notify():
    client = broker()
    if client:
        try:
            client.lpush("ganpati:jobs:wakeup", "photo")
            client.ltrim("ganpati:jobs:wakeup", 0, 999)
        except Exception:
            log.exception("Queue wakeup failed; workers also poll the database")


def wait(stop: Event):
    client = broker()
    if client:
        try:
            client.blpop("ganpati:jobs:wakeup", timeout=2)
            return
        except Exception:
            log.exception("Queue wait failed; polling the database")
    stop.wait(0.5)
