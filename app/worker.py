"""Run a photo processing worker as a separate process."""
import signal
from .main import init, process_jobs, STOP


def stop_worker(*_):
    STOP.set()


if __name__ == "__main__":
    signal.signal(signal.SIGINT, stop_worker)
    signal.signal(signal.SIGTERM, stop_worker)
    init()
    process_jobs()
