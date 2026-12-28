"""
Interview scheduling: common free slots, booking on the organizer's calendar,
self-scheduling links for candidates, reschedule and cancel.

``interviews`` documents: org_id, job_id, candidate_id, interviewer_uids, organizer_uid,
provider, start/end (UTC), timezone, duration_minutes, location_type/text, join_url,
status (proposed/booking/scheduled/cancelled/completed), provider_event_id,
booking_started_at (while a booking is in flight; an old one is stuck and counts as free:
scheduling.BOOKING_CLAIM_TIMEOUT),
token_hash + offered_slots + token_expires_at (self-scheduling), created_at, history.

``public_router`` serves the candidate's scheduling page (no sign-in): the random,
hashed, expiring link is the credential, and only job title, workspace name,
interviewer names and slot times are revealed.
"""
import asyncio
import contextlib
import hashlib
import html
import logging
import secrets
from datetime import date, datetime, time, timedelta, timezone
from typing import List, Literal, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.auth import AuthUser, get_current_user, require_job_action
from app.database import db
from app.org import APP_URL, RESTRICTED_ROLES, access, job_filter, oid, reject_api_key, require_action, send_email
from app.services.status_history import EARLY_STATUSES
from app.services import app_resume, blind, erasure, integrations, provider_keys, scheduling
from app.services.candidate_status import normalize_status
from app.services.integrations import ProviderError
from app.services.quota import rate_limit
from app.services.scheduling import iso, local_time, naive, utc
from app.services.status_history import set_status

logger = logging.getLogger(__name__)

router = APIRouter(tags=["scheduling"])
SCHEDULE_ACTION = "candidate.status"  # booking moves the candidate to Interview
public_router = APIRouter(prefix="/public/schedule", tags=["scheduling"])

LINK_DAYS = 7
MAX_RANGE_DAYS = 31
MAX_DAYS_AHEAD = 366
LOCK_WAIT_SECONDS = 15
UPCOMING = ["proposed", "booking", "scheduled"]


def _zone(tz: str) -> str:
    try:
        ZoneInfo(tz)
        return tz
    except (ZoneInfoNotFoundError, ValueError, OSError):  # OSError: a folder ("America") or an overlong name
        raise ValueError("Unknown timezone")


class _Base(BaseModel):
    interviewer_uids: List[str] = Field(min_length=1, max_length=10)
    duration_minutes: int = Field(60, ge=15, le=240)
    timezone: str = Field("UTC", max_length=64)

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v):
        return _zone(v)


class AvailabilityIn(_Base):
    start_date: date
    end_date: date
    work_start: time = time(9)
    work_end: time = time(17)
    include_weekends: bool = False

    @field_validator("work_start", "work_end")
    @classmethod
    def _plain_time(cls, v):
        if v.tzinfo:
            raise ValueError("Working hours are in the chosen timezone: send them without an offset")
        return v


class _Where(_Base):
    location_type: Literal["video", "phone", "onsite"] = "video"
    location_text: str = Field("", max_length=300)


class BookIn(_Where):
    start: datetime


class LinkIn(_Where):
    slots: List[datetime] = Field(min_length=1, max_length=30)
    expires_in_days: int = Field(LINK_DAYS, ge=1, le=30)


class RescheduleIn(BaseModel):
    start: datetime
    duration_minutes: Optional[int] = Field(None, ge=15, le=240)


class PickIn(BaseModel):
    start: datetime
    timezone: Optional[str] = Field(None, max_length=64)

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v):
        return _zone(v) if v else None


# ── Access (one place, so it can switch to RBAC permissions later) ──────

async def require_scheduler(user: AuthUser) -> dict:
    """Who may schedule: roles that can move candidates (recruiters, hiring managers). Uses their own calendar, so no API keys."""
    reject_api_key(user)
    acc = await access(user)
    require_action(acc, SCHEDULE_ACTION)
    return acc


async def _visible_job_ids(acc: dict) -> Optional[List[str]]:
    """None for roles that see every job; otherwise the ids of the jobs the caller is assigned to."""
    if acc["role"] not in RESTRICTED_ROLES:
        return None
    return [str(j["_id"]) async for j in db.jobs.find(job_filter(acc), {"_id": 1})]


async def _interview(interview_id: str, user: AuthUser) -> tuple:
    m = await require_scheduler(user)
    iv = await db.interviews.find_one({"_id": oid(interview_id), "org_id": m["org_id"]})
    visible = await _visible_job_ids(m) if iv else None
    if not iv or (visible is not None and iv.get("job_id") not in visible):
        raise HTTPException(404, "Interview not found")
    return m, iv


# ── Helpers ─────────────────────────────────────────────────────────────

def _bookable(value: datetime) -> datetime:
    """The requested time in UTC; 400 unless it is within the next year."""
    try:
        start = utc(value)
    except OverflowError:  # year 1 or 9999 with an offset
        raise HTTPException(400, "Pick a time within the next year")
    now = datetime.now(timezone.utc)
    if start <= now:
        raise HTTPException(400, "Pick a time in the future")
    if start > now + timedelta(days=MAX_DAYS_AHEAD):
        raise HTTPException(400, "Pick a time within the next year")
    return start


