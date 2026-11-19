"""Start every worker against Orkes (or any Conductor server):

    python -m workers.main

Workers poll the server over outbound HTTPS, so they (and the mock banks they
call) can run on a laptop or inside the bank network: Orkes Cloud never needs
to reach them. Reads CONDUCTOR_SERVER_URL, CONDUCTOR_AUTH_KEY and
CONDUCTOR_AUTH_SECRET from the environment (or .env).
"""
import logging
import os

from scripts.env import load_env

load_env()
# Workers are I/O bound, so threads are enough and start much faster than
# one process per worker.
os.environ.setdefault("CONDUCTOR_WORKER_ISOLATION", "thread")

from conductor.client.automator.task_handler import TaskHandler  # noqa: E402
from conductor.client.configuration.configuration import Configuration  # noqa: E402

from orchestration.runtime import WORKER_MODULES  # noqa: E402

MODULES = WORKER_MODULES


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = Configuration()
    logging.info("Polling %s for tasks", config.host)
    handler = TaskHandler(configuration=config, scan_for_annotated_workers=True, import_modules=MODULES)
    handler.start_processes()
    try:
        handler.join_processes()
    except KeyboardInterrupt:
        handler.stop_processes()


if __name__ == "__main__":
    main()
