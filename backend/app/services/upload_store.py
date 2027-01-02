"""
Uploaded resume files, kept in MongoDB (``upload_files``) between the upload and its processing.

Any backend instance or ``python -m app.worker`` can then process a task, and a
restart or redeploy (Hugging Face, Render: local disk is wiped) loses nothing.
No instance keeps its own copy: the parser and PDF tools read from a path, so the
worker writes the file to a temporary directory only while it works on it
(``local_copy``), and removes it when done, whether the task succeeded, failed or raised.
Deleting the database copy therefore deletes the file everywhere.

One document per file: uploads are capped at MAX_UPLOAD_MB (10 MB), well under
MongoDB's 16 MB document limit, so GridFS's chunking isn't needed.

Files are deleted when their task is done or its job is deleted; a TTL index
(app.database) removes any left behind by a crashed or failed task.

Keeping originals: with Cloudflare R2 configured (app.services.object_store), the file of an
application's current resume moves to R2 once the application is saved, so recruiters can
download it. ``resume_files`` has one record per kept file (``_id`` = stored name):

- ``start_keeping`` writes the record (``stored`` False) after the resume was read; the
  MongoDB copy stays for up to PENDING_DAYS.
- ``finish_keeping`` copies it to R2, sets ``stored`` and deletes the MongoDB copy. If R2 is
  down, the task dispatcher's sweep (``finish_pending``) tries again.
- A file no application uses (replaced by a newer upload, job or candidate deleted meanwhile)
  is deleted instead. It is checked again after the copy: a removal deletes the application
  first and its files afterwards, so either that check or the removal finds the object.

``delete`` and ``resume_pipeline.delete_stored_uploads`` remove the R2 object too.
"""
import asyncio
import hashlib
import logging
import os
import shutil
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from bson import Binary

from app.database import db
from app.services import object_store

logger = logging.getLogger(__name__)

# How long an unprocessed upload is kept (TASK_MAX_QUEUE_AGE_HOURS + 24 h, 48 h by default);
# a queued task whose file is gone by then fails with a clear re-upload message
KEEP_HOURS = int(os.getenv("TASK_MAX_QUEUE_AGE_HOURS", "24")) + 24


PENDING_DAYS = 7  # how long a file waits in MongoDB for R2


class UploadMissing(FileNotFoundError):
    """Neither the database, R2 nor this instance's disk has the upload."""


def _write(path: str, content: bytes):
    with open(path, "wb") as f:
        f.write(content)


def _remove(path: str):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


# ponytail: one document per file; move to GridFS if MAX_UPLOAD_MB ever goes past ~15
async def save(name: str, content: bytes):
    """Store an upload in the database (the only copy until a worker processes it)."""
    now = datetime.utcnow()
    await db.upload_files.replace_one(
        {"_id": name},
        {"data": Binary(content), "size": len(content), "created_at": now,
         "expires_at": now + timedelta(hours=KEEP_HOURS)},
        upsert=True,
    )


@asynccontextmanager
async def local_copy(name: str, directory: str):
    """Yield a local path to the upload for the duration of the ``async with`` block.

    The copy is written to a fresh temporary directory and removed on exit, however the
    block ends. Files saved in ``directory`` before uploads moved to the database are used
    in place (``delete`` removes them). A kept original comes from R2. UploadMissing when none has it.
    """
    legacy = os.path.join(directory, os.path.basename(name))
    if await asyncio.to_thread(os.path.exists, legacy):
        yield legacy
        return
    content = await read(name)
    tmp = await asyncio.to_thread(tempfile.mkdtemp, prefix="resumeai-upload-")
    try:
        # Same file name, so parsers that look at the extension still work
        path = os.path.join(tmp, os.path.basename(name))
        await asyncio.to_thread(_write, path, content)
        yield path
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp, True)


async def delete(name: str | None, directory: str):
    """Remove the upload from the database and R2 (and a pre-database copy on this disk); a missing file is fine.
    Raises OSError (StorageError for R2) when a copy is left; calling it again finishes the deletion."""
    if not name:
        return
    await db.upload_files.delete_one({"_id": name})
    await asyncio.to_thread(_remove, os.path.join(directory, os.path.basename(name)))
    await _delete_kept(name)


# ── Originals kept in R2 ────────────────────────────────────────────────