async def _closed(job_id: str, candidate_id: str) -> Optional[str]:
    """Why no new interview can be booked for this application, or None."""
    job = await db.jobs.find_one({"_id": oid(job_id)}, {"status": 1, "is_active": 1}) or {}
    if (job.get("status") or ("Active" if job.get("is_active", True) else "Closed")) == "Closed":
        return "This job is closed. Reopen it to book interviews."
    app = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"status": 1}) or {}
    if normalize_status(app.get("status")) == "Rejected":
        return "This candidate was rejected. Move them to another stage to book an interview."
    return None


async def _require_open(job_id: str, candidate_id: str) -> None:
    reason = await _closed(job_id, candidate_id)
    if reason:
        raise HTTPException(409, reason)


LOST_TIME = "Booking took too long and the time may be taken now. Please try again."


@contextlib.asynccontextmanager
async def _hold(uids: List[str]):
    """Hold these interviewers while a time is checked and booked, so two bookings can't both find it free.

    One ``interviewer_locks`` document per person, taken in a fixed order (no deadlock). A lock left
    by a crash runs out with the booking claim it protected.

    Yields ``still_held()``: renews the locks, and is False when one ran out and someone else took it.
    The time may then be booked by them, so check it right before saving a booking."""
    token = secrets.token_hex(8)
    people = sorted(set(uids))

    def until() -> datetime:
        return datetime.utcnow() + timedelta(seconds=scheduling.BOOKING_CLAIM_TIMEOUT)

    async def still_held() -> bool:
        renewed = await db.interviewer_locks.update_many({"_id": {"$in": people}, "token": token}, {"$set": {"until": until()}})
        return renewed.matched_count == len(people)
    give_up = datetime.utcnow() + timedelta(seconds=LOCK_WAIT_SECONDS)
    try:
        for uid in people:
            while True:
                now = datetime.utcnow()
                try:
                    await db.interviewer_locks.update_one(
                        {"_id": uid, "until": {"$lt": now}},
                        {"$set": {"token": token, "until": until()}},
                        upsert=True)
                    break
                except DuplicateKeyError:  # someone else holds it
                    if now >= give_up:
                        raise HTTPException(409, "Another interview with these interviewers is being booked right now. "
                                                 "Try again in a moment.")
                    await asyncio.sleep(0.1)
        yield still_held
    finally:
        await db.interviewer_locks.delete_many({"token": token})


async def _own_busy(uids: List[str], start: datetime, end: datetime, except_id=None) -> dict:
    """{uid: intervals} of interviews booked in the app, also for people with no calendar connected."""
    busy = {}
    async for iv in db.interviews.find(
            {"interviewer_uids": {"$in": uids}, "status": "scheduled", "_id": {"$ne": except_id},
             "start": {"$lt": naive(end)}, "end": {"$gt": naive(start)}},
            {"interviewer_uids": 1, "start": 1, "end": 1}):
        for uid in iv["interviewer_uids"]:
            if uid in uids:
                busy.setdefault(uid, []).append((utc(iv["start"]), utc(iv["end"])))
    return busy


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def schedule_url(token: str) -> str:
    return f"{APP_URL.rstrip('/')}/schedule/{token}"


async def _candidate(job_id: str, candidate_id: str) -> dict:
    app = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"resume.parsed.personal_info": 1})
    if not app:
        raise HTTPException(404, "Candidate not found")
    # Contact details from the resume this application keeps (app.services.app_resume)
    doc = app_resume.overlay(await db.candidates.find_one({"candidate_id": candidate_id}, {"parsed.personal_info": 1}), app)
    info = (doc.get("parsed") or {}).get("personal_info") or {}
    return {"name": info.get("full_name") or "Candidate", "email": (info.get("email") or "").strip()}


async def _interviewers(org_id: str, uids: List[str]) -> List[dict]:
    uids = list(dict.fromkeys(uids))
    members = await db.org_members.find({"org_id": org_id, "uid": {"$in": uids}},
                                        {"_id": 0, "uid": 1, "name": 1, "email": 1}).to_list(len(uids))
    if len(members) != len(uids):
        raise HTTPException(400, "Every interviewer must be a member of this workspace")
    return sorted(members, key=lambda x: uids.index(x["uid"]))


async def _organizer_connection(uid: str, org_id: str) -> dict:
    conn = await integrations.calendar_connection(uid, org_id)
    if not conn:
        raise HTTPException(400, "Connect your Google or Microsoft calendar in Settings > Integrations first")
    return conn


async def _busy_by_person(org_id: str, people: List[dict], start: datetime, end: datetime) -> tuple:
    """({uid: busy intervals} for people whose calendar could be read, [people not checked, with why])."""
    busy, unchecked = {}, []
    for p in people:
        conn = await integrations.calendar_connection(p["uid"], org_id)
        if not conn:
            unchecked.append({"uid": p["uid"], "name": p.get("name"), "reason": "No calendar connected"})
            continue
        try:
            busy[p["uid"]] = await scheduling.busy(conn, start, end)
        except ProviderError as exc:
            unchecked.append({"uid": p["uid"], "name": p.get("name"), "reason": str(exc), "failed": True})
    return busy, unchecked


