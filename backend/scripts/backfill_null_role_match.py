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
    apps = await db.applications.find(UNSCORED, {"_id": 1, "job_id": 1}).to_list(length=None)

    job_ids = {a.get("job_id") for a in apps if ObjectId.is_valid(str(a.get("job_id")))}
    jobs = await db.jobs.find({"_id": {"$in": [ObjectId(j) for j in job_ids]}}, {"org_id": 1}).to_list(length=None)
    org_of = {str(j["_id"]): j.get("org_id") or "(no workspace)" for j in jobs}
    per_org = Counter(org_of.get(str(a.get("job_id")), "(job deleted)") for a in apps)

    for org, n in sorted(per_org.items()):
        log(f"  {org}: {n}")
    log(f"{len(apps)} application(s) with an unscored role match stored as 0")
    old = await db.applications.count_documents(OLD_FORMAT)
    if old:
        log(f"{old} application(s) in the old format with 0 left alone (can't tell unscored from a real 0)")

    updated = 0
    if apply:
        for i in range(0, len(apps), batch_size):
            ids = [a["_id"] for a in apps[i:i + batch_size]]
            # UNSCORED again in the filter: skip anything re-scored since it was read
            result = await db.applications.update_many(
                {"_id": {"$in": ids}, **UNSCORED}, {"$set": {"score_details.jd_match_score": None}}
            )
            updated += result.modified_count
            log(f"updated {result.modified_count}: {', '.join(str(x) for x in ids)}")
        log(f"Done: {updated} set to not available")
    else:
        log("Dry run: nothing changed. Re-run with --apply to update.")
    return {"matched": len(apps), "updated": updated, "per_workspace": dict(per_org), "old_format": old}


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
    parser.add_argument("--batch-size", type=int, default=500)
    asyncio.run(main(parser.parse_args()))