def object_key(name: str) -> str:
    """Name of the R2 object: a hash, because the stored name usually carries the candidate's name."""
    return "resumes/" + hashlib.sha256(name.encode()).hexdigest()


def display_name(name: str) -> str:
    """The name the file was uploaded with (stored as ``<uuid>_<name>``)."""
    return name[37:] if name[36:37] == "_" else name


async def read(name: str) -> bytes:
    """An upload's content, from the database or R2. UploadMissing when neither has it, StorageError when R2 is down."""
    doc = await db.upload_files.find_one({"_id": name}, {"data": 1})
    if doc:
        return bytes(doc["data"])
    content = None
    if await db.resume_files.find_one({"_id": name}, {"_id": 1}):
        content = await object_store.get(object_key(name))
    if content is None:
        raise UploadMissing(name)
    return content


async def _delete_kept(name: str) -> None:
    """The R2 object, then its record, so a failed deletion still has the record to retry from."""
    if await db.resume_files.find_one({"_id": name}, {"_id": 1}):
        await object_store.delete(object_key(name))
        await db.resume_files.delete_one({"_id": name})


async def start_keeping(name: str, *, task_id: str, job_id: str, candidate_id: str, org_id: str | None) -> None:
    """Keep this upload once its application is saved (finish_keeping); until then it stays in the database."""
    now = datetime.utcnow()
    got = await db.upload_files.update_one({"_id": name}, {"$set": {"expires_at": now + timedelta(days=PENDING_DAYS)}})
    if got.matched_count:
        await db.resume_files.update_one({"_id": name}, {"$setOnInsert": {
            "task_id": task_id, "job_id": job_id, "candidate_id": candidate_id, "org_id": org_id,
            "stored": False, "created_at": now}}, upsert=True)


async def _in_use(rec: dict) -> bool:
    """Whether the application still shows the resume in this file."""
    return bool(await db.applications.find_one({"job_id": rec["job_id"], "candidate_id": rec["candidate_id"],
                                                "resume.filename": rec["_id"]}, {"_id": 1}))


async def _discard(name: str) -> None:
    await db.upload_files.delete_one({"_id": name})
    await _delete_kept(name)


async def finish_keeping(name: str) -> None:
    """Move a file marked by start_keeping to R2, or delete it when no application uses it.
    Safe to repeat. Raises StorageError when R2 is down; the record then waits for finish_pending."""
    rec = await db.resume_files.find_one({"_id": name, "stored": False})
    if not rec:
        return
    if not await _in_use(rec):
        return await _discard(name)
    doc = await db.upload_files.find_one({"_id": name}, {"data": 1, "size": 1})
    if not doc:  # expired, or another process has just finished it (then ``stored`` is True and this matches nothing)
        await db.resume_files.delete_one({"_id": name, "stored": False})
        return
    await object_store.put(object_key(name), bytes(doc["data"]))
    if not await _in_use(rec):
        return await _discard(name)
    await db.resume_files.update_one({"_id": name}, {"$set": {"stored": True, "size": doc.get("size"),
                                                              "stored_at": datetime.utcnow()}})
    await db.upload_files.delete_one({"_id": name})
    # An earlier upload this one replaced. Marked first, so the sweep finishes a deletion that fails here
    async for old in db.resume_files.find({"job_id": rec["job_id"], "candidate_id": rec["candidate_id"],
                                           "_id": {"$ne": name}, "stored": True}):
        if not await _in_use(old):
            await db.resume_files.update_one({"_id": old["_id"]}, {"$set": {"stored": False}})
            await _discard(old["_id"])


async def finish_pending(limit: int = 20) -> None:
    """Retry files whose move to R2 (or deletion) didn't finish. Stops at the first failure: R2 is down."""
    if not object_store.enabled():
        return
    from app.services.task_queue import TERMINAL_STATUSES  # lazy: task_queue runs this sweep
    async for rec in db.resume_files.find({"stored": False}).sort("tried_at", 1).limit(limit):
        await db.resume_files.update_one({"_id": rec["_id"]}, {"$set": {"tried_at": datetime.utcnow()}})
        if await db.tasks.find_one({"task_id": rec["task_id"], "status": {"$nin": list(TERMINAL_STATUSES)}}, {"_id": 1}):
            continue  # still being screened: the worker finishes it
        try:
            await finish_keeping(rec["_id"])
        except object_store.StorageError as e:
            logger.warning("Original resumes are waiting for R2: %s", e)
            return