async def _conflicts(org_id: str, people: List[dict], start: datetime, end: datetime,
                     moving: Optional[dict] = None) -> List[str]:
    """Names of interviewers who are busy during [start, end): in their calendar, or in an interview
    booked here. Call it while holding them (_hold), and book before letting go.

    ``moving`` is the interview being rescheduled, so its own slot doesn't count.
    ponytail: a busy block exactly equal to the old slot is skipped; if the provider merged it with an
    adjacent meeting it still counts as busy. Exclude by event id if that bites.
    """
    busy, unchecked = await _busy_by_person(org_id, people, start - timedelta(minutes=1), end + timedelta(minutes=1))
    failed = [u for u in unchecked if u.get("failed")]
    if failed:  # a connected calendar we couldn't read is not a free one
        raise ProviderError(f"Couldn't check {failed[0].get('name') or 'an interviewer'}'s calendar: {failed[0]['reason']}")
    ignore = (utc(moving["start"]), utc(moving["end"])) if moving else None
    taken = {uid for uid, intervals in busy.items()
             if any(s < end and start < e and (s, e) != ignore for s, e in intervals)}
    taken |= set(await _own_busy([p["uid"] for p in people], start, end, (moving or {}).get("_id")))
    return [p.get("name") or p.get("email") for p in people if p["uid"] in taken]


async def _event_connection(iv: dict) -> Optional[dict]:
    """The organizer's connection that created this interview's event: same provider and account, else None."""
    conn = await integrations.calendar_connection(iv["organizer_uid"], iv["org_id"], iv.get("provider"))
    if conn and iv.get("provider_account") and conn.get("email") != iv["provider_account"]:
        return None  # reconnected with a different account: the event isn't in this calendar
    return conn


def _history(action: str, by: Optional[str], **extra) -> dict:
    return {"$push": {"history": {"at": datetime.utcnow(), "action": action, "by": by, **extra}}}


def _out(iv: dict) -> dict:
    status = "proposed" if scheduling.is_stuck(iv) else iv["status"]  # an abandoned claim is open again
    return {
        "id": str(iv["_id"]), "job_id": iv["job_id"], "job_title": iv.get("job_title"),
        "candidate_id": iv["candidate_id"], "candidate_name": iv.get("candidate_name"),
        "interviewers": iv.get("interviewers", []), "organizer_uid": iv.get("organizer_uid"),
        "organizer_name": iv.get("organizer_name"), "provider": iv.get("provider"),
        "start": iso(iv.get("start")), "end": iso(iv.get("end")), "timezone": iv.get("timezone"),
        "duration_minutes": iv.get("duration_minutes"), "location_type": iv.get("location_type"),
        "location_text": iv.get("location_text"), "join_url": iv.get("join_url"), "status": status,
        "offered_slots": [iso(s) for s in iv.get("offered_slots", [])] if status == "proposed" else [],
        "token_expires_at": iso(iv.get("token_expires_at")), "created_at": iso(iv.get("created_at")),
    }


async def _shown(docs: list) -> list:
    """_out of each, with what makes it look stale (``notes``); blind screening: a link offered before
    the candidate reached Interview shows the pseudonym."""
    hidden = await blind.masked_pairs((d["job_id"], d["candidate_id"]) for d in docs)
    notes = await _notes(docs)
    return [_out(d) | {"notes": notes[d["_id"]]} | ({"candidate_name": blind.pseudonym(d["candidate_id"])}
                       if (d["job_id"], d["candidate_id"]) in hidden else {}) for d in docs]


async def _notes(docs: list) -> dict:
    """{interview _id: reasons it probably shouldn't go ahead}. Nothing is cancelled on its own:
    a person decides, because cancelling emails the candidate."""
    if not docs:
        return {}
    job_ids = list({d["job_id"] for d in docs})
    closed = {str(j["_id"]) async for j in db.jobs.find(
        {"_id": {"$in": [oid(j) for j in job_ids]}, "$or": [{"status": "Closed"}, {"status": None, "is_active": False}]}, {"_id": 1})}
    rejected = {(a["job_id"], a["candidate_id"]) async for a in db.applications.find(
        {"job_id": {"$in": job_ids}, "candidate_id": {"$in": [d["candidate_id"] for d in docs]}, "status": "Rejected"},
        {"job_id": 1, "candidate_id": 1})}
    members = {m["uid"] async for m in db.org_members.find({"org_id": docs[0]["org_id"]}, {"uid": 1})}
    out = {}
    for d in docs:
        people = {i["uid"]: i.get("name") or i.get("email") for i in d.get("interviewers", [])}
        people.setdefault(d.get("organizer_uid"), d.get("organizer_name"))
        out[d["_id"]] = [
            *(["The candidate was rejected."] if (d["job_id"], d["candidate_id"]) in rejected else []),
            *(["The job is closed."] if d["job_id"] in closed else []),
            *[f"{name or 'An interviewer'} is no longer in this workspace." for uid, name in people.items() if uid not in members],
        ]
    return out


async def _masked(iv: dict) -> bool:
    return bool(await blind.masked_pairs([(iv["job_id"], iv["candidate_id"])]))


async def _respond(iv: dict, **extra) -> dict:
    """Response to the signed-in caller. Blind screening, while masked: the pseudonym, and for the
    candidate email only whether it went (no address, no personalised text, no provider error)."""
    if not await _masked(iv):
        return {"interview": _out(iv), **extra}
    if extra.get("email"):
        extra["email"] = {"sent": extra["email"]["sent"], "via": extra["email"]["via"], "to": None,
                          "subject": None, "body": None, "error": None, "identity_hidden": True}
    return {"interview": _out(iv) | {"candidate_name": blind.pseudonym(iv["candidate_id"])}, **extra}


