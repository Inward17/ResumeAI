"""Candidate list: paging (total / next_skip, stable order) and the fast JSON encoder."""
import json
from datetime import date, datetime, timedelta

from fastapi.encoders import jsonable_encoder

from app.utils.fast_json import json_response
from tests.conftest import create_owned_job

BASE = datetime(2026, 11, 1, 9, 0, 0)


async def _job_with(mock_db, n, same_date=False):
    job_id = await create_owned_job(mock_db)
    for i in range(n):
        cid = f"c{i:02d}"
        await mock_db.candidates.insert_one({"candidate_id": cid, "parsed": {"personal_info": {"full_name": f"Person {i}"}}})
        await mock_db.applications.insert_one({"candidate_id": cid, "job_id": job_id, "status": "Under Review",
                                               "application_date": BASE if same_date else BASE + timedelta(hours=i)})
    return job_id


async def test_pages_cover_every_candidate_once(client, mock_db):
    job_id = await _job_with(mock_db, 7, same_date=True)  # equal dates: order must still be stable
    seen, skip, pages = [], 0, 0
    while skip is not None:
        data = (await client.get(f"/api/v1/jobs/{job_id}/candidates?skip={skip}&limit=3")).json()
        assert data["total"] == 7
        seen += [c["candidate_id"] for c in data["candidates"]]
        skip, pages = data["next_skip"], pages + 1
    assert pages == 3 and sorted(seen) == [f"c{i:02d}" for i in range(7)] and len(set(seen)) == 7


async def test_newest_first_and_last_page_has_no_next(client, mock_db):
    job_id = await _job_with(mock_db, 4)
    data = (await client.get(f"/api/v1/jobs/{job_id}/candidates")).json()
    assert [c["candidate_id"] for c in data["candidates"]] == ["c03", "c02", "c01", "c00"]
    assert data["total"] == 4 and data["next_skip"] is None
    assert data["candidates"][0]["application_date"] == (BASE + timedelta(hours=3)).isoformat()
    empty = (await client.get(f"/api/v1/jobs/{job_id}/candidates?skip=10")).json()
    assert empty["candidates"] == [] and empty["next_skip"] is None


async def test_fast_json_matches_fastapi_encoding():
    content = {"when": datetime(2026, 1, 2, 3, 4, 5, 6), "day": date(2026, 1, 2),
               "tags": {"a"}, "nested": [{"x": None, "y": 1.5, "name": "Zoë"}], "flag": True}
    body = json.loads(json_response(content).body)
    assert body == jsonable_encoder(content)
    assert "Zoë".encode() in json_response(content).body  # not \\u-escaped, like JSONResponse
