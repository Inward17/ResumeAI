"""
GET /api/observability/config: where the operator's Grafana dashboard lives, for the
Settings > Observability tab (an iframe of the dashboard).

Telemetry covers every workspace and logs can quote candidate data, so this is for the
people running the service, not workspace users:

  GRAFANA_URL                 Grafana base URL; unset = feature off (404 for everyone)
  OBSERVABILITY_ADMIN_EMAILS  comma-separated verified emails allowed to see the tab;
                              empty = nobody (except the AUTH_DISABLED local dev user)

This only decides whether the app shows the tab. The iframe talks to Grafana directly,
so a deployed Grafana must require its own login (docs/OBSERVABILITY.md).
"""
import os

from fastapi import APIRouter, Depends, HTTPException

from app import auth
from app.auth import AuthUser, get_current_user

router = APIRouter()

DASHBOARD_UID = "resumeai"


def can_view(user: AuthUser) -> bool:
    if user.provider == "api_key":
        return False
    if auth.AUTH_DISABLED and user.provider == "disabled":
        return True
    admins = {e.strip().lower() for e in os.getenv("OBSERVABILITY_ADMIN_EMAILS", "").split(",") if e.strip()}
    return bool(user.email_verified and user.email and user.email.lower() in admins)


@router.get("/observability/config")
async def observability_config(user: AuthUser = Depends(get_current_user)):
    grafana_url = os.getenv("GRAFANA_URL", "").strip().rstrip("/")
    if not grafana_url.startswith(("http://", "https://")):
        raise HTTPException(404, "Observability is not configured")
    if not can_view(user):
        raise HTTPException(403, "Observability is only available to the people who run this service")
    return {"grafana_url": grafana_url, "dashboard_uid": DASHBOARD_UID}