def _where(iv: dict) -> str:
    if iv.get("join_url"):
        return f"Join: {iv['join_url']}"
    if iv.get("location_type") == "video":
        return "The video link is in the calendar invitation."
    label = "Phone" if iv.get("location_type") == "phone" else "Location"
    return f"{label}: {iv['location_text']}" if iv.get("location_text") else ""


async def _email_candidate(iv: dict, kind: str, user: Optional[AuthUser], tz: Optional[str] = None,
                           link: Optional[str] = None) -> dict:
    """Email the candidate from the organizer's account, else through Composio; else return the text to copy.

    kind: scheduled | rescheduled | cancelled | link. ``user`` is who acted (None: the candidate, via the link);
    the Composio fallback needs their verified email and counts against the workspace's daily email limit.
    Never raises: the email runs after the calendar change is saved, and a failure must not undo it. When it
    doesn't go out, the result keeps the subject and body so the recruiter can send it themselves.
    """
    try:
        result = _compose_email(iv, kind, tz, link)
    except Exception:
        logger.exception("Writing the candidate email for interview %s failed", iv.get("_id"))
        return {"sent": False, "via": None, "error": "The email couldn't be written", "to": iv.get("candidate_email") or None,
                "subject": None, "body": None}
    if not result["to"]:
        return {**result, "error": "The candidate has no email address on their resume"}
    try:
        return await _deliver_email(iv, user, result)
    except Exception:
        logger.exception("Emailing the candidate about interview %s failed", iv.get("_id"))
        return {**result, "sent": False, "via": None, "error": "The email couldn't be sent"}


def _compose_email(iv: dict, kind: str, tz: Optional[str], link: Optional[str]) -> dict:
    tz = tz or iv.get("timezone") or "UTC"
    first = (iv.get("candidate_name") or "there").split(" ")[0]
    where = f"{iv['job_title']} at {iv['org_name']}"
    people = ", ".join(i.get("name") or i.get("email") for i in iv.get("interviewers", []))
    if kind == "link":
        subject = f"Pick a time for your interview: {where}"
        lines = [f"Hi {first},", "", f"Please pick a time for your {iv['duration_minutes']}-minute interview for {where}:",
                 link, "", f"The link expires on {local_time(iv['token_expires_at'], tz)}."]
    elif kind == "cancelled":
        subject = f"Interview cancelled: {where}"
        lines = [f"Hi {first},", "", f"Your interview for {where} on {local_time(iv['start'], tz)} has been cancelled."]
    else:
        subject = f"Interview {'moved' if kind == 'rescheduled' else 'booked'}: {where}"
        lines = [f"Hi {first},", "",
                 f"Your interview for {where} is {'now ' if kind == 'rescheduled' else ''}on {local_time(iv['start'], tz)}, "
                 f"{iv['duration_minutes']} minutes.", _where(iv), f"Interviewers: {people}" if people else ""]
    text = "\n".join(line for line in lines if line is not None) + "\n"
    return {"sent": False, "via": None, "error": None, "to": iv.get("candidate_email") or None,
            "subject": subject, "body": text}


async def _deliver_email(iv: dict, user: Optional[AuthUser], result: dict) -> dict:
    subject, text = result["subject"], result["body"]
    conn = await integrations.calendar_connection(iv["organizer_uid"], iv["org_id"])
    if conn:
        try:
            await scheduling.send_mail(conn, iv["candidate_email"], subject, text)
            return {**result, "sent": True, "via": conn["provider"]}
        except ProviderError as exc:
            result = {**result, "error": str(exc)}
    err = await send_email(iv["candidate_email"], subject, html.escape(text).replace("\n", "<br>"),
                           org_id=iv["org_id"], user=user)
    if err is None:
        return {**result, "sent": True, "via": "composio", "error": None}
    return {**result, "error": result["error"] or err}


async def _notify_slack(iv: dict, what: str) -> dict:
    """Never raises, like _email_candidate."""
    try:
        return await _post_slack(iv, what)
    except Exception:
        logger.exception("Slack notice for interview %s failed", iv.get("_id"))
        return {"configured": True, "sent": False, "errors": ["Couldn't notify Slack"]}


async def _post_slack(iv: dict, what: str) -> dict:
    when = local_time(iv["start"], iv.get("timezone") or "UTC") if iv.get("start") else ""
    names = ", ".join(i.get("name") or i.get("email") for i in iv.get("interviewers", []))
    who = blind.pseudonym(iv["candidate_id"]) if await _masked(iv) else iv.get("candidate_name")
    text = f"Interview {what}: {who} for {iv.get('job_title')}, {when}. Interviewers: {names}."
    if iv.get("join_url") and what != "cancelled":
        text += f" Join: {iv['join_url']}"
    return await integrations.slack_notify(iv["org_id"], text, [i.get("email") for i in iv.get("interviewers", [])])


async def _take_back_event(conn: dict, event_id: str, iv: dict) -> None:
    """Delete an event this booking created but couldn't record; if that fails, keep it for the cleanup sweep."""
    try:
        await scheduling.cancel_event(conn, event_id)
    except Exception:
        logger.error("Interview %s: calendar event %s (%s) was created but not saved and couldn't be deleted",
                     iv["_id"], event_id, conn["provider"])
        await erasure.keep_unsaved_event(iv, conn, event_id, "booking_not_saved")


