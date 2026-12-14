"""Candidate list: paging (after cursor and the older skip, stable order) and the fast JSON encoder."""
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


async def _all_by_cursor(client, job_id, limit, between_pages=None):
    seen, after, pages = [], None, 0
    while True:
        q = f"limit={limit}" + (f"&after={after}" if after else "")
        data = (await client.get(f"/api/v1/jobs/{job_id}/candidates?{q}")).json()
        seen += [c["candidate_id"] for c in data["candidates"]]
        pages += 1
        if data["next"] is None:
            return seen, pages
        after = data["next"]
        if between_pages:
            await between_pages(pages)


async def test_cursor_pages_cover_everyone_once(client, mock_db):
    job_id = await _job_with(mock_db, 7, same_date=True)
    seen, pages = await _all_by_cursor(client, job_id, 3)
    assert pages == 3 and sorted(seen) == [f"c{i:02d}" for i in range(7)] and len(set(seen)) == 7


async def test_removal_while_paging_skips_nobody(client, mock_db):
    job_id = await _job_with(mock_db, 7)

    async def remove_one_already_listed(page):
        if page == 1:  # c06 (newest) was on page 1
            await mock_db.applications.delete_one({"job_id": job_id, "candidate_id": "c06"})

    seen, _ = await _all_by_cursor(client, job_id, 3, remove_one_already_listed)
    assert seen == ["c06", "c05", "c04", "c03", "c02", "c01", "c00"]


async def test_cursor_reaches_undated_applications(client, mock_db):
    job_id = await _job_with(mock_db, 3)
    await mock_db.candidates.insert_one({"candidate_id": "old", "parsed": {"personal_info": {"full_name": "Old"}}})
    await mock_db.applications.insert_one({"candidate_id": "old", "job_id": job_id, "status": "Under Review"})
    seen, _ = await _all_by_cursor(client, job_id, 2)
    assert seen == ["c02", "c01", "c00", "old"]


async def test_bad_cursor_is_400(client, mock_db):
    job_id = await _job_with(mock_db, 1)
    assert (await client.get(f"/api/v1/jobs/{job_id}/candidates?after=nonsense")).status_code == 400


async def test_fast_json_matches_fastapi_encoding():
    content = {"when": datetime(2026, 1, 2, 3, 4, 5, 6), "day": date(2026, 1, 2),
               "tags": {"a"}, "nested": [{"x": None, "y": 1.5, "name": "Zoë"}], "flag": True}
    body = json.loads(json_response(content).body)
    assert body == jsonable_encoder(content)
    assert "Zoë".encode() in json_response(content).body  # not \\u-escaped, like JSONResponse
