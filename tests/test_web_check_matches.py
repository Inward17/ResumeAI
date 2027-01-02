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
    ("Indigo Tangerine", ("https://it.example", "How to get it done", "Make it work")),
    ("Q.X. Zorblatt", ("https://www.zorbla.com", "Zorbla", "")),
    ("Quillmark Technologies", ("https://technologies.example.com", "Technologies - Official", "New technologies")),
])
async def test_one_shared_word_is_not_a_match(name, row):
    result = await _check(name, "experience", row)
    assert not result["verified"] and result["confidence"] < 40


@pytest.mark.parametrize("row", [
    ("https://quillmark.com", "quillmark.com", "This domain is for sale. Buy this domain."),
    ("https://www.hugedomains.com/domain_profile.cfm?d=quillmark.com", "Quillmark.com", "Quillmark"),
    ("https://dan.com/buy-domain/quillmark.com", "Quillmark", "Quillmark"),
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
    ("Nestlé", "experience", ("https://www.nestle.com", "Nestle: Good food, good life", "Official site of Nestle")),
    ("Nestle", "experience", ("https://www.nestle.com", "Nestlé Global", "")),
    ("Sedo GmbH", "experience", ("https://sedo.com/us/about-us/", "About Sedo", "Sedo is a domain marketplace based in Cologne")),
    ("Hewlett Packard", "experience", ("https://www.hp.com", "HP", "")),
    ("Divers Alert Network", "experience", ("https://dan.org/", "Divers Alert Network", "")),
    ("J.P. Morgan", "experience", ("https://www.jpmorgan.com", "JPMorgan", "")),
    ("J.P. Morgan", "experience", ("https://www.jpmorganchase.com", "JPMorganChase", "")),
    ("J P Morgan", "experience", ("https://www.jpmorgan.com", "JP Morgan", "")),
    ("JPMorgan", "experience", ("https://www.jpmorgan.com", "J.P. Morgan", "")),
    ("Accentur Solutions", "experience", ("https://www.accenture.com", "Accenture", "")),
])
async def test_real_organisations_are_still_found(name, kind, row):
    assert (await _check(name, kind, row))["verified"]


async def test_a_domain_shops_listing_does_not_confirm_the_shop():
    row = ("https://sedo.com/search/details/?domain=sedoshop.com", "sedoshop.com", "The domain is for sale at Sedo")
    assert not (await _check("Sedo", "experience", row))["verified"]


@pytest.mark.parametrize("second_query, fallback", [
    ([{"href": "https://www.quillmark.com", "title": "Quillmark - Careers", "body": "Quillmark"}], []),
    ([], [{"href": "https://www.quillmark.com", "title": "Quillmark - Careers", "body": "Quillmark"}]),
])
async def test_only_adverts_means_keep_looking(second_query, fallback):
    from app.services.verifier import verify_entity
    advert = [{"href": "https://duckduckgo.com/y.js?ad_domain=x.com", "title": "Quillmark deals", "body": "Quillmark"}]
    answers = [advert, second_query]
    with patch("app.services.verifier.search_web", new=AsyncMock(side_effect=lambda *a: answers.pop(0) if answers else [])), \
         patch("app.services.verifier.firecrawl_search", new=AsyncMock(return_value=fallback)):
        assert (await verify_entity("Quillmark Pvt Ltd", "experience"))["verified"]
