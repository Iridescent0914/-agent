"""Dedicated PDF process for production, without importing any model workers."""
from concurrent.futures import ThreadPoolExecutor
import logging
import signal
import threading
from app.core.config import get_settings
from app.services.assignment_export_worker import process_one, cleanup


def main():
    logging.basicConfig(level=logging.INFO)
    if get_settings().app_env == 'production':
        from app.core.database import verify_runtime_database
        verify_runtime_database()
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    def lane():
        while not stop.is_set():
            try:
                if process_one(stop=stop):
                    continue
            except Exception as exc:
                logging.error('export worker failed (%s)', type(exc).__name__)
            stop.wait(2)
    with ThreadPoolExecutor(max_workers=get_settings().assignment_export_concurrency) as executor:
        workers = [executor.submit(lane) for _ in range(get_settings().assignment_export_concurrency)]
        while not stop.is_set():
            try:
                cleanup()
            except Exception as exc:
                logging.error('export cleanup failed (%s)', type(exc).__name__)
            stop.wait(300)
        for worker in workers:
            worker.result()


if __name__ == '__main__':
    main()
