"""
Durable resume-processing queue backed by the MongoDB ``tasks`` collection.

Why: FastAPI ``BackgroundTasks`` run *sequentially* inside the request process,
so a batch of 100 resumes was processed one after another (parse + full
verification each) and anything still queued was lost on a restart or reload.

How it works:
  * The upload endpoint only stores the file and inserts a task with
    ``status="queued"``.
  * A dispatcher claims queued tasks atomically (``find_one_and_update``) and
    runs up to ``RESUME_WORKERS`` of them concurrently.
  * Running tasks send a heartbeat; tasks whose worker died (no heartbeat for
    ``TASK_STALE_SECONDS``) are re-queued, up to ``TASK_MAX_ATTEMPTS`` times.

Because claiming is atomic, any number of backend processes (or dedicated
``python -m app.worker`` processes) can share one hosted database safely.

Each claim gets a ``claim_id``. The handler's task writes go through ``claimed()``, so a
worker whose task was re-queued (it stopped heartbeating) and claimed again can't
overwrite the new run's status, and ``claim_taken()`` lets it drop its result.
"""
import os
import uuid
import socket
import time
import asyncio
import contextvars
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Optional

from pymongo import ReturnDocument

from app import telemetry
from app.database import db
from app.services import erasure, upload_store

logger = logging.getLogger(__name__)

RESUME_WORKERS = int(os.getenv("RESUME_WORKERS", "8"))
TASK_STALE_SECONDS = int(os.getenv("TASK_STALE_SECONDS", "300"))
TASK_HEARTBEAT_SECONDS = int(os.getenv("TASK_HEARTBEAT_SECONDS", "30"))
TASK_MAX_ATTEMPTS = int(os.getenv("TASK_MAX_ATTEMPTS", "3"))
TASK_POLL_SECONDS = float(os.getenv("TASK_POLL_SECONDS", "2"))

# Statuses written while a task is being worked on (see app/services/resume_pipeline.py).
IN_PROGRESS_STATUSES = ["processing", "parsed", "verifying"]
TERMINAL_STATUSES = ["done", "failed", "verification_failed"]
# Verify / Retry ("verify") and project-review ("project_review") runs carry their job_id
# so job and candidate cleanup removes them, but they aren't uploads: upload progress,
# reports and cover-letter pairing skip them
UPLOADS_ONLY = {"type": {"$nin": ["verify", "project_review"]}}

TaskHandler = Callable[[dict], Awaitable[None]]

# (task_id, claim filter, claim start time) of the task this coroutine is running for the queue, if any
_current_claim: contextvars.ContextVar = contextvars.ContextVar("task_claim", default=None)


def claimed(task_id: str) -> dict:
    """Filter for a task write: inside a queue run, only matches while this run still holds the claim."""
    current = _current_claim.get()
    if current and current[0] == task_id:
        return {"task_id": task_id, **current[1]}
    return {"task_id": task_id}


def current_run() -> Optional[tuple]:
    """(task_id, claim start time) of the queue run this coroutine belongs to, or None outside one."""
    current = _current_claim.get()
    return (current[0], current[2]) if current else None


async def claim_taken(task_id: str) -> bool:
    """True when this run's task was re-queued or claimed by another run, which saves the result.

    False while this run holds the claim, outside a queue run, and when the task is gone: it was
    deleted with its candidate or job, so the caller's removal cleanup must still run.
    """
    current = _current_claim.get()
    if not current or current[0] != task_id:
        return False
    doc = await db.tasks.find_one({"task_id": task_id}, {"worker_id": 1, "claim_id": 1})
    return bool(doc) and (doc.get("worker_id"), doc.get("claim_id")) != (current[1]["worker_id"], current[1]["claim_id"])


def _size_thread_pool(resume_workers: int):
    """Give asyncio.to_thread enough threads for this many resumes at once.

    A resume holds a thread while it waits for Gemini, a web search or its file's text. Python's
    default pool is CPU cores + 4 (6 threads on a 2-core server), so resumes queued for a thread
    and raising RESUME_WORKERS changed little. The threads mostly wait, and are only created when needed.
    """
    threads = 32 + 2 * max(resume_workers, 0)
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(threads, thread_name_prefix="asyncio"))


