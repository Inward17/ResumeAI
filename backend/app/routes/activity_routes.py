"""
Workspace Activity (audit log, app.services.audit): owners and admins only (permission audit.view).

Candidate names, job titles, members' names and emails and invite emails are looked
up when the log is read, so the log itself holds ids (and names) only: a removed
candidate shows as "Removed candidate", a removed member as "Former member".
"""
import json
import re
from datetime import date, datetime, time
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response

from app.auth import AuthUser, get_current_user
from app.database import db
from app.org import membership, reject_api_key, require_action
from app.utils.csv_export import to_csv
from app.services import audit, blind

router = APIRouter(prefix="/org/activity", tags=["activity"])

EXPORT_LIMIT = 10000  # ponytail: one CSV in memory; stream it if workspaces need more rows


async def _require_viewer(user: AuthUser) -> str:
    reject_api_key(user)
    m = await membership(user)
    require_action(m, "audit.view")
    return m["org_id"]


async def _filters(actor: Optional[str] = None, action: Optional[str] = Query(None, max_length=60),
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
        # Uploads are recorded by task id; a task can resolve to an existing candidate (dedupe)
        task_ids = [candidate_id] + [t["task_id"] async for t in db.tasks.find(
            {"$or": [{"task_id": candidate_id}, {"resolved_candidate_id": candidate_id}]}, {"task_id": 1})]
        f["$or"] = [{"target.candidate_id": candidate_id}, {"details.task_ids": {"$in": task_ids}},
                    {"details.candidates.candidate_id": candidate_id}]
    if job_id:
        f["target.job_id"] = job_id
    if start or end:
        f["at"] = {}
        if start:
            f["at"]["$gte"] = datetime.combine(start, time.min)
        if end:
            f["at"]["$lte"] = datetime.combine(end, time.max)  # no "next day": 9999-12-31 has none
    return f


async def _events(org_id: str, filters: dict, skip: int, limit: int) -> list:
    rows = await db.audit_events.find({**filters, "org_id": org_id}).sort("at", -1).skip(skip).to_list(limit)
    cids = {r.get("target", {}).get("candidate_id") for r in rows} - {None}
    jids = {r.get("target", {}).get("job_id") for r in rows} - {None}
    names = {c["candidate_id"]: (c.get("parsed") or {}).get("personal_info", {}).get("full_name")
             async for c in db.candidates.find({"candidate_id": {"$in": list(cids)}},
                                               {"candidate_id": 1, "parsed.personal_info.full_name": 1})}
    # Blind screening: the masked view for everyone, owners and admins included (SECURITY.md).
    # Fail closed: a removed candidate's events in a blind job keep the pseudonym too.
    masks = await blind.maskers({(t["job_id"], t["candidate_id"]) for t in (r.get("target") or {} for r in rows)
                                 if t.get("job_id") and t.get("candidate_id")}, fail_closed=True)
    oids = [ObjectId(j) for j in jids if ObjectId.is_valid(j)]
    titles = {str(j["_id"]): j.get("job_title")
              async for j in db.jobs.find({"_id": {"$in": oids}, "org_id": org_id}, {"job_title": 1})}
    # Contact details aren't stored in events: current members and invites supply them
    uids = {u for r in rows for u in ((r.get("actor") or {}).get("uid"), (r.get("target") or {}).get("uid"))} - {None}
    members = {m["uid"]: m async for m in db.org_members.find({"org_id": org_id, "uid": {"$in": list(uids)}},
                                                               {"uid": 1, "name": 1, "email": 1})}
    iids = [ObjectId(i) for i in {(r.get("target") or {}).get("invite_id") for r in rows} - {None} if ObjectId.is_valid(i)]
    invites = {str(i["_id"]): i.get("email")
               async for i in db.invites.find({"_id": {"$in": iids}, "org_id": org_id}, {"email": 1})}
    out = []
    for r in rows:
        actor = dict(r.get("actor") or {})
        m = members.get(actor.get("uid")) or {}
        if m:
            actor["name"] = actor.get("name") or m.get("name")
            actor["email"] = m.get("email")
            if actor.get("type") == "user":
                actor["label"] = m.get("email") or actor.get("label")
        target = dict(r.get("target") or {})
        if target.get("uid"):
            tm = members.get(target["uid"]) or {}
            target["member"] = tm.get("name") or tm.get("email") or "Former member"
            target["member_email"] = tm.get("email")
        if target.get("invite_id"):
            target["invite_email"] = invites.get(target["invite_id"])
        details = r.get("details") or {}
        mask = masks.get((target.get("job_id"), target.get("candidate_id")))
        if mask:
            target["candidate_name"] = mask.pseudonym
            details = mask.redact(details)
        elif target.get("candidate_id"):
            target["candidate_name"] = names.get(target["candidate_id"]) or "Removed candidate"
        if target.get("job_id"):
            target["job_title"] = titles.get(target["job_id"]) or details.get("job_title") or "Deleted job"
        out.append({"id": str(r["_id"]), "at": r["at"], "actor": actor, "action": r["action"],
                    "target": target, "details": details, "request_id": r.get("request_id")})
    return out


@router.get("")
async def list_activity(filters: dict = Depends(_filters), skip: int = Query(0, ge=0, le=1_000_000),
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
             e["target"].get("member_email") or e["target"].get("member") or e["target"].get("invite_email"),
             json.dumps(e["details"], default=str, ensure_ascii=False), e["request_id"]] for e in events]
    # Exporting the log is itself recorded
    await audit.record(user, "audit.exported", org_id, details={"rows": len(rows)})
    filename = f"resumeai-activity-{datetime.utcnow().date().isoformat()}.csv"
    return Response(to_csv(["Time (UTC)", "Actor", "Name", "Role", "Action", "Job", "Candidate", "Candidate id",
                            "Member / invite", "Details", "Request id"], rows),
                    media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})
