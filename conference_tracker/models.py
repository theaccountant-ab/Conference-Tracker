"""Data models for the conference tracker.

`ExtractedConference` is the structured shape we ask the model to return when it
reads an email or web page. `Conference` is the persisted record (extraction
result + computed status + bookkeeping) that ends up as a row in the CSV.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, asdict
from typing import List, Optional
from urllib.parse import parse_qs, urlparse

from pydantic import BaseModel, Field


# Opaque search-grounding redirect links (and other non-addresses) that must
# never be stored as a conference's contact URL.
_JUNK_URL = re.compile(
    r"(?:^|//)(?:[\w.-]*\.)?(?:vertexaisearch\.cloud\.google\.com"
    r"|google\.com/url\?|grounding-api-redirect)",
    re.I,
)


_SAFELINK = re.compile(r"^https?://[\w.-]*safelinks\.protection\.outlook\.com/", re.I)


# A bare web address with no scheme, e.g. "www.fma.org/Tampa" or
# "ecfc.business-school.ed.ac.uk".
_BARE_DOMAIN = re.compile(r"^(?:www\.)?[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}(?:[/?#]\S*)?$", re.I)


def _blocked_link_hosts() -> set:
    """Hosts whose links are never stored, e.g. third-party conference listings.

    Read from the CT_BLOCKED_LINK_HOSTS environment variable (comma-separated
    host names, set as a repository secret), so the list itself lives outside
    the repository.
    """
    raw = os.environ.get("CT_BLOCKED_LINK_HOSTS", "")
    return {h.strip().lower().removeprefix("www.") for h in raw.split(",") if h.strip()}


def _is_blocked_link(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    return any(host == h or host.endswith("." + h) for h in _blocked_link_hosts())


def _clean_contact_url(url: Optional[str]) -> str:
    """Return a usable contact URL, or '' if it is junk.

    Outlook "safelinks" wrappers are unwrapped to the real target (they also
    embed the recipient's email address, which must not be published), and
    opaque search-grounding redirect links are dropped. A bare web address
    without a scheme gets "https://" so the site renders it as a link.
    """
    u = (url or "").strip()
    if _SAFELINK.match(u):
        target = parse_qs(urlparse(u).query).get("url", [""])[0]
        u = target.strip()
    if not u or _JUNK_URL.search(u) or "grounding-api-redirect" in u.lower():
        return ""
    if "@" not in u and "://" not in u and _BARE_DOMAIN.match(u):
        u = "https://" + u
    if "://" in u and _is_blocked_link(u):
        return ""
    return u


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _clean_date(value: Optional[str]) -> str:
    """Return the value if it is a YYYY-MM-DD date, else ''.

    Guards against the model leaking stray output (markup, JSON fragments)
    into a date field, which would otherwise be written to the CSV verbatim.
    """
    v = (value or "").strip()
    return v if _ISO_DATE.match(v) else ""


# Edition ordinals ("39th", "7th", "2nd") and standalone years ("2026"),
# optionally with a leading separator so "FEM-2026" -> "FEM" and "(CFP-2026)"
# -> "(CFP)". Stripping these keeps a recurring conference's name stable from
# one year (and edition) to the next, so it lands on the same row.
_EDITION_ORDINAL = re.compile(r"\b\d+(?:st|nd|rd|th)\b", re.IGNORECASE)
_YEAR = re.compile(r"[-–/]?\s*\b(?:19|20)\d{2}\b")
_EMPTY_OR_TRAILING_PARENS = re.compile(r"\(\s*([^()]*?)[\s\-–]*\)")
# A parenthetical that is just an acronym/abbreviation, e.g. " (CFP)", " (ICBFS)",
# " (ABFER-JFDS)" — dropped from the stored name.
_PAREN_ACRONYM = re.compile(r"\s*\(\s*[A-Z0-9][A-Z0-9&-]{1,11}\s*\)")


# "Annual" says nothing about which conference it is ("Annual Olin Finance
# Conference" is the Olin Finance Conference), so it is dropped from names.
# "Semi-Annual" and the "Annual Review of ..." journals keep it.
_ANNUAL = re.compile(r"(?<![\w-])annual\b(?!\s+reviews?\b)", re.IGNORECASE)


def drop_annual(name: str) -> str:
    """Remove the word "Annual" from a conference name.

    "European Finance Association Annual Meeting" -> "European Finance
    Association Meeting". A name that would be left as just "Conference" or
    "The Meeting" is returned unchanged.
    """
    name = (name or "").strip()
    s = re.sub(r"\s{2,}", " ", _ANNUAL.sub(" ", name))
    s = re.sub(r"\s+([,)])", r"\1", s).strip(" -–,")
    words = [w for w in s.split() if w.lower() != "the"]
    return s if len(words) >= 2 else name


# A trailing " / Conference" or " / AEA Meeting" is just a second name for the
# same event ("Western Finance Association Meeting / Conference"). A slash
# between organizers ("New York Fed / NYU Stern Conference on ...") is part of
# the name and stays: only a short last part (up to three words) that ends in
# an event word is dropped.
_SLASH_ALTERNATIVE = re.compile(r"^(.*\S)\s+/\s+((?:\S+\s+){0,2}\S+)$")
_ALTERNATIVE_EVENT_WORDS = {
    "conference", "meeting", "meetings", "symposium", "workshop", "seminar",
    "summit", "forum", "congress", "colloquium",
}


def drop_slash_alternative(name: str) -> str:
    """Remove a short trailing " / <other name>" from a conference name."""
    name = (name or "").strip()
    m = _SLASH_ALTERNATIVE.match(name)
    if m and m.group(2).split()[-1].lower() in _ALTERNATIVE_EVENT_WORDS:
        return m.group(1)
    return name


def clean_conference_name(name: str) -> str:
    """Drop edition numbers, years, "Annual" and parenthetical abbreviations.

    "The 39th Australasian Finance and Banking Conference" -> "The Australasian
    Finance and Banking Conference"; "7th Financial Economics Meeting (FEM-2026)"
    -> "Financial Economics Meeting"; "ICBFS 2026" -> "ICBFS".
    """
    if not name:
        return ""
    s = _EDITION_ORDINAL.sub(" ", name)
    s = _YEAR.sub(" ", s)
    # Tidy parentheticals left like "(FEM )" or "(CFP- )" -> "(FEM)"/"(CFP)";
    # drop any that ended up empty.
    s = _EMPTY_OR_TRAILING_PARENS.sub(
        lambda m: f"({m.group(1).strip()})" if m.group(1).strip() else " ", s
    )
    # Drop parenthetical abbreviations entirely: "... Policy (CFP)" -> "... Policy".
    s = _PAREN_ACRONYM.sub("", s)
    s = re.sub(r"\s+([,)])", r"\1", s)        # no space before , or )
    s = re.sub(r"\s{2,}", " ", s)              # collapse runs of whitespace
    return drop_slash_alternative(drop_annual(s.strip(" -–,|")))


# Short joining words kept lowercase in Title Case (unless first/last word).
_MINOR_WORDS = {
    "a", "an", "and", "as", "at", "but", "by", "for", "from", "in", "into",
    "nor", "of", "on", "onto", "or", "the", "to", "vs", "via", "with",
}
# Acronyms that contain vowels (so the "no vowels" heuristic below can't catch
# them) and must stay uppercase. All-consonant acronyms like GCFP/CFP/ICBFS are
# detected automatically.
_ACRONYMS = {
    "MIT", "FEM", "AI", "ABFER", "RAPS", "RCFS", "EUROFIDAI", "ESSEC", "GCFP",
    "CFP", "SFS", "ICBFS", "JFDS", "CUHK", "US", "USA", "UK", "EU", "UAE",
    "ESG", "CSR", "IPO", "SME", "IEEE", "ACM", "AAAI", "ACL", "EMNLP", "NAACL",
    "ICML", "ICLR", "CVPR", "ECCV", "ICCV", "KDD", "SIGIR", "WWW", "NBER",
    "AEA", "AFA", "WFA", "EFA", "FMA", "RFS", "FIRS",
}
# Acronyms with non-standard internal casing, keyed by their uppercase form.
_SPECIAL_CASE = {"NEURIPS": "NeurIPS", "PHD": "PhD", "ARXIV": "arXiv"}
_WORD_RE = re.compile(r"[A-Za-z0-9]+")


def _case_word(word: str, *, edge: bool) -> str:
    up = word.upper()
    if up in _SPECIAL_CASE:
        return _SPECIAL_CASE[up]
    if up in _ACRONYMS or any(ch.isdigit() for ch in word):
        return up
    if not edge and word.lower() in _MINOR_WORDS:
        return word.lower()
    # All-consonant tokens (no vowels, treating Y as a vowel) are acronyms.
    if len(word) >= 2 and word.isalpha() and not re.search(r"[AEIOUY]", up):
        return up
    return word[:1].upper() + word[1:].lower()


def titlecase_conference_name(name: str) -> str:
    """Title-case a conference name, keeping acronyms uppercase.

    "CHICAGO FED/UNIVERSITY OF CHICAGO CONFERENCE ON MUNICIPAL BOND MARKETS" ->
    "Chicago Fed/University of Chicago Conference on Municipal Bond Markets";
    "CLIMATE FINANCE & POLICY (CFP)" -> "Climate Finance & Policy (CFP)".
    Separators (spaces, hyphens, slashes, quotes, parentheses) are preserved.
    """
    if not name:
        return ""
    words = list(_WORD_RE.finditer(name))
    if not words:
        return name
    last = len(words) - 1
    out: list = []
    pos = 0
    for idx, m in enumerate(words):
        out.append(name[pos:m.start()])  # separator text, kept as-is
        out.append(_case_word(m.group(), edge=(idx == 0 or idx == last)))
        pos = m.end()
    out.append(name[pos:])
    return "".join(out)


# A literal escape sequence such as "\\u2013" that the model sometimes emits
# instead of the character itself (here an en dash).
_UNICODE_ESCAPE = re.compile(r"\\[uU]([0-9a-fA-F]{4})")


# The same glitch in a mangled form: a control character standing in for the
# backslash, e.g. "Montr<TAB>00e9al". Only Latin-1 code points (00A0-00FF, the
# accented Latin letters) are decoded this way, so ordinary digits after a stray
# tab are left alone.
_MANGLED_ESCAPE = re.compile(r"[\x00-\x1f](00[a-fA-F][0-9a-fA-F])")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _clean_text(value: Optional[str]) -> str:
    """Decode escape glitches in extracted text; '' if it is still garbled.

    The model sometimes emits an accented letter as an escape code ("\\u00e9")
    or a mangled one ("<TAB>00e9"); both are decoded. If control characters
    remain after that (e.g. "Z<CR>ich" for Zürich), the original letters are
    unrecoverable, so the field is treated as unknown rather than stored
    garbled, and an existing good value is never overwritten by it.
    """
    v = _UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), value or "")
    v = _MANGLED_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), v)
    if _CONTROL_CHARS.search(v):
        return ""
    return v.strip()


def standardize_conference_name(name: str) -> str:
    """Strip edition/year noise, then apply consistent Title Case.

    Literal escape sequences are decoded first, so "Studies\\u2013IASB" becomes
    "Studies–IASB" rather than "Studies\\U2013IASB".
    """
    name = _UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), name or "")
    name = _MANGLED_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), name)
    name = _CONTROL_CHARS.sub(" ", name)
    return titlecase_conference_name(clean_conference_name(name))


# ---------------------------------------------------------------------------
# Extraction schema (what the model returns)
# ---------------------------------------------------------------------------
class ExtractedConference(BaseModel):
    """Fields the model extracts from an unstructured source (email or web page).

    Every field except ``name`` is optional: real-world sources are often
    incomplete, and we'd rather store a partial record than drop it. Dates are
    returned as ISO-8601 strings (``YYYY-MM-DD``) so they sort and parse
    cleanly; ``None`` means "not stated in the source".
    """

    name: str = Field(description="Official name of the conference.")
    url: Optional[str] = Field(
        default=None,
        description=(
            "Official homepage / call-for-papers URL of the conference (the "
            "organizer's or host institution's own site), if any. Never a "
            "third-party conference listing or aggregator page."
        ),
    )
    submission_email: Optional[str] = Field(
        default=None,
        description=(
            "Email address for paper submission. Only set this when there is "
            "no submission website to point at."
        ),
    )
    location: Optional[str] = Field(
        default=None,
        description=(
            "Location, standardized as 'City, Country' for international "
            "conferences and 'City, State' (two-letter state) for US "
            "conferences. Use 'Online' for fully virtual events."
        ),
    )
    submission_deadline: Optional[str] = Field(
        default=None,
        description="Paper submission deadline as an ISO-8601 date (YYYY-MM-DD).",
    )
    start_date: Optional[str] = Field(
        default=None,
        description="Conference start date as an ISO-8601 date (YYYY-MM-DD).",
    )
    end_date: Optional[str] = Field(
        default=None,
        description="Conference end date as an ISO-8601 date (YYYY-MM-DD).",
    )


class ExtractedConferenceList(BaseModel):
    """Container the model fills in for one source document.

    A single email is often a newsletter/digest that lists *many* calls for
    papers, so extraction returns a list. An empty list means the document
    contained no academic conference (e.g. it was purely job postings or ads).
    """

    conferences: List[ExtractedConference] = Field(
        default_factory=list,
        description=(
            "Every distinct academic conference / call for papers found in the "
            "text. Empty if the text contains none."
        ),
    )


# ---------------------------------------------------------------------------
# Persisted record (a row in the CSV)
# ---------------------------------------------------------------------------
# Column order for the CSV. Kept as a module constant so the store and any
# consumer agree on the schema.
CSV_FIELDS = [
    "name",
    "contact",          # URL if present, else submission email
    "location",
    "submission_deadline",
    "status",           # Submission | Participation | Ended | Unknown
    "start_date",
    "end_date",
    "last_updated",     # ISO timestamp of last write
    "source",           # where this record was last sourced from
]


@dataclass
class Conference:
    """A persisted conference record."""

    name: str
    contact: str = ""
    location: str = ""
    submission_deadline: str = ""
    status: str = ""
    start_date: str = ""
    end_date: str = ""
    last_updated: str = ""
    source: str = ""

    def to_row(self) -> dict:
        return {k: (getattr(self, k) or "") for k in CSV_FIELDS}

    @classmethod
    def from_row(cls, row: dict) -> "Conference":
        return cls(**{k: (row.get(k) or "") for k in CSV_FIELDS})

    @classmethod
    def from_extracted(
        cls, extracted: ExtractedConference, source: str = ""
    ) -> "Conference":
        """Build a persisted record from an extraction result.

        The web-search source grounds its answers with Google Search, and the
        model sometimes returns the opaque Vertex grounding-redirect URL
        (``vertexaisearch.cloud.google.com/grounding-api-redirect/...``) instead
        of the real homepage. Those are useless as links, so they are dropped in
        favour of a submission email (or left blank).
        """
        contact = _clean_contact_url(extracted.url) or extracted.submission_email or ""
        return cls(
            name=standardize_conference_name(extracted.name.strip()),
            contact=contact.strip(),
            location=_clean_text(extracted.location),
            submission_deadline=_clean_date(extracted.submission_deadline),
            start_date=_clean_date(extracted.start_date),
            end_date=_clean_date(extracted.end_date),
            source=source,
        )
