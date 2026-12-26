"""Does the GitHub account linked on a resume belong to the candidate?

Anyone can link anyone's account, so its work only counts once something on GitHub ties it to the
person: the profile's name or public email, the account name, or the name and email on the commits
the account made in its own repositories.
"""
import re
import unicodedata

from rapidfuzz import fuzz

CONFIRMED = "confirmed"
DIFFERENT_NAME = "different_name"   # the profile carries someone else's full name
UNCONFIRMED = "unconfirmed"         # nothing on the account says whose it is
_REPOS_TO_READ = 2
_COMMITS_TO_READ = 10


def _words(name) -> list:
    """Lower-case words of a name without accents and initials.

    Only scripts with capitals have initials: in Chinese or Korean one character is a whole name part.
    """
    plain = "".join(c for c in unicodedata.normalize("NFKD", str(name or "")) if not unicodedata.combining(c))
    # Back to whole Korean syllables; vowel signs (category M) belong to the word they are in
    plain = unicodedata.normalize("NFC", plain).lower()
    words = "".join(c if unicodedata.category(c)[0] in "LM" else " " for c in plain).split()
    return [w for w in words if len(w) > 1 or w.upper() == w]


def same_name(a, b) -> bool:
    """'Asha R. Verma' and 'Verma Asha' are the same name; 'Asha' alone doesn't confirm 'Asha Verma'."""
    wa, wb = set(_words(a)), set(_words(b))
    if not wa or not wb:
        return False
    if wa == wb or (min(len(wa), len(wb)) >= 2 and (wa <= wb or wb <= wa)):
        return True
    return min(len(wa), len(wb)) >= 2 and fuzz.ratio(" ".join(sorted(wa)), " ".join(sorted(wb))) >= 90


def _login_is_name(login: str, words: list) -> bool:
    """asha-verma99, AshaVerma and vermaasha-dev are Asha Verma; joannleeds isn't Ann Lee."""
    if len(words) < 2:
        return False
    first, last = words[0], words[-1]
    parts = {p.lower() for p in re.findall(r"[A-Z]?[a-z]+|[A-Z]+", login)} | set(re.findall(r"[a-z]+", login.lower()))
    return {first, last} <= parts or bool({first + last, last + first, "".join(words)} & parts)


async def check(client, username: str, repos: list, name: str, email: str) -> str:
    """CONFIRMED, DIFFERENT_NAME or UNCONFIRMED. client.failure is set when GitHub didn't answer."""
    email = (email or "").strip().lower()

    def fits(their_name, their_email) -> bool:
        return same_name(name, their_name) or bool(email and str(their_email or "").strip().lower() == email)

    profile = await client.get_user(username) or {}
    if fits(profile.get("name"), profile.get("email")):
        return CONFIRMED
    words, theirs = _words(name), _words(profile.get("name"))
    someone_else = bool(words) and len(theirs) >= 2 and not set(words) & set(theirs)
    if not someone_else and _login_is_name(username, words):
        return CONFIRMED

    own = [r for r in repos if not r.get("fork") and ((r.get("owner") or {}).get("login") or username).lower() == username.lower()]
    own.sort(key=lambda r: r.get("pushed_at") or "", reverse=True)
    for repo in own[:_REPOS_TO_READ]:
        for commit in await client.get_repo_commits(username, repo.get("name", ""), username, max_commits=_COMMITS_TO_READ):
            author = (commit.get("commit") or {}).get("author") or {}
            if fits(author.get("name"), author.get("email")):
                return CONFIRMED

    return DIFFERENT_NAME if someone_else else UNCONFIRMED