class TaskQueue:
    def __init__(self):
        self.worker_id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self._handler: Optional[TaskHandler] = None
        self._slots: Optional[asyncio.Semaphore] = None
        self._wakeup: Optional[asyncio.Event] = None
        self._dispatcher: Optional[asyncio.Task] = None
        self._keeper: Optional[asyncio.Task] = None  # upload_store.finish_pending
        self._running: set = set()

    @property
    def started(self) -> bool:
        return self._dispatcher is not None

    def start(self, handler: TaskHandler, concurrency: int = RESUME_WORKERS):
        if self.started:
            return
        _size_thread_pool(concurrency)  # an API-only process (0) runs blocking calls in threads too
        if concurrency <= 0:
            return
        self._handler = handler
        self._slots = asyncio.Semaphore(concurrency)
        self._wakeup = asyncio.Event()
        self._dispatcher = asyncio.create_task(self._dispatch_loop())
        logger.info("Task queue started: worker=%s concurrency=%d", self.worker_id, concurrency)

    async def stop(self):
        if not self.started:
            return
        self._dispatcher.cancel()
        for task in list(self._running):
            task.cancel()
        if self._keeper is not None:
            self._keeper.cancel()
        await asyncio.gather(self._dispatcher, *self._running, *filter(None, [self._keeper]), return_exceptions=True)
        self._dispatcher = None
        # Hand interrupted tasks back right away, so another instance picks them up now
        # instead of after TASK_STALE_SECONDS. A shutdown (redeploy) isn't the task's
        # fault, so it doesn't count as an attempt. If this fails (or the process is
        # killed), recover_stale_tasks() re-queues them once their heartbeat expires.
        try:
            released = await db.tasks.update_many(
                {"worker_id": self.worker_id, "status": {"$in": IN_PROGRESS_STATUSES}},
                {"$set": {"status": "queued"}, "$unset": {"worker_id": ""}, "$inc": {"attempts": -1}},
            )
            if released.modified_count:
                logger.info("Re-queued %d interrupted tasks", released.modified_count)
        except Exception:
            logger.warning("Could not re-queue interrupted tasks; stale recovery will", exc_info=True)
        logger.info("Task queue stopped: worker=%s", self.worker_id)

    def notify(self):
        """Wake the dispatcher right away (called after new tasks are inserted)."""
        if self._wakeup is not None:
            self._wakeup.set()

    async def _keep_originals(self):
        try:
            await upload_store.finish_pending()
        except Exception:
            logger.exception("Moving original resumes to R2 failed")

    async def _dispatch_loop(self):
        last_recovery = datetime.min
        while True:
            try:
                if (datetime.utcnow() - last_recovery).total_seconds() >= TASK_HEARTBEAT_SECONDS:
                    await recover_stale_tasks()
                    # Resume files a candidate removal couldn't delete (read-only volume, permissions)
                    await erasure.retry_file_cleanup()
                    # Calendar events a booking created but couldn't record or take back
                    await erasure.retry_unsaved_events()
                    # Original resumes waiting for R2; on its own, so a slow R2 never holds up the queue
                    if self._keeper is None or self._keeper.done():
                        self._keeper = asyncio.create_task(self._keep_originals())
                    last_recovery = datetime.utcnow()

                await self._slots.acquire()
                try:
                    self._wakeup.clear()
                    task = await self._claim()
                except BaseException:
                    # The slot only passes to a worker once a task is claimed;
                    # keeping it on a failed claim would shrink concurrency for good
                    self._slots.release()
                    raise
                if task is None:
                    self._slots.release()
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=TASK_POLL_SECONDS)
                    except asyncio.TimeoutError:
                        pass
                    continue

                runner = asyncio.create_task(self._run(task))
                self._running.add(runner)
                runner.add_done_callback(self._running.discard)
            except asyncio.CancelledError:
                raise
            except Exception:
                # e.g. the database is briefly unreachable — back off and retry.
                logger.exception("Task dispatcher error")
                await asyncio.sleep(TASK_POLL_SECONDS)

    async def _claim(self) -> Optional[dict]:
        """Claim the next task, sharing the workers fairly between workspaces.

        The workspace with the fewest tasks in progress (across every instance) goes first,
        ties broken by its oldest queued task, so one workspace's large batch can't hold up
        the others. Within a workspace tasks run oldest first. Tasks queued before org_id
        was stored form one group (org_id None).
        """
        busy = {row["_id"]: row["n"] async for row in db.tasks.aggregate([
            {"$match": {"status": {"$in": IN_PROGRESS_STATUSES}}},
            {"$group": {"_id": "$org_id", "n": {"$sum": 1}}},
        ])}
        waiting = [row async for row in db.tasks.aggregate([
            {"$match": {"status": "queued"}},
            {"$sort": {"org_id": 1, "created_at": 1}},
            {"$group": {"_id": "$org_id", "oldest": {"$first": "$created_at"}}},
        ])]
        waiting.sort(key=lambda row: (busy.get(row["_id"], 0), row["oldest"]))
        now = datetime.utcnow()
        for row in waiting:
            # Atomic per task; if another instance took this workspace's last task, try the next
            task = await db.tasks.find_one_and_update(
                {"status": "queued", "org_id": row["_id"]},
                {
                    "$set": {"status": "processing", "worker_id": self.worker_id, "claim_id": uuid.uuid4().hex,
                             "started_at": now, "heartbeat_at": now},
                    "$inc": {"attempts": 1},
                },
                sort=[("created_at", 1)],
                return_document=ReturnDocument.AFTER,
            )
            if task:
                return task
        return None

    async def _run(self, task: dict):
        task_id = task["task_id"]
        _current_claim.set((task_id, {"worker_id": self.worker_id, "claim_id": task.get("claim_id")},
                            task.get("started_at")))
        heartbeat = asyncio.create_task(self._heartbeat(task_id))
        started, outcome, error_type = time.monotonic(), "cancelled", None
        # Continues the trace of the upload request that queued the task (app.telemetry)
        with telemetry.task_span(task) as span:
            try:
                await self._handler(task)
                outcome = await _final_status(task_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                outcome, error_type = "crashed", type(exc).__name__
                telemetry.record_error(span, exc)
                logger.exception("Task %s crashed", task_id)
                await db.tasks.update_one(
                    claimed(task_id),
                    # Exception type only: the tasks API returns this; the detail is in the log above
                    {"$set": {"status": "failed", "completed_at": datetime.utcnow(),
                              "error": "Processing failed. Re-upload the resume to retry."}},
                )
            finally:
                if outcome != "cancelled":
                    telemetry.task_finished(span, outcome, time.monotonic() - started, error_type)
                heartbeat.cancel()
                self._slots.release()

    async def _heartbeat(self, task_id: str):
        while True:
            await asyncio.sleep(TASK_HEARTBEAT_SECONDS)
            try:
                await db.tasks.update_one(
                    claimed(task_id),
                    {"$set": {"heartbeat_at": datetime.utcnow()}},
                )
            except Exception:
                logger.warning("Heartbeat failed for task %s", task_id, exc_info=True)


async def _final_status(task_id: str) -> str:
    """How the handler left the task (done, failed, verification_failed...), for task metrics only."""
    if not telemetry.enabled:
        return "done"
    doc = await db.tasks.find_one({"task_id": task_id}, {"status": 1})
    return (doc or {}).get("status") or "unknown"


async def recover_stale_tasks():
    """Re-queue tasks whose worker stopped sending heartbeats (crash, restart, deploy)."""
    cutoff = datetime.utcnow() - timedelta(seconds=TASK_STALE_SECONDS)
    stale = {"status": {"$in": IN_PROGRESS_STATUSES}, "heartbeat_at": {"$lt": cutoff}}

    exhausted = await db.tasks.update_many(
        {**stale, "attempts": {"$gte": TASK_MAX_ATTEMPTS}},
        {"$set": {"status": "failed", "completed_at": datetime.utcnow(),
                  "error": "Processing stopped several times. Re-upload the resume to retry."},
         "$unset": {"resume_snapshot": ""}},  # resume data kept only until its application has it
    )
    requeued = await db.tasks.update_many(
        {**stale, "attempts": {"$lt": TASK_MAX_ATTEMPTS}},
        {"$set": {"status": "queued"}, "$unset": {"worker_id": ""}},
    )
    # Tasks left behind by the old BackgroundTasks code (claimed, but no heartbeat).
    # Queued tasks are never expired here: waiting isn't a failure, and they run in turn.
    expired = await db.tasks.update_many(
        {"status": {"$in": IN_PROGRESS_STATUSES}, "heartbeat_at": {"$exists": False},
         "created_at": {"$lt": cutoff}},
        {"$set": {"status": "failed", "completed_at": datetime.utcnow(),
                  "error": "Processing was interrupted; please re-upload this resume"},
         "$unset": {"resume_snapshot": ""}},
    )
    if exhausted.modified_count or requeued.modified_count or expired.modified_count:
        logger.warning(
            "Recovered stale tasks: requeued=%d failed=%d expired=%d",
            requeued.modified_count, exhausted.modified_count, expired.modified_count,
        )


task_queue = TaskQueue()
