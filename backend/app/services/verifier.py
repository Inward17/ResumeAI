"""
Verifier service - handles verification, scoring, and variation generation
"""
import re
import asyncio
import unicodedata
from typing import List, Dict
from rapidfuzz import fuzz
import tldextract
from itertools import permutations
from urllib.parse import urlsplit

from app.services.search import search_web, firecrawl_search
from app.utils.text_utils import without_parentheses


# ============================================================================
# VARIATION GENERATION
# ============================================================================

def generate_variations(name: str, field_type: str) -> List[str]:
    """Generate all name variations for searching"""
    variations = [name]
    
    if field_type in ("education", "university"):
        variations.extend(_education_variations(name))
    else:  # experience or company
        variations.extend(_company_variations(name))
    
    # Remove duplicates
    seen = set()
    unique = []
    for v in variations:
        v_lower = v.lower().strip()
        if v_lower and v_lower not in seen:
            seen.add(v_lower)
            unique.append(v)
    
    return unique


def _company_variations(name: str) -> List[str]:
    """Generate company name variations"""
    variations = []
    clean = _clean_company_name(name)
    words = clean.split()
    
    # Remove suffixes
    no_suffix = re.sub(
        r'\s*(Inc|LLC|Ltd|Pvt|Corp|Technologies?|Solutions?|Services?|Works?)\s*$',
        '', clean, flags=re.IGNORECASE
    ).strip()
    if no_suffix != clean:
        variations.append(no_suffix)
    
    # Word reordering (2-3 words only)
    if 2 <= len(words) <= 3:
        for perm in permutations(words):
            variations.append(' '.join(perm))
    
    # Singular/plural swaps
    for idx, word in enumerate(words):
        if word.lower() in ['work', 'works']:
            modified = words.copy()
            modified[idx] = 'Works' if word.lower() == 'work' else 'Work'
            variations.append(' '.join(modified))
    
    # Abbreviation
    abbr = _generate_abbreviation(clean)
    if abbr and len(abbr) >= 2:
        variations.append(abbr.upper())
    
    return variations


def _education_variations(name: str) -> List[str]:
    """Generate university name variations"""
    variations = []
    clean = _clean_education_name(name)
    words = clean.split()
    
    # Remove location (last 1-2 words)
    if len(words) > 3:
        variations.append(' '.join(words[:-1]))
    
    # Add/remove "University"
    if 'university' in clean.lower():
        no_univ = re.sub(r'\s*university\s*', ' ', clean, flags=re.IGNORECASE).strip()
        variations.append(no_univ)
    else:
        variations.append(f"{clean} University")
    
    # Abbreviation
    abbr = _generate_abbreviation(clean)
    if abbr and len(abbr) >= 2:
        variations.append(abbr.upper())
    
    # IIT pattern
    if 'institute of technology' in clean.lower():
        variations.append(clean.replace('Institute of Technology', 'IIT'))
    
    return variations


def _generate_abbreviation(text: str) -> str:
    """Generate abbreviation from text"""
    stop_words = {'the', 'of', 'and', 'for', 'in', 'at', 'university', 'college', 'limited', 'private'}
    words = [w for w in text.lower().split() if w not in stop_words and len(w) > 2]
    return ''.join(word[0] for word in words) if words else ""


def _clean_company_name(name: str) -> str:
    """Clean company name"""
    name = " ".join(name.split())  # single spaces: the patterns below are quadratic on long runs
    name = re.sub(r'\s*(Inc\.|LLC|Ltd\.|Pvt\.|Corp\.)', '', name, flags=re.IGNORECASE)
    name = re.sub(r'\s*·.*$', '', name)
    return without_parentheses(name)


def _clean_education_name(name: str) -> str:
    """Clean university name"""
    name = without_parentheses(name)
    name = re.sub(r'\s*-\s*.*$', '', name)
    name = re.sub(r'\s*,.*$', '', name)
    return name.strip()


# ============================================================================
# WHICH RESULTS COUNT
# ============================================================================

# Words that don't tell one organisation from another
_GENERIC_WORDS = set((
    "the a an of and for in at co company corp corporation inc incorporated llc llp ltd limited plc gmbh pvt private "
    "group holdings technologies technology tech solutions solution services service systems works work consulting "
    "international global india university college institute school academy education").split())