async def _book(iv: dict, start: datetime, user: Optional[AuthUser], still_held, tz: Optional[str] = None) -> dict:
    """Create the calendar event for an interview doc, mark it scheduled, email + Slack, move the candidate.

    ``still_held`` comes from _hold: without the interviewers, the booking is taken back.
    ``user`` is the organizer booking it, or None when the candidate picked a time through the link."""
    by = user.uid if user else None
    end = start + timedelta(minutes=iv["duration_minutes"])
    conn = await integrations.calendar_connection(iv["organizer_uid"], iv["org_id"])
    if not conn:
        raise ProviderError("The organizer's calendar is no longer connected")
    attendees = [{"email": i["email"], "name": i.get("name")} for i in iv["interviewers"] if i.get("email")]
    if iv.get("candidate_email"):
        attendees.append({"email": iv["candidate_email"], "name": iv.get("candidate_name")})
    summary = f"Interview: {iv['candidate_name']} for {iv['job_title']}"
    description = f"{iv['org_name']} interview for {iv['job_title']}, scheduled with HireCert."
    if not await still_held():
        raise HTTPException(409, LOST_TIME)
    event = await scheduling.create_event(conn, summary, description, start, end, attendees,
                                          iv["location_type"], iv.get("location_text", ""))
    update = {"status": "scheduled", "start": naive(start), "end": naive(end), "provider": conn["provider"],
              "provider_account": conn.get("email"), "provider_event_id": event["event_id"], "join_url": event["join_url"], "offered_slots": []}
    # Saved only while this attempt still holds its claim: one that outlasted BOOKING_CLAIM_TIMEOUT may have
    # been cancelled or rebooked meanwhile, and must not overwrite that.
    claim = {"_id": iv["_id"], "status": "booking", "booking_started_at": iv.get("booking_started_at")}
    saved = None
    try:
        if not await still_held():
            raise HTTPException(409, LOST_TIME)
        saved = await db.interviews.find_one_and_update(
            claim, {"$set": update, "$unset": {"booking_started_at": ""}, **_history("scheduled", by)},
            return_document=ReturnDocument.AFTER)
    except BaseException as exc:
        # The write may still have landed (reply lost, request cancelled): look before taking the event back
        try:
            stored = await db.interviews.find_one({"_id": iv["_id"]}, {"provider_event_id": 1})
        except Exception:
            logger.error("Interview %s: calendar event %s (%s) may not be saved; left for the cleanup sweep",
                         iv["_id"], event["event_id"], conn["provider"])
            await erasure.keep_unsaved_event(iv, conn, event["event_id"], "booking_unconfirmed")
            raise exc
        if (stored or {}).get("provider_event_id") != event["event_id"]:
            await _take_back_event(conn, event["event_id"], iv)
            raise
        if not isinstance(exc, Exception):
            raise
        saved = await db.interviews.find_one({"_id": iv["_id"]})
    if saved is None:  # the claim was lost to a cancel or another booking
        await _take_back_event(conn, event["event_id"], iv)
        raise HTTPException(409, "This interview changed while it was being booked. Refresh and try again.")
    iv = saved
    # From here the booking stands: later failures must not reset it (email and Slack never raise)
    # Same path as other status changes, so the move lands in the status history reports read
    _, moved = await set_status(iv["job_id"], iv["candidate_id"], "Interview", user or "system", source="system",
                                only_from=EARLY_STATUSES)
    return await _respond(iv, email=await _email_candidate(iv, "scheduled", user, tz),
                          slack=await _notify_slack(iv, "booked"), candidate_status="Interview" if moved else None)


async def _new_interview(job: dict, candidate_id: str, body: _Where, m: dict, user: AuthUser, status: str) -> dict:
    cand = await _candidate(str(job["_id"]), candidate_id)
    interviewers = await _interviewers(m["org_id"], body.interviewer_uids)
    org = await db.orgs.find_one({"_id": ObjectId(m["org_id"])}, {"name": 1}) or {}
    doc = {
        "org_id": m["org_id"], "job_id": str(job["_id"]), "job_title": job.get("job_title") or "a role",
        "org_name": org.get("name") or "the team", "candidate_id": candidate_id, "candidate_name": cand["name"],
        "candidate_email": cand["email"], "interviewer_uids": [i["uid"] for i in interviewers],
        "interviewers": interviewers, "organizer_uid": user.uid, "organizer_name": user.name or user.email,
        "timezone": body.timezone, "duration_minutes": body.duration_minutes, "location_type": body.location_type,
        "location_text": body.location_text.strip(), "status": status, "created_at": datetime.utcnow(),
        **({"booking_started_at": datetime.utcnow()} if status == "booking" else {}),
        "history": [{"at": datetime.utcnow(), "action": "created", "by": user.uid}],
    }
    doc["_id"] = (await db.interviews.insert_one(doc)).inserted_id
    return doc


def _provider_error(exc: ProviderError) -> HTTPException:
    return HTTPException(502, str(exc))


# ── Routes (signed in) ──────────────────────────────────────────────────

@router.post("/jobs/{job_id}/candidates/{candidate_id}/interviews/availability")
async def availability(job_id: str, candidate_id: str, body: AvailabilityIn,
                       job: dict = Depends(require_job_action(SCHEDULE_ACTION)), user: AuthUser = Depends(get_current_user)):
    """Common free slots of the interviewers whose calendars are connected; the others are listed as not checked."""
    m = await require_scheduler(user)
    await rate_limit(user.uid, "availability")
    await _candidate(job_id, candidate_id)
    if body.end_date < body.start_date or (body.end_date - body.start_date).days >= MAX_RANGE_DAYS:
        raise HTTPException(400, f"Pick a date range of 1 to {MAX_RANGE_DAYS} days")
    today = datetime.now(timezone.utc).date()
    if body.start_date < today - timedelta(days=1) or body.end_date > today + timedelta(days=MAX_DAYS_AHEAD):
        raise HTTPException(400, "Pick dates within the next year")
    if body.work_end <= body.work_start:
        raise HTTPException(400, "Working hours must end after they start")
    people = await _interviewers(m["org_id"], body.interviewer_uids)
    zone = ZoneInfo(body.timezone)
    start = datetime.combine(body.start_date, time(0), zone).astimezone(timezone.utc)
    end = datetime.combine(body.end_date + timedelta(days=1), time(0), zone).astimezone(timezone.utc)
    busy, unchecked = await _busy_by_person(m["org_id"], people, start, end)
    own = await _own_busy([p["uid"] for p in people], start, end)
    slots = scheduling.free_slots([b for d in (busy, own) for intervals in d.values() for b in intervals], body.start_date,
                                  body.end_date, body.timezone, body.work_start, body.work_end,
                                  body.duration_minutes, body.include_weekends)
    return {"slots": [{"start": iso(s), "end": iso(e)} for s, e in slots],
            "checked": [{"uid": p["uid"], "name": p.get("name")} for p in people if p["uid"] in busy],
            "unchecked": unchecked, "timezone": body.timezone}


@router.post("/jobs/{job_id}/candidates/{candidate_id}/interviews")
async def book(job_id: str, candidate_id: str, body: BookIn,
               job: dict = Depends(require_job_action(SCHEDULE_ACTION)), user: AuthUser = Depends(get_current_user)):
    """Book a slot now on the caller's calendar and invite interviewers + candidate."""
    m = await require_scheduler(user)
    await rate_limit(user.uid, "booking")
    await _organizer_connection(user.uid, m["org_id"])
    start = _bookable(body.start)
    await _require_open(job_id, candidate_id)
    people = await _interviewers(m["org_id"], body.interviewer_uids)
    # The booking lease keeps a candidate removal from crossing this booking (app.services.erasure)
    async with _hold([p["uid"] for p in people]) as still_held, erasure.booking(job_id, candidate_id):
        try:
            busy = await _conflicts(m["org_id"], people, start, start + timedelta(minutes=body.duration_minutes))
        except ProviderError as exc:
            raise _provider_error(exc)
        if busy:
            raise HTTPException(409, f"That time is no longer free for {', '.join(busy)}")
        iv = await _new_interview(job, candidate_id, body, m, user, "booking")
        try:
            return await _book(iv, start, user, still_held)
        except BaseException as exc:
            # Only while still 'booking': once _book saved the event the interview stands
            await db.interviews.delete_one({"_id": iv["_id"], "status": "booking"})
            if isinstance(exc, ProviderError):
                raise _provider_error(exc)
            raise


@router.post("/jobs/{job_id}/candidates/{candidate_id}/interviews/link")
async def create_link(job_id: str, candidate_id: str, body: LinkIn,
                      job: dict = Depends(require_job_action(SCHEDULE_ACTION)), user: AuthUser = Depends(get_current_user)):
    """Offer slots to the candidate through a public link; the link is shown once (only its hash is kept)."""
    m = await require_scheduler(user)
    await rate_limit(user.uid, "booking")
    await _organizer_connection(user.uid, m["org_id"])
    now = datetime.now(timezone.utc)
    # Times that have just passed are dropped; naive comparison, so an odd year can't overflow here
    slots = sorted({_bookable(s) for s in body.slots if s.replace(tzinfo=None) > naive(now) - timedelta(days=1) and
                    (s.year > now.year + 1 or utc(s) > now)})
    if not slots:
        raise HTTPException(400, "Offer at least one time in the future")
    await _require_open(job_id, candidate_id)
    async with erasure.booking(job_id, candidate_id):  # see book()
        iv = await _new_interview(job, candidate_id, body, m, user, "proposed")
        token = secrets.token_urlsafe(32)
        expires = now + timedelta(days=body.expires_in_days)
        iv = await db.interviews.find_one_and_update(
            {"_id": iv["_id"]},
            {"$set": {"token_hash": _hash(token), "offered_slots": [naive(s) for s in slots], "token_expires_at": naive(expires)}},
            return_document=ReturnDocument.AFTER)
    url = schedule_url(token)
    return await _respond(iv, url=url, email=await _email_candidate(iv, "link", user, link=url))


@router.get("/interviews")
async def list_interviews(job_id: Optional[str] = None, mine: bool = False, user: AuthUser = Depends(get_current_user)):
    """Upcoming interviews of the workspace (scheduled, and proposed links not yet expired)."""
    reject_api_key(user)
    m = await access(user)
    now = datetime.utcnow()
    q = {"org_id": m["org_id"], "$or": [{"status": "scheduled", "end": {"$gte": now}},
                                        {"status": {"$in": ["proposed", "booking"]}, "token_expires_at": {"$gt": now}}]}
    if job_id:
        q["job_id"] = str(job_id)
    visible = await _visible_job_ids(m)
    if visible is not None:
        q = {"$and": [q, {"job_id": {"$in": visible}}]}
    if mine:
        q = {"$and": [q, {"$or": [{"organizer_uid": user.uid}, {"interviewer_uids": user.uid}]}]}
    docs = await db.interviews.find(q).to_list(500)
    docs.sort(key=lambda d: d.get("start") or (d.get("offered_slots") or [d.get("created_at")])[0])
    return {"interviews": await _shown(docs)}


