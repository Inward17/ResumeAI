"""
Standalone resume-processing worker.

Run extra workers next to (or instead of) the API process to process large
batches faster — all of them share the queue in the hosted database:

    cd backend
    RESUME_WORKERS=8 python -m app.worker

Set RESUME_WORKERS=0 on the API process to make it API-only.
"""
import asyncio
import logging
import sys
import signal

from dotenv import load_dotenv

load_dotenv()

# Windows consoles default to cp1252, and logging an emoji there raises inside
# request handlers; never let a log line break a request
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

from app import telemetry
from app.database import client, ensure_indexes, ping_database
from app.services.resume_pipeline import process_resume_task
from app.services.task_queue import RESUME_WORKERS, task_queue

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def main():
    if not await ping_database():
        raise SystemExit("Cannot reach MongoDB — check MONGO_URL")
    await ensure_indexes()
    telemetry.setup()  # OpenTelemetry when configured (docs/OBSERVABILITY.md)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass

    task_queue.start(process_resume_task, max(RESUME_WORKERS, 1))
    try:
        await stop.wait()
    finally:
        await task_queue.stop()
        client.close()
        telemetry.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