_AD_LINK = re.compile(r"duckduckgo\.com/(?:y\.js|l/|go/)|/aclk\b|bing\.com/aclick|googleadservices|doubleclick", re.IGNORECASE)
_FOR_SALE = re.compile(
    r"(?:domain(?:\s+name)?|website|\.\w{2,6})\s+(?:is|may\s+be|are)?\s*(?:now\s+)?(?:available\s+)?(?:for\s+sale|parked)"
    r"|(?:buy|purchase|acquire)\s+(?:this|the)\s+domain", re.IGNORECASE)
_SHOP_WORDS = re.compile(r"premium\s+domain|domain\s+(?:broker|marketplace)", re.IGNORECASE)
# Whole domains: dan.com sells domain names, dan.org is the Divers Alert Network
_DOMAIN_SHOPS = {"hugedomains.com", "sedo.com", "sedo.co.uk", "sedo.de", "sedoparking.com", "afternic.com", "dan.com", "bodis.com",
                 "parkingcrew.com", "parkingcrew.net", "brandbucket.com", "undeveloped.com"}
# A result that doesn't name the organisation: below every "found" tag (compute_score)
_NOT_NAMED = 30


def _plain(text) -> str:
    """Lower case without accents: "Nestlé" and "nestle" are the same name."""
    return "".join(c for c in unicodedata.normalize("NFKD", str(text or "").lower()) if not unicodedata.combining(c))


def _usable(result: dict, name: str) -> bool:
    """False for adverts and pages selling a domain name: they say nothing about an organisation.

    The organisation can itself be a domain shop (Sedo): then only its sale listings are left out.
    """
    url = result.get('href') or ''
    if urlsplit(url).scheme not in ("http", "https") or _AD_LINK.search(url):
        return False
    text = f"{result.get('title') or ''} {result.get('body') or ''}"
    if _FOR_SALE.search(text):
        return False
    site = tldextract.extract(url)
    is_shop = f"{site.domain}.{site.suffix}".lower() in _DOMAIN_SHOPS
    employer_is_shop = is_shop and site.domain.lower() in re.sub(r"\W", "", _plain(name))
    return employer_is_shop or (not is_shop and not _SHOP_WORDS.search(text))


def _names_it(result: dict, name: str, field_type: str) -> bool:
    """True if the result has every distinctive word of the name (small spelling differences
    allowed), or sits on the domain that is its initials (tcs.com)."""
    clean = _clean_education_name(name) if field_type in ("education", "university") else _clean_company_name(name)
    clean = _plain(clean)
    words = re.findall(r"\w+", clean)
    distinctive = [w for w in words if w not in _GENERIC_WORDS] or words
    if not distinctive:
        return False
    domain = tldextract.extract(result.get('href') or '').domain.lower()
    initials = {_generate_abbreviation(clean), "".join(w[0] for w in words if w not in ("of", "the", "and", "for", "in", "at"))}
    # Two letters fit many names: the page must also call itself that ("HP" on hp.com)
    if domain in initials and (len(domain) >= 3 or (
            len(domain) == 2 and re.search(rf"\b{re.escape(domain.upper())}\b", result.get("title") or ""))):
        return True
    found = re.findall(r"\w+", _plain(f"{result.get('title') or ''} {result.get('body') or ''}"))
    # "J.P. Morgan", "JP Morgan" and "JPMorgan" are one name: compare it written together too
    together = {"".join(found[i:i + n]) for n in range(2, 5) for i in range(len(found) - n + 1)} | set(found)
    for joined in {"".join(distinctive), "".join(words)}:
        if joined in together or (len(joined) >= 5 and joined in domain.replace("-", "")):
            return True
    text = set(found)
    return all(w in text or (len(w) >= 3 and w in domain)
               or (len(w) >= 6 and any(fuzz.ratio(w, t) >= 88 for t in text if len(t) >= 5)) for w in distinctive)


# ============================================================================
# SCORING & VERIFICATION
# ============================================================================

