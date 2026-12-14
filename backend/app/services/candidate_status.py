"""
Candidate pipeline statuses and the old spellings they replace.

frontend/src/lib/statuses.js must list the same statuses.
"""


# The one list of application statuses shared with the frontend
CANDIDATE_STATUSES = ["Under Review", "Shortlisted", "Interview", "Offer", "Hired", "Rejected"]


_STATUS_LOOKUP = {s.lower(): s for s in CANDIDATE_STATUSES}
# Values written by older UI versions
_STATUS_LOOKUP.update({"new": "Under Review", "reviewing": "Under Review", "pending review": "Under Review"})


def normalize_status(status) -> str | None:
    """Canonical status for any accepted spelling, or None if unknown."""
    if not isinstance(status, str):
        return None
    return _STATUS_LOOKUP.get(status.strip().lower())


# Everyone who made it past screening, so hiring someone doesn't lower the shortlist rate
SHORTLISTED_STATUSES = ["Shortlisted", "Interview", "Offer", "Hired"]