async def _calendar_change(iv: dict):
    """The booking lease around a reschedule or cancel, so a candidate removal can't cross it
    (app.services.erasure). A deleted job's interviews have no application and can't be removed
    any more, so they go ahead without one."""
    if not await db.jobs.find_one({"_id": oid(iv["job_id"])}, {"_id": 1}):
        return contextlib.nullcontext()
    return erasure.booking(iv["job_id"], iv["candidate_id"])


def _cancellable(iv: dict) -> bool:
    """Proposed or scheduled, or a booking claim that was abandoned (scheduling.is_stuck)."""
    return iv["status"] in ("proposed", "scheduled") or scheduling.is_stuck(iv)


async def _current(iv: dict, statuses: tuple, msg: str) -> dict:
    """Re-read the interview once the lease is held."""
    iv = await db.interviews.find_one({"_id": iv["_id"]})
    if not iv or iv["status"] not in statuses:
        raise HTTPException(409, msg)
    return iv


@router.patch("/interviews/{interview_id}")
async def reschedule(interview_id: str, body: RescheduleIn, user: AuthUser = Depends(get_current_user)):
    m, iv = await _interview(interview_id, user)
    await rate_limit(user.uid, "booking")
    if iv["status"] != "scheduled":
        raise HTTPException(409, "Only scheduled interviews can be moved")
    start = _bookable(body.start)
    async with _hold([i["uid"] for i in iv["interviewers"]]) as still_held, await _calendar_change(iv):
        iv = await _current(iv, ("scheduled",), "Only scheduled interviews can be moved")
        duration = body.duration_minutes or iv["duration_minutes"]
        end = start + timedelta(minutes=duration)
        conn = await _event_connection(iv)
        if not conn:
            raise HTTPException(400, "The organizer's calendar that holds this event is no longer connected")
        try:
            busy = await _conflicts(m["org_id"], iv["interviewers"], start, end, moving=iv)
            if busy:
                raise HTTPException(409, f"That time isn't free for {', '.join(busy)}")
            if not await still_held():
                raise HTTPException(409, LOST_TIME)
            await scheduling.move_event(conn, iv["provider_event_id"], start, end)
            if not await still_held():
                await scheduling.move_event(conn, iv["provider_event_id"], utc(iv["start"]), utc(iv["end"]))
                raise HTTPException(409, LOST_TIME)
        except ProviderError as exc:
            raise _provider_error(exc)
        iv = await db.interviews.find_one_and_update(
            {"_id": iv["_id"]},
            {"$set": {"start": naive(start), "end": naive(end), "duration_minutes": duration},
             **_history("rescheduled", user.uid, previous_start=iv["start"])},
            return_document=ReturnDocument.AFTER)
    return await _respond(iv, email=await _email_candidate(iv, "rescheduled", user), slack=await _notify_slack(iv, "rescheduled"))


@router.post("/interviews/{interview_id}/cancel")
async def cancel(interview_id: str, user: AuthUser = Depends(get_current_user)):
    m, iv = await _interview(interview_id, user)
    if not _cancellable(iv):
        raise HTTPException(409, "This interview can't be cancelled")
    async with await _calendar_change(iv):
        iv = await _current(iv, ("proposed", "booking", "scheduled"), "This interview can't be cancelled")
        if not _cancellable(iv):
            raise HTTPException(409, "The candidate is booking this interview right now. Refresh and try again.")
        was_scheduled = iv["status"] == "scheduled"
        calendar = None  # for scheduled interviews: whether the calendar event went too
        if was_scheduled and iv.get("provider_event_id"):
            conn = await _event_connection(iv)
            if conn:
                try:
                    await scheduling.cancel_event(conn, iv["provider_event_id"])
                except ProviderError as exc:
                    if "HTTP 404" not in str(exc) and "HTTP 410" not in str(exc):  # already deleted there
                        raise _provider_error(exc)
                calendar = {"deleted": True, "error": None}
            else:  # cancel here anyway (the organizer may have left), but say the event is still there
                calendar = {"deleted": False, "error": f"The calendar event is still on {iv.get('organizer_name') or 'the organizer'}'s "
                            "calendar, which is no longer connected. Delete it there so attendees are told."}
        # Conditional on the status (and claim time) read above, so a candidate's pick that claimed the link meanwhile wins
        iv = await db.interviews.find_one_and_update(
            {"_id": iv["_id"], "status": iv["status"], "booking_started_at": iv.get("booking_started_at")},
            {"$set": {"status": "cancelled"}, "$unset": {"token_hash": ""},
             **_history("cancelled", user.uid, calendar_event_deleted=calendar["deleted"] if calendar else None)},
            return_document=ReturnDocument.AFTER)
        if not iv:
            raise HTTPException(409, "The candidate is booking this interview right now. Refresh and try again.")
    out = {}
    if calendar:
        out["calendar"] = calendar
    if was_scheduled:
        out["email"] = await _email_candidate(iv, "cancelled", user)
        out["slack"] = await _notify_slack(iv, "cancelled")
    return await _respond(iv, **out)