def score_result(result: dict, name: str, field_type: str) -> dict:
    """Score a single search result"""
    url = result.get('href') or ''
    title = _plain(result.get('title'))
    snippet = _plain(result.get('body'))
    
    # Extract domain
    domain_info = tldextract.extract(url)
    domain = domain_info.domain
    suffix = domain_info.suffix
    
    confidence = 0
    match_type = "no_match"
    
    clean_name = _plain(_clean_education_name(name) if field_type in ("education", "university")
                        else _clean_company_name(name))
    
    # Text similarity (title + snippet)
    text_sim = max(
        fuzz.token_set_ratio(clean_name, title),
        fuzz.token_sort_ratio(clean_name, title),
        fuzz.partial_ratio(clean_name, title),
        fuzz.token_set_ratio(clean_name, snippet)
    )
    
    # Domain similarity
    domain_sim = _compute_domain_similarity(clean_name, domain)
    
    # Scoring
    if field_type in ("education", "university"):
        # Educational TLD bonus
        if any(pattern in suffix for pattern in ['.edu', '.ac']):
            confidence += 20
            match_type = "domain_match"
        
        # Domain match
        if domain_sim >= 85:
            confidence += 35
            match_type = "strong_domain_match"
        elif domain_sim >= 70:
            confidence += 25
        
        # Text match
        if text_sim >= 85:
            confidence += 45
        elif text_sim >= 70:
            confidence += 30
        elif text_sim >= 60:
            confidence += 20
        
        # Strong title match overrides weak domain
        if text_sim >= 80:
            confidence = max(confidence, 75)
            
    else:  # experience
        # Domain match
        if domain_sim >= 85:
            confidence += 40
            match_type = "strong_domain_match"
        elif domain_sim >= 70:
            confidence += 30
        
        # Text match
        if text_sim >= 85:
            confidence += 45
        elif text_sim >= 70:
            confidence += 30
        elif text_sim >= 60:
            confidence += 20
        
        # Official indicators
        if any(word in title for word in ['official', 'careers', 'about']):
            confidence += 10
        
        # Strong title match overrides
        if text_sim >= 80:
            confidence = max(confidence, 75)
    
    confidence = min(confidence, 100)
    
    return {
        "confidence": round(confidence, 2),
        "match_type": match_type,
        "domain": f"{domain}.{suffix}",
        "title": result.get('title'),
        "snippet": result.get('body'),
        "url": url
    }


def _compute_domain_similarity(name: str, domain: str) -> float:
    """Compute similarity between name and domain"""
    name = name.lower().strip()
    domain = domain.lower().strip()
    
    # An IP address or malformed link has no domain, and "" is in every string
    if not name or not domain:
        return 0.0

    # Direct match. A one or two letter domain (x.com) must be a whole word of the name
    if name in domain or domain in (name if len(domain) > 2 else name.split()):
        return 100.0
    
    # Abbreviation match
    abbr = _generate_abbreviation(name)
    if abbr and abbr == domain:
        return 95.0
    if abbr and abbr in domain:
        return 85.0
    
    # Word matching
    name_words = [w for w in name.split() if len(w) > 2]
    if name_words:
        matches = sum(1 for word in name_words if word in domain)
        if matches > 0:
            ratio = matches / len(name_words)
            if ratio >= 0.7:
                return 80.0
            elif ratio >= 0.5:
                return 70.0
    
    # Fuzzy matching. partial_ratio finds a one or two letter domain inside almost any name
    return max(
        fuzz.ratio(name, domain),
        fuzz.partial_ratio(name, domain) if len(domain) > 2 else 0,
        fuzz.token_set_ratio(name, domain)
    )


# ============================================================================
# MAIN VERIFICATION FUNCTIONS
# ============================================================================

async def verify_entity(name: str, field_type: str) -> dict:
    """
    Verify a single entity (company or university)
    
    Returns:
        dict with verified, confidence, top_result, etc.
    """
    # Generate variations
    variations = generate_variations(name, field_type)
    
    # Search with variations until we find results
    results, answered = [], False
    for variation in variations[:5]:  # Try top 5 variations
        found = await search_web(variation, field_type)
        answered = answered or bool(found)
        results = [r for r in found or [] if _usable(r, name)]
        if results:
            break
    
    if not results:
        # DuckDuckGo often answers datacenter IPs with nothing: ask Firecrawl once
        found = await firecrawl_search(name, field_type)
        if found is None and not answered:
            # No search engine answered: couldn't check, which is not "not found"
            return {
                "verified": False,
                "confidence": 0,
                "match_type": "unavailable",
                "top_result": None,
                "unavailable": True,
            }

        results = [r for r in found or [] if _usable(r, name)]

    if not results:
        return {
            "verified": False,
            "confidence": 0,
            "match_type": "not_found",
            "top_result": None
        }
    
    # Score all results against original name AND variations
    scored_results = []
    for result in results:
        # Score against original
        original_score = score_result(result, name, field_type)
        
        # Score against variations (take best)
        variation_scores = [
            score_result(result, var, field_type) 
            for var in variations[:5]
        ]
        best_var_score = max(variation_scores, key=lambda x: x['confidence'])
        
        # Use better score
        final_score = (best_var_score if best_var_score['confidence'] > original_score['confidence'] 
                      else original_score)
        final_score['matched_variation'] = best_var_score['confidence'] > original_score['confidence']
        
        # Similar is not the same: one shared word must not confirm an organisation
        if not _names_it(result, name, field_type):
            final_score.update(confidence=min(final_score['confidence'], _NOT_NAMED), match_type="name_not_found")

        scored_results.append(final_score)
    
    # Return best match
    best = max(scored_results, key=lambda x: x['confidence'])
    best['verified'] = best['confidence'] >= 60
    
    return {
        "verified": best['verified'],
        "confidence": best['confidence'],
        "match_type": best['match_type'],
        "domain": best['domain'],
        "top_result": best['url'],
        "title": best['title'],
        "snippet": best['snippet'],
        "matched_variation": best.get('matched_variation', False)
    }


