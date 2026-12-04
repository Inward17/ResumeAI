"""
Workspace Activity (audit log, app.services.audit): owners and admins only (permission audit.view).

Candidate names and job titles are looked up when the log is read, so the log
itself holds ids only and a removed candidate shows as "Removed candidate".
"""
import json
import re
from datetime import date, datetime, time, timedelta
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response

from app.auth import AuthUser, get_current_user
from app.database import db
from app.org import membership, reject_api_key, require_action
from app.routes.reports import to_csv
from app.services import audit

router = APIRouter(prefix="/org/activity", tags=["activity"])

EXPORT_LIMIT = 10000  # ponytail: one CSV in memory; stream it if workspaces need more rows


async def _require_viewer(user: AuthUser) -> str:
    reject_api_key(user)
    m = await membership(user)
    require_action(m, "audit.view")
    return m["org_id"]


def _filters(actor: Optional[str] = None, action: Optional[str] = Query(None, max_length=60),
             candidate_id: Optional[str] = Query(None, max_length=100), job_id: Optional[str] = Query(None, max_length=40),
             start: Optional[date] = Query(None, alias="from"), end: Optional[date] = Query(None, alias="to")) -> dict:
    """Query for the filters; every value is used as a plain string, never as an operator."""
    f = {}
    if actor in ("api_key", "system", "ai"):
        f["actor.type"] = actor
    elif actor:
        f["actor.uid"] = str(actor)
    if action:
        # "candidate." matches the whole category
        f["action"] = {"$regex": "^" + re.escape(action)} if action.endswith(".") else action
    if candidate_id:
        f["$or"] = [{"target.candidate_id": candidate_id}, {"details.candidate_ids": candidate_id},
                    {"details.candidates.candidate_id": candidate_id}]
    if job_id:
        f["target.job_id"] = job_id
    if start or end:
        f["at"] = {}
        if start:
            f["at"]["$gte"] = datetime.combine(start, time.min)
        if end:
            f["at"]["$lt"] = datetime.combine(end + timedelta(days=1), time.min)
    return f


async def _events(org_id: str, filters: dict, skip: int, limit: int) -> list:
    rows = await db.audit_events.find({**filters, "org_id": org_id}).sort("at", -1).skip(skip).to_list(limit)
    cids = {r.get("target", {}).get("candidate_id") for r in rows} - {None}
    jids = {r.get("target", {}).get("job_id") for r in rows} - {None}
    names = {c["candidate_id"]: (c.get("parsed") or {}).get("personal_info", {}).get("full_name")
             async for c in db.candidates.find({"candidate_id": {"$in": list(cids)}},
                                               {"candidate_id": 1, "parsed.personal_info.full_name": 1})}
    oids = [ObjectId(j) for j in jids if ObjectId.is_valid(j)]
    titles = {str(j["_id"]): j.get("job_title")
              async for j in db.jobs.find({"_id": {"$in": oids}, "org_id": org_id}, {"job_title": 1})}
    out = []
    for r in rows:
        target = dict(r.get("target") or {})
        if target.get("candidate_id"):
            target["candidate_name"] = names.get(target["candidate_id"]) or "Removed candidate"
        if target.get("job_id"):
            target["job_title"] = titles.get(target["job_id"]) or (r.get("details") or {}).get("job_title") or "Deleted job"
        out.append({"id": str(r["_id"]), "at": r["at"], "actor": r.get("actor") or {}, "action": r["action"],
                    "target": target, "details": r.get("details") or {}, "request_id": r.get("request_id")})
    return out


@router.get("")
async def list_activity(filters: dict = Depends(_filters), skip: int = Query(0, ge=0),
                        limit: int = Query(50, ge=1, le=200), user: AuthUser = Depends(get_current_user)):
    org_id = await _require_viewer(user)
    events = await _events(org_id, filters, skip, limit + 1)
    return {"events": events[:limit], "has_more": len(events) > limit}


@router.get("/export.csv")
async def export_activity(filters: dict = Depends(_filters), user: AuthUser = Depends(get_current_user)):
    org_id = await _require_viewer(user)
    events = await _events(org_id, filters, 0, EXPORT_LIMIT)
    rows = [[e["at"].isoformat() + "Z", e["actor"].get("label"), e["actor"].get("name"), e["actor"].get("role"),
             e["action"], e["target"].get("job_title"), e["target"].get("candidate_name"), e["target"].get("candidate_id"),
             json.dumps(e["details"], default=str, ensure_ascii=False), e["request_id"]] for e in events]
    # Exporting the log is itself recorded
    await audit.record(user, "audit.exported", org_id, details={"rows": len(rows)})
    filename = f"resumeai-activity-{datetime.utcnow().date().isoformat()}.csv"
    return Response(to_csv(["Time (UTC)", "Actor", "Name", "Role", "Action", "Job", "Candidate", "Candidate id",
                            "Details", "Request id"], rows),
                    media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})
