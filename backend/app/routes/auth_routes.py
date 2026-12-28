from datetime import datetime

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException

from app.auth import AuthUser, get_current_user, upsert_user
from app.database import db
from app.org import reject_api_key
from app.services.workspace_deletion import ConfirmDelete, begin_workspace_deletion, cancel_workspace_deletion, drop_membership, erase_workspace
from app.services import audit

router = APIRouter(prefix="/auth", tags=["auth"])

EXPORT_AUDIT_LIMIT = 1000


@router.get("/me")
async def get_me(user: AuthUser = Depends(get_current_user)):
    """Return (and record) the signed-in user. The frontend calls this after login."""
    return await upsert_user(user)


def _pick(doc: dict, keys) -> dict:
    return {k: doc[k] for k in keys if k in doc}


@router.get("/me/export")
async def export_me(user: AuthUser = Depends(get_current_user)):
    """The signed-in person's own records (account data). Never key hashes, tokens or invite links."""
    reject_api_key(user)
    members = await db.org_members.find({"uid": user.uid}, {"_id": 0}).to_list(100)
    names = {str(o["_id"]): o.get("name") async for o in
             db.orgs.find({"_id": {"$in": [ObjectId(m["org_id"]) for m in members if ObjectId.is_valid(m["org_id"])]}},
                          {"name": 1})}
    return {
        "exported_at": datetime.utcnow(),
        "account": await db.users.find_one({"uid": user.uid}, {"_id": 0}),
        "memberships": [{**m, "workspace_name": names.get(m["org_id"])} for m in members],
        "api_keys": [_pick(k, ("org_id", "name", "prefix", "created_at", "last_used_at", "revoked_at"))
                     async for k in db.api_keys.find({"created_by": user.uid})],
        "calendar_connections": [_pick(c, ("org_id", "provider", "email", "scopes", "status", "connected_at", "expires_at"))
                                 async for c in db.user_connections.find({"uid": user.uid})],
        "slack_connections": [_pick(c, ("org_id", "team", "channel_name", "connected_at"))
                              async for c in db.slack_connections.find({"connected_by": user.uid})],
        "invites_sent": [_pick(i, ("org_id", "email", "role", "status", "created_at", "expires_at"))
                         async for i in db.invites.find({"invited_by": user.uid})],
        "activity": [{**_pick(e, ("org_id", "at", "action", "target", "details"))} async for e in
                     db.audit_events.find({"actor.uid": user.uid}).sort("at", -1).limit(EXPORT_AUDIT_LIMIT)],
        "activity_limit": EXPORT_AUDIT_LIMIT,
    }


@router.delete("/me")
async def delete_me(body: ConfirmDelete, user: AuthUser = Depends(get_current_user)):
    """Delete the signed-in person's account data. A workspace they own alone goes with it.

    The sign-in account itself (Firebase) is deleted by the browser afterwards.
    """
    reject_api_key(user)
    if body.confirm != "DELETE":
        raise HTTPException(400, 'Type DELETE to confirm')
    members = [m async for m in db.org_members.find({"uid": user.uid})]  # every one, however many
    owned = [m["org_id"] for m in members if m["role"] == "owner"]
    # Workspaces whose deletion they started and that stopped after their membership went
    owned += [str(o["_id"]) async for o in db.orgs.find({"deleting.by": user.uid}, {"_id": 1})
              if str(o["_id"]) not in owned]
    # Check everything before changing anything
    fenced = []
    try:
        for org_id in owned:
            if await db.org_members.find_one({"org_id": org_id, "uid": {"$ne": user.uid}}, {"_id": 1}):
                raise HTTPException(409, "You own a workspace with other members. Make someone else the owner first (Settings > Workspace), then delete your account.")
            fenced.append((org_id, *await begin_workspace_deletion(org_id, user.uid)))
    except HTTPException:
        for org_id, token, started in fenced:
            await cancel_workspace_deletion(org_id, token, started)
        raise
    for org_id in owned:
        await erase_workspace(org_id)
    for m in members:
        if m["role"] != "owner":
            await drop_membership(m["org_id"], user.uid)
            # Ids only: no email in the log
            await audit.record(user, "account.deleted", m["org_id"], target={"uid": user.uid})
    # Pending invites they sent stop working; their keys anywhere else too
    await db.invites.delete_many({"invited_by": user.uid, "status": {"$ne": "accepted"}})
    # Invites they accepted, or that were addressed to them, no longer name them
    theirs = [{"accepted_by": user.uid}] + ([{"email": user.email.lower()}] if user.email and user.email_verified else [])
    await db.invites.delete_many({"$or": theirs})
    await db.api_keys.update_many({"created_by": user.uid, "revoked_at": None}, {"$set": {"revoked_at": datetime.utcnow()}})
    await db.oauth_states.delete_many({"uid": user.uid})
    await db.users.delete_one({"uid": user.uid})
    return {"deleted": True}
