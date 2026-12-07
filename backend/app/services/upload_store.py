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
"""
import asyncio
import os
import shutil
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from bson import Binary

from app.database import db

# How long an unprocessed upload is kept (TASK_MAX_QUEUE_AGE_HOURS + 24 h, 48 h by default);
# a queued task whose file is gone by then fails with a clear re-upload message
KEEP_HOURS = int(os.getenv("TASK_MAX_QUEUE_AGE_HOURS", "24")) + 24


class UploadMissing(FileNotFoundError):
    """Neither the database nor this instance's disk has the upload."""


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
    in place (``delete`` removes them). UploadMissing when neither has the file.
    """
    legacy = os.path.join(directory, os.path.basename(name))
    if await asyncio.to_thread(os.path.exists, legacy):
        yield legacy
        return
    doc = await db.upload_files.find_one({"_id": name}, {"data": 1})
    if not doc:
        raise UploadMissing(name)
    tmp = await asyncio.to_thread(tempfile.mkdtemp, prefix="resumeai-upload-")
    try:
        # Same file name, so parsers that look at the extension still work
        path = os.path.join(tmp, os.path.basename(name))
        await asyncio.to_thread(_write, path, bytes(doc["data"]))
        yield path
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp, True)


async def delete(name: str | None, directory: str):
    """Remove the upload from the database (and a pre-database copy on this disk); a missing file is fine."""
    if not name:
        return
    await db.upload_files.delete_one({"_id": name})
    await asyncio.to_thread(_remove, os.path.join(directory, os.path.basename(name)))