# ── Candidate's scheduling page (public) ────────────────────────────────

def _client_key(request: Request) -> str:
    return f"ip:{request.client.host if request.client else '?'}"


async def _by_token(token: str) -> dict:
    iv = await db.interviews.find_one({"token_hash": _hash(token)}) if 20 <= len(token) <= 100 else None
    # The link dies with its job or the candidate's application (job deleted, candidate removed)
    if not iv or iv["status"] == "cancelled" or not await db.applications.find_one(
            {"job_id": iv["job_id"], "candidate_id": iv["candidate_id"]}, {"_id": 1}):
        raise HTTPException(404, "This scheduling link isn't valid")
    if iv["status"] != "scheduled" and await _closed(iv["job_id"], iv["candidate_id"]):
        # The same words for every reason: the page must not be how someone learns they were rejected
        raise HTTPException(410, "This scheduling link is no longer open. Contact the recruiter if you have questions.")
    return iv


def _public_out(iv: dict) -> dict:
    """Only what the candidate needs: no ids, emails or other candidates' data."""
    now = datetime.now(timezone.utc)
    out = {"job_title": iv.get("job_title"), "workspace": iv.get("org_name"),
           "interviewers": [i.get("name") or "Interviewer" for i in iv.get("interviewers", [])],
           "duration_minutes": iv["duration_minutes"], "location_type": iv.get("location_type"),
           "status": "scheduled" if iv["status"] == "scheduled" else "open",
           "expires_at": iso(iv.get("token_expires_at"))}
    if iv["status"] == "scheduled":
        out.update(start=iso(iv["start"]), end=iso(iv["end"]), join_url=iv.get("join_url"))
    else:
        out["slots"] = [iso(s) for s in iv.get("offered_slots", []) if utc(s) > now]
    return out


@public_router.get("/{token}")
async def public_schedule(token: str, request: Request):
    await rate_limit(_client_key(request), "public_schedule", fail_open=False)
    iv = await _by_token(token)
    if iv["status"] != "scheduled" and utc(iv["token_expires_at"]) <= datetime.now(timezone.utc):
        raise HTTPException(410, "This scheduling link has expired. Ask the recruiter for a new one.")
    return _public_out(iv)


@public_router.post("/{token}")
async def public_pick(token: str, body: PickIn, request: Request):
    """The candidate books one of the offered slots. Single use: the first successful pick wins."""
    await rate_limit(_client_key(request), "public_schedule", fail_open=False)
    iv = await _by_token(token)
    now = datetime.now(timezone.utc)
    if iv["status"] == "scheduled":
        raise HTTPException(409, "This interview is already booked")
    if utc(iv["token_expires_at"]) <= now:
        raise HTTPException(410, "This scheduling link has expired. Ask the recruiter for a new one.")
    try:
        start = utc(body.start)
    except OverflowError:
        raise HTTPException(400, "Pick one of the offered times")
    if start <= now or naive(start) not in iv.get("offered_slots", []):
        raise HTTPException(400, "Pick one of the offered times")
    # The booking lease keeps a candidate removal from crossing this booking (app.services.erasure)
    try:
        lease = await erasure.start_booking(iv["job_id"], iv["candidate_id"])
    except HTTPException as exc:  # candidate removed or being removed; or the recruiter is changing it
        if exc.status_code == 404:
            raise HTTPException(404, "This scheduling link isn't valid")
        raise HTTPException(409, "This interview is being changed right now. Please try again in a moment.")
    try:
        # Claim the link so two picks can't both book. A claim left by a crashed attempt is free again.
        started = datetime.utcnow()
        claimed = await db.interviews.find_one_and_update(
            {"_id": iv["_id"], "$or": [{"status": "proposed"}, scheduling.stuck_booking()]},
            {"$set": {"status": "booking", "booking_started_at": started}}, return_document=ReturnDocument.AFTER)
        if not claimed:
            raise HTTPException(409, "This interview is already being booked")
        mine = {"_id": iv["_id"], "status": "booking", "booking_started_at": started}
        try:
            await provider_keys.use_org(iv["org_id"])  # Composio fallback email uses the workspace's key
            async with _hold(iv["interviewer_uids"]) as still_held:
                busy = await _conflicts(iv["org_id"], iv["interviewers"], start, start + timedelta(minutes=iv["duration_minutes"]))
                if busy:
                    await db.interviews.update_one(mine, {"$pull": {"offered_slots": naive(start)}})
                    raise HTTPException(409, "That time was just taken. Please pick another.")
                result = await _book(claimed, start, None, still_held, body.timezone)
        except BaseException as exc:
            # Give the link back while our claim still holds. Once _book saved the event the status is
            # 'scheduled', so this matches nothing and the booking stands.
            await db.interviews.update_one(mine, {"$set": {"status": "proposed"}, "$unset": {"booking_started_at": ""}})
            if isinstance(exc, ProviderError):
                logger.warning("Self-scheduling booking failed for interview %s: %s", iv["_id"], exc)
                raise HTTPException(502, "We couldn't book this time. Please try again, or contact the recruiter.")
            raise
    finally:
        await erasure.end_booking(iv["job_id"], iv["candidate_id"], lease)
    return _public_out(await db.interviews.find_one({"_id": iv["_id"]})) | {"email_sent": result["email"]["sent"]}