def extract_entities(profile: dict) -> dict:
    """Extract education and experience from LinkedIn profile"""
    educations = []
    experiences = []
    
    for edu in profile.get("educations", []):
        college = edu.get("title") or edu.get("subtitle") or edu.get("schoolName")
        if college:
            educations.append({"college": college})
    
    for exp in profile.get("experiences", []):
        company = exp.get("subtitle") or exp.get("companyName")
        position = exp.get("title") or "Unknown"
        if company:
            experiences.append({"company": company, "position": position})
    
    return {"educations": educations, "experiences": experiences}


async def verify_profile(profile: dict) -> dict:
    """
    Verify LinkedIn profile data
    
    THIS IS THE MAIN FUNCTION - Keep this signature unchanged!
    """
    entities = extract_entities(profile)
    
    # Verify education
    edu_tasks = [
        verify_entity(e["college"], "education") 
        for e in entities["educations"]
    ]
    edu_results = await asyncio.gather(*edu_tasks) if edu_tasks else []
    
    # Verify experience
    exp_tasks = [
        verify_entity(e["company"], "experience") 
        for e in entities["experiences"]
    ]
    exp_results = await asyncio.gather(*exp_tasks) if exp_tasks else []
    
    # Combine with original entities
    verified_edu = [
        {**entities["educations"][i], **edu_results[i]} 
        for i in range(len(edu_results))
    ]
    verified_exp = [
        {**entities["experiences"][i], **exp_results[i]} 
        for i in range(len(exp_results))
    ]
    
    # Organisations no search engine could look up are left out of the scores
    checked_edu = [e for e in verified_edu if not e.get("unavailable")]
    checked_exp = [e for e in verified_exp if not e.get("unavailable")]
    if (verified_edu or verified_exp) and not (checked_edu or checked_exp):
        return {"error": "Web search is unavailable (no search engine answered)", "source_status": "unavailable"}

    # Compute scores
    edu_score = compute_score(checked_edu, "education")
    exp_score = compute_score(checked_exp, "experience")
    
    return {
        "profile_url": profile.get("publicIdentifier", "N/A"),
        "education": edu_score,
        "experience": exp_score
    }


def compute_score(entries: list, field_type: str) -> dict:
    """Compute overall verification score"""
    if not entries:
        return {
            "details": [], 
            "average_score": 0, 
            "overall_tag": "Not Found"
        }
    
    scored = []
    total = 0
    
    for entry in entries:
        confidence = entry.get("confidence", 0)
        verified = entry.get("verified", False)
        
        # Determine tag
        if confidence >= 75:
            tag = "Verified"
        elif confidence >= 60:
            tag = "Likely Match"
        elif confidence >= 40:
            tag = "Uncertain"
        else:
            tag = "Not Found"
        
        scored.append({
            **entry,
            "score": confidence,
            "tag": tag
        })
        total += confidence
    
    avg = round(total / len(scored), 2) if scored else 0
    
    # Overall tag
    if avg >= 75:
        overall = "Verified"
    elif avg >= 60:
        overall = "Likely Match"
    elif avg >= 40:
        overall = "Uncertain"
    else:
        overall = "Not Found"
    
    return {
        "details": scored,
        "average_score": avg,
        "overall_tag": overall
    }