"""Dates at the ends of the calendar and huge page numbers are answered, not a server error."""
import pytest


@pytest.mark.parametrize("path", ["/api/org/activity", "/api/reports/overview"])
@pytest.mark.parametrize("day", ["0001-01-01", "9999-12-31"])
async def test_first_and_last_day(client, mock_db, path, day):
    await client.get("/api/org")
    assert (await client.get(path, params={"from": day, "to": day})).status_code == 200


async def test_huge_page_number_refused(client, mock_db):
    await client.get("/api/org")
    assert (await client.get("/api/org/activity", params={"skip": 10 ** 30})).status_code == 422
