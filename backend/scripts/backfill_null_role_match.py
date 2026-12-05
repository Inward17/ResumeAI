"""
Mark role-match scores that were never computed as "not available" (issue #93).

Before #110, an application whose job had no skills (or whose scoring produced
no per-skill result) was saved with ``jd_match_score: 0.0`` and an empty
``skill_matches`` list, so the UI showed 0% instead of "—". A genuine zero
always has per-skill results: the keyword fallback returns one entry per job
skill, so ``skill_matches`` is never empty when something was actually scored.

Changed: ``jd_match_score == 0`` AND ``skill_matches == []`` -> ``None``.
Left alone: any non-empty ``skill_matches`` (a real score, zero or not), and
records without a ``skill_matches`` field (the pre-March 2026 format, which
can't be told apart; counted and reported only).

Dry run by default; prints counts per workspace (ids only, no candidate data).
Safe to re-run: updated records no longer match.

    cd backend
    python -m scripts.backfill_null_role_match            # dry run
    python -m scripts.backfill_null_role_match --apply
"""
import argparse
import asyncio
from collections import Counter

from bson import ObjectId

UNSCORED = {"score_details.jd_match_score": 0, "score_details.skill_matches": {"$size": 0}}
OLD_FORMAT = {"score_details.jd_match_score": 0, "score_details.skill_matches": {"$exists": False}}


async def backfill(db, apply: bool = False, batch_size: int = 500, log=print) -> dict:
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    per_org = Counter()
    org_of = {}  # job id -> workspace, looked up once per job
    matched = updated = 0

    async def _flush(batch):
        nonlocal updated
        new_jobs = {j for j in (str(a.get("job_id")) for a in batch) if j not in org_of}
        for j in new_jobs:
            org_of[j] = "(job deleted)"
        valid = [ObjectId(j) for j in new_jobs if ObjectId.is_valid(j)]
        async for job in db.jobs.find({"_id": {"$in": valid}}, {"org_id": 1}):
            org_of[str(job["_id"])] = job.get("org_id") or "(no workspace)"
        per_org.update(org_of[str(a.get("job_id"))] for a in batch)
        if not apply:
            return
        ids = [a["_id"] for a in batch]
        # UNSCORED again in the filter: skip anything re-scored since it was read
        result = await db.applications.update_many(
            {"_id": {"$in": ids}, **UNSCORED}, {"$set": {"score_details.jd_match_score": None}}
        )
        updated += result.modified_count
        skipped = len(ids) - result.modified_count
        log(f"batch: attempted {len(ids)}, updated {result.modified_count}, "
            f"skipped {skipped} (changed since read); attempted ids: {', '.join(str(x) for x in ids)}")

    # Streamed in batches: memory stays bounded by batch_size however many rows match.
    # Updated rows stop matching UNSCORED, so the cursor can't hand them back for a second write.
    batch = []
    async for app in db.applications.find(UNSCORED, {"_id": 1, "job_id": 1}).batch_size(batch_size):
        batch.append(app)
        matched += 1
        if len(batch) >= batch_size:
            await _flush(batch)
            batch = []
    if batch:
        await _flush(batch)

    for org, n in sorted(per_org.items()):
        log(f"  {org}: {n}")
    log(f"{matched} application(s) with an unscored role match stored as 0")
    old = await db.applications.count_documents(OLD_FORMAT)
    if old:
        log(f"{old} application(s) in the old format with 0 left alone (can't tell unscored from a real 0)")
    if apply:
        log(f"Done: {updated} of {matched} set to not available")
    else:
        log("Dry run: nothing changed. Re-run with --apply to update.")
    return {"matched": matched, "updated": updated, "per_workspace": dict(per_org), "old_format": old}


def _positive_int(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


async def main(args):
    from dotenv import load_dotenv
    load_dotenv()
    from app.database import client, db
    try:
        await backfill(db, apply=args.apply, batch_size=args.batch_size)
    finally:
        client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    parser.add_argument("--batch-size", type=_positive_int, default=500)
    asyncio.run(main(parser.parse_args()))
