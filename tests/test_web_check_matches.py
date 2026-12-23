"""The web check finds an organisation only when a real result names it."""
import pytest
from unittest.mock import AsyncMock, patch

from app.services.verifier import verify_entity


async def _check(name, kind, *results):
    rows = [{"href": h, "title": t, "body": b} for h, t, b in results]
    with patch("app.services.verifier.search_web", new=AsyncMock(return_value=rows)), \
         patch("app.services.verifier.firecrawl_search", new=AsyncMock(return_value=[])):
        return await verify_entity(name, kind)


@pytest.mark.parametrize("name, row", [
    ("Northwind Paperclips", ("https://www.staples.example.com/paperclips", "Paperclips - official store", "Buy paperclips online")),
    ("Northwind Paperclips", ("https://northwind.org", "About Northwind", "Northwind is a sample database")),
    ("Zorblatt Institute of Technology", ("https://www.mit.edu", "Massachusetts Institute of Technology", "A university")),
    ("Quillmark Technologies", ("https://technologies.example.com", "Technologies - Official", "New technologies")),
])
async def test_one_shared_word_is_not_a_match(name, row):
    result = await _check(name, "experience", row)
    assert not result["verified"] and result["confidence"] < 40


@pytest.mark.parametrize("row", [
    ("https://quillmark.com", "quillmark.com", "This domain is for sale. Buy this domain."),
    ("https://www.hugedomains.com/domain_profile.cfm?d=quillmark.com", "Quillmark.com", "Quillmark"),
    ("https://duckduckgo.com/y.js?ad_domain=x.com", "Quillmark deals", "Quillmark"),
    ("/go/v1/abc", "Quillmark deals", "Quillmark"),
])
async def test_adverts_and_domains_for_sale_are_ignored(row):
    result = await _check("Quillmark", "experience", row)
    assert not result["verified"] and result["match_type"] == "not_found"


@pytest.mark.parametrize("name, kind, row", [
    ("Infosys Limited", "experience", ("https://www.infosys.com", "Infosys - Consulting", "Global leader")),
    ("Tata Consultancy Services", "experience", ("https://www.tcs.com", "TCS: IT Services", "Building on belief")),
    ("Goldman Sachs Group Inc.", "experience", ("https://www.goldmansachs.com", "Goldman Sachs", "Investment bank")),
    ("Walmart Labs", "experience", ("https://tech.walmart.com", "Walmart Global Tech", "Formerly Walmart Labs")),
    ("Indian Institute of Technology Delhi", "education", ("https://home.iitd.ac.in", "IIT Delhi", "Indian Institute of Technology Delhi")),
    ("University of Mumbai", "education", ("https://mu.ac.in", "University of Mumbai", "")),
    ("Accentur Solutions", "experience", ("https://www.accenture.com", "Accenture", "")),
])
async def test_real_organisations_are_still_found(name, kind, row):
    assert (await _check(name, kind, row))["verified"]
