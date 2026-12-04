"""
Uploaded resume files, kept in MongoDB (``upload_files``) between the upload and its processing.

Any backend instance or ``python -m app.worker`` can then process a task, and a
restart or redeploy (Hugging Face, Render: local disk is wiped) loses nothing.
The local directory (RESUMES_DIR) is only a cache: the parser and PDF tools read
from a path, so the worker copies the file there while it works on it.

One document per file: uploads are capped at MAX_UPLOAD_MB (10 MB), well under
MongoDB's 16 MB document limit, so GridFS's chunking isn't needed.

Files are deleted when their task is done or its job is deleted; a TTL index
(app.database) removes any left behind by a crashed or failed task.
"""
import asyncio
import os
from datetime import datetime, timedelta

from bson import Binary

from app.database import db

# Longer than a task can wait in the queue (TASK_MAX_QUEUE_AGE_HOURS, 24 h by default)
KEEP_HOURS = int(os.getenv("TASK_MAX_QUEUE_AGE_HOURS", "24")) + 24


def _write(path: str, content: bytes):
    with open(path, "wb") as f:
        f.write(content)


def _remove(path: str):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


# ponytail: one document per file; move to GridFS if MAX_UPLOAD_MB ever goes past ~15
async def save(name: str, content: bytes, directory: str):
    """Store an upload in the database, and in ``directory`` as a cache for this instance."""
    now = datetime.utcnow()
    await db.upload_files.replace_one(
        {"_id": name},
        {"data": Binary(content), "size": len(content), "created_at": now,
         "expires_at": now + timedelta(hours=KEEP_HOURS)},
        upsert=True,
    )
    await asyncio.to_thread(_write, os.path.join(directory, name), content)


async def fetch(name: str, directory: str) -> str:
    """Local path of the upload, copied from the database into ``directory`` if this instance lacks it.

    FileNotFoundError when neither has it. Files saved on disk before uploads moved to
    the database are still found locally.
    """
    path = os.path.join(directory, os.path.basename(name))
    if await asyncio.to_thread(os.path.exists, path):
        return path
    doc = await db.upload_files.find_one({"_id": name}, {"data": 1})
    if not doc:
        raise FileNotFoundError(name)
    await asyncio.to_thread(_write, path, bytes(doc["data"]))
    return path


async def delete(name: str | None, directory: str):
    """Remove the upload from the database and the local cache; a missing file is fine."""
    if not name:
        return
    await db.upload_files.delete_one({"_id": name})
    await asyncio.to_thread(_remove, os.path.join(directory, os.path.basename(name)))
