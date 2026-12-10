"""
Purge candidates that are in no job's pipeline.

Before job deletion purged them, deleting a job removed its applications but kept the
candidate records, resume files and verification data of people who were in no other job.
Nothing in the app can open, remove or expire those records, so this finds them and purges
them with the same purge as removing a candidate (app.routes.resume.purge_unused_candidate).
A candidate with any application, or a resume still being screened, is left alone.

Dry run by default; prints counts per workspace and candidate ids only (no personal data).
Safe to re-run.

    cd backend
    python -m scripts.purge_orphan_candidates                 # dry run, every workspace
    python -m scripts.purge_orphan_candidates --org ORG_ID    # one workspace
    python -m scripts.purge_orphan_candidates --apply
"""
import argparse
import asyncio
from collections import Counter


async def purge_orphans(db, org_id: str | None = None, apply: bool = False, log=print) -> dict:
    query = {"org_id": org_id} if org_id else {}
    per_org = Counter()
    found, purged = [], 0
    async for cand in db.candidates.find(query, {"candidate_id": 1, "org_id": 1}):
        cid = cand.get("candidate_id")
        if not cid or await db.applications.find_one({"candidate_id": cid}, {"_id": 1}):
            continue
        found.append(cid)
        per_org[cand.get("org_id") or "(no workspace)"] += 1
        if apply:
            from app.routes.resume import purge_unused_candidate
            # Re-checked inside: skipped if an application or screening appeared since
            purged += (await purge_unused_candidate(cid, cand.get("org_id"), False))[0]
    for org, n in sorted(per_org.items()):
        log(f"  {org}: {n}")
    log(f"{len(found)} candidate(s) in no job: {', '.join(found)}")
    log(f"Done: {purged} of {len(found)} purged" if apply else "Dry run: nothing changed. Re-run with --apply to purge.")
    return {"found": found, "purged": purged, "per_workspace": dict(per_org)}


async def main(args):
    from dotenv import load_dotenv
    load_dotenv()
    from app.database import client, db
    try:
        await purge_orphans(db, org_id=args.org, apply=args.apply)
    finally:
        client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--org", help="only this workspace id")
    parser.add_argument("--apply", action="store_true", help="purge (default: dry run)")
    asyncio.run(main(parser.parse_args()))
