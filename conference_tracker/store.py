"""CSV-backed storage for conference records.

The store is the source of truth for the website. It supports an idempotent
upsert keyed on a normalized conference name, merges new (non-empty) fields into
existing rows, and recomputes the derived ``status`` column on every write.
"""

from __future__ import annotations

import csv
import os
import re
import unicodedata
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from .models import CSV_FIELDS, Conference, drop_annual, drop_slash_alternative
from .status import compute_status


def normalize_name(name: str) -> str:
    """Key used for dedup: lowercased, punctuation stripped, whitespace collapsed.

    Also drops a trailing subtitle after a ``|`` separator and a leading "the",
    so "MIT GCFP Annual Conference | Theme" and "The MIT GCFP Annual Conference"
    both key to the same conference.

    Apostrophes (straight and curly) are deleted rather than turned into spaces,
    so "Hawai'i Accounting Research Conference" and "Hawaii Accounting Research
    Conference" normalize to the same key instead of "hawai i" vs "hawaii".

    The word "Annual" is ignored, so names from before it was dropped from
    stored names (and watchlist or tracked names that still carry it) match.
    """
    name = drop_slash_alternative(drop_annual(name.split("|", 1)[0]))
    name = name.lower()
    name = re.sub(r"['‘’ʻʼ`]", "", name)  # drop apostrophes (no space)
    name = re.sub(r"[^a-z0-9 ]+", " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    if name.startswith("the "):
        name = name[4:]
    return name


def normalize_contact(contact: str) -> str:
    """Key for matching the same conference by its URL or submission email.

    A conference's submission link / email is far more stable than its name, so
    it's a strong secondary dedup signal. Lowercase, drop scheme/`www.`/`mailto:`
    and any trailing slash so trivial variations still match.
    """
    c = (contact or "").strip().lower()
    if not c:
        return ""
    c = re.sub(r"^(https?://|mailto:)", "", c)
    c = re.sub(r"^www\.", "", c)
    return c.rstrip("/")


# Words that say what kind of event it is. Two names that both carry one but
# share none ("Annual Meeting" vs "Doctoral Seminar") are different events.
_EVENT_WORDS = {
    "conference", "meeting", "meetings", "symposium", "workshop", "seminar",
    "summit", "forum", "congress", "colloquium", "camp", "school",
}
# Event words that all name a society's or school's main event: "Meeting of
# the Financial Research Association" is the Financial Research Association
# Conference. A workshop, seminar or school is a different kind of event.
_MAIN_EVENT_WORDS = {
    "conference", "meeting", "meetings", "symposium", "summit", "forum",
    "congress", "colloquium",
}


def _event_kinds(events: set) -> set:
    return {"main" if e in _MAIN_EVENT_WORDS else e for e in events}
# Subject words, mapped to the field they name. Two names on different
# fields ("Real Estate" vs "Finance") are different events even when the
# rest of the name is shared.
_FIELD_WORDS = {
    "finance": "finance", "financial": "finance", "accounting": "accounting",
    "audit": "audit", "auditing": "audit", "economics": "economics",
    "economic": "economics", "banking": "banking", "tax": "tax",
    "taxation": "tax", "insurance": "insurance", "estate": "real estate",
    "marketing": "marketing",
}
# Words that carry no identity of their own in a conference name.
_FILLER_WORDS = {
    "annual", "the", "of", "at", "and", "for", "in", "on", "a", "an", "joint",
    "call", "papers",
}


def _name_tokens(name: str) -> Tuple[List[str], set]:
    """A name's distinctive words, in order, and its kind-of-event words."""
    tokens = normalize_name(name).split()
    # "IBEFA Annual Meeting at ASSA" is a session held at a host meeting, not
    # the host meeting itself, so only the part before "at" identifies it.
    if "at" in tokens[1:]:
        tokens = tokens[:tokens.index("at", 1)]
    events = {t for t in tokens if t in _EVENT_WORDS}
    core = [t for t in tokens
            if t not in _EVENT_WORDS and t not in _FILLER_WORDS and not t.isdigit()]
    return core, events


def _spells_acronym(short: List[str], long: List[str]) -> bool:
    """True if a word of one name is an acronym of consecutive words of the other.

    "FIRS" is "Financial Intermediation Research Society"; "GCFP" is "Golub
    Center for Finance and Policy" (joining words don't count).
    """
    initials = "".join(w[0] for w in long)
    return any(len(w) >= 3 and w not in long and w in initials for w in short)


def _names_conflict(a: str, b: str) -> bool:
    """True if two names are clearly different events: a different kind of
    event (a meeting vs a seminar) or a different field (finance vs real
    estate)."""
    words_a, events_a = _name_tokens(a)
    words_b, events_b = _name_tokens(b)
    if events_a and events_b and _event_kinds(events_a).isdisjoint(_event_kinds(events_b)):
        return True
    fields_a = {_FIELD_WORDS[t] for t in words_a if t in _FIELD_WORDS}
    fields_b = {_FIELD_WORDS[t] for t in words_b if t in _FIELD_WORDS}
    return bool(fields_a and fields_b and fields_a.isdisjoint(fields_b))


def _search_aliases(conf: Conference) -> List[str]:
    """The row's name, plus the watchlist name a web search used to find it."""
    names = [conf.name]
    if conf.source.startswith("search:"):
        names.append(conf.source[len("search:"):])
    return names


def same_event_via_search(a: Conference, b: Conference) -> bool:
    """True if one row's name matches the name the other row was searched by.

    An email may give "Experimental Research in Management Accounting: Summer
    School" while a search for "Experimental Research in Management
    Accounting" comes back as "Exrima Summer School". Rows whose own names
    conflict (ASU Sonoran Winter Real Estate vs Finance, both found by a
    search for "ASU Sonoran Winter Conference") never match this way.
    """
    if _names_conflict(a.name, b.name):
        return False
    return any(same_event_name(x, y)
               for x in _search_aliases(a) for y in _search_aliases(b)
               if (x, y) != (a.name, b.name))


def same_event_name(a: str, b: str) -> bool:
    """True if two names plausibly describe the same event.

    "Olin Finance Conference at WashU" and "Annual Olin Finance Conference at
    Washington University in St. Louis" match (most of the shorter name's
    distinctive words appear in the longer); "European Financial Management
    Association Annual Meeting" and "European Financial Management Merton H.
    Miller Doctoral Student Seminar" do not (a meeting is not a seminar), nor
    do "ASU Sonoran Winter Real Estate Conference" and "ASU Sonoran Winter
    Finance Conference" (different fields). A name written as an acronym
    matches its spelled-out form: "FIRS Conference" and "Financial
    Intermediation Research Society Conference". Names whose distinctive
    words are identical match whatever the event word ("Risk Theory Society
    Meeting" / "Risk Theory Society Seminar").
    """
    words_a, events_a = _name_tokens(a)
    words_b, events_b = _name_tokens(b)
    core_a, core_b = set(words_a), set(words_b)
    # Exactly the same distinctive words: only the event word differs, as in
    # "Risk Theory Society Meeting" and "Risk Theory Society Seminar".
    if core_a and core_a == core_b:
        return True
    if _names_conflict(a, b):
        return False
    if not core_a or not core_b:
        return False
    if len(core_a & core_b) / min(len(core_a), len(core_b)) >= 0.6:
        return True
    return _spells_acronym(words_a, words_b) or _spells_acronym(words_b, words_a)


def _city_key(location: str) -> str:
    """The city part of a location, lowercased and without accents."""
    city = (location or "").split(",")[0].strip().lower()
    return "".join(ch for ch in unicodedata.normalize("NFKD", city)
                   if not unicodedata.combining(ch))


def _is_web(contact: str) -> bool:
    return (contact or "").strip().lower().startswith(("http://", "https://"))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _contact_host(contact: str) -> str:
    """The web host of a link, or the domain of an email address."""
    c = (contact or "").strip().lower()
    if "@" in c and "://" not in c:
        host = c.rsplit("@", 1)[1]
    else:
        host = urlparse(c if "://" in c else "https://" + c).hostname or ""
    return host.removeprefix("www.")


class Exclusions:
    """Conferences that must never be listed, from excluded.txt.

    One entry per line ("#" starts a comment):
      ``Some Conference``             that name, anywhere
      ``Some Conference | Toronto``   that name, only in that city
      ``link: example.org``           anything whose link or email is on that site
    Names compare like duplicates do (normalize_name), so case, punctuation
    and "Annual" don't matter. The bot never writes this file.
    """

    def __init__(self, names: set, name_cities: set, hosts: set):
        self.names, self.name_cities, self.hosts = names, name_cities, hosts

    @classmethod
    def load(cls, path: str) -> "Exclusions":
        names, name_cities, hosts = set(), set(), set()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except FileNotFoundError:
            lines = []
        for line in lines:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            if line.lower().startswith("link:"):
                hosts.add(_contact_host(line[5:]))
            elif "|" in line:
                name, city = line.split("|", 1)
                name_cities.add((normalize_name(name), _city_key(city)))
            else:
                names.add(normalize_name(line))
        return cls(names, name_cities, hosts)

    def __contains__(self, conf: Conference) -> bool:
        key = normalize_name(conf.name)
        if key in self.names or (key, _city_key(conf.location)) in self.name_cities:
            return True
        host = _contact_host(conf.contact)
        return bool(host) and any(host == h or host.endswith("." + h) for h in self.hosts)


class CSVStore:
    def __init__(self, path: str):
        self.path = path
        self._exclusions: Optional[Exclusions] = None
        # Rows the last dedupe() dropped because excluded.txt lists them.
        self.excluded_removed = 0

    @property
    def exclusions(self) -> "Exclusions":
        if self._exclusions is None:
            self._exclusions = Exclusions.load(
                os.path.join(os.path.dirname(self.path) or ".", "excluded.txt"))
        return self._exclusions

    def load(self) -> List[Conference]:
        if not os.path.exists(self.path):
            return []
        with open(self.path, "r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            return [Conference.from_row(row) for row in reader]

    def save(self, conferences: Iterable[Conference]) -> None:
        # Recompute status for every record at write time so the dataset is
        # always current relative to today's date.
        rows = list(conferences)
        for conf in rows:
            # A conference with a start date but no end date is treated as a
            # single-day event, so its end date mirrors the start. This keeps
            # the published "End" column populated instead of blank.
            if conf.start_date and not (conf.end_date or "").strip():
                conf.end_date = conf.start_date
            conf.status = compute_status(
                conf.submission_deadline, conf.start_date, conf.end_date
            )
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
            writer.writeheader()
            for conf in rows:
                writer.writerow(conf.to_row())
        os.replace(tmp, self.path)

    @staticmethod
    def _merge(existing: Conference, incoming: Conference) -> bool:
        """Merge non-empty incoming fields into existing. Returns True if changed."""
        changed = False
        for fieldname in ("contact", "location", "submission_deadline",
                          "start_date", "end_date", "source"):
            new_val = (getattr(incoming, fieldname) or "").strip()
            if fieldname == "contact" and _is_web(existing.contact) and not _is_web(new_val):
                continue  # a web page is a better link than a bare email address
            if fieldname == "location" and "," in existing.location and "," not in new_val:
                # "Chapel Hill, NC" is better than a venue like "Rizzo
                # Conference Center at UNC" that a page sometimes gives instead.
                continue
            if new_val and new_val != getattr(existing, fieldname):
                setattr(existing, fieldname, new_val)
                changed = True
        # A better (longer) name spelling can replace a terse one, but only if
        # they normalize to the same key (guaranteed by the caller).
        if incoming.name and incoming.name != existing.name and len(
            incoming.name
        ) > len(existing.name):
            existing.name = incoming.name
            changed = True
        return changed

    # Two start dates this close together are treated as the same edition (a
    # date correction or a one-day shift), not two different years.
    SAME_EDITION_DAYS = 120

    @staticmethod
    def _days_apart(a: str, b: str) -> Optional[int]:
        try:
            da = datetime.strptime(a.strip(), "%Y-%m-%d")
            db = datetime.strptime(b.strip(), "%Y-%m-%d")
        except ValueError:
            return None
        return abs((da - db).days)

    def _pick_edition(
        self, candidates: List[Conference], incoming: Conference
    ) -> Optional[Conference]:
        """Choose which existing row (if any) is the same edition as ``incoming``.

        Rows for a recurring conference share a name and often a link, so a
        name/contact match alone is not enough: merging a new year into an old
        row would overwrite that past edition. Rules:

        - incoming has a start date: merge into the row with the closest start
          date within ``SAME_EDITION_DAYS``, else into a row with no start date
          yet; otherwise it is a new edition (no match).
        - incoming has no start date: it describes the current edition, so
          merge into the most recent one (latest start date).
        """
        if not candidates:
            return None
        start = (incoming.start_date or "").strip()
        if start:
            best, best_gap = None, None
            for c in candidates:
                gap = self._days_apart(start, c.start_date or "")
                if gap is not None and gap <= self.SAME_EDITION_DAYS and (
                    best_gap is None or gap < best_gap
                ):
                    best, best_gap = c, gap
            if best is not None:
                return best
            undated = [c for c in candidates if not (c.start_date or "").strip()]
            return undated[0] if undated else None
        return max(candidates, key=lambda c: (c.start_date or ""))

    def upsert(self, incoming: Iterable[Conference]) -> Tuple[int, int]:
        """Insert new conferences or merge into the matching edition.

        A row is a candidate when it shares the normalized name or the
        normalized contact link with the incoming record; ``_pick_edition``
        then decides whether it is the same edition or a new one.

        Returns ``(added, updated)`` counts.
        """
        existing = self.load()
        incoming = [c for c in incoming if c not in self.exclusions]
        by_name: Dict[str, List[Conference]] = {}
        by_contact: Dict[str, List[Conference]] = {}

        def register(c: Conference) -> None:
            k = normalize_name(c.name)
            if k and not any(x is c for x in by_name.setdefault(k, [])):
                by_name[k].append(c)
            ck = normalize_contact(c.contact)
            if ck and not any(x is c for x in by_contact.setdefault(ck, [])):
                by_contact[ck].append(c)

        for c in existing:
            register(c)

        added = 0
        updated = 0
        for conf in incoming:
            key = normalize_name(conf.name)
            if not key:
                continue
            # Match on the name, and also on the (more stable) submission URL /
            # email so the same conference under a slightly different name
            # still merges instead of duplicating.
            ckey = normalize_contact(conf.contact)
            candidates: List[Conference] = []
            for c in by_name.get(key, []) + (by_contact.get(ckey, []) if ckey else []):
                if not any(x is c for x in candidates):
                    candidates.append(c)
            match = self._pick_edition(candidates, conf)
            if match is not None:
                if self._merge(match, conf):
                    match.last_updated = _now()
                    updated += 1
                register(match)
            else:
                conf.last_updated = _now()
                existing.append(conf)
                register(conf)
                added += 1

        self.save(existing)
        return added, updated

    def refresh_status(self) -> int:
        """Recompute status for all rows (run daily). Returns rows changed."""
        rows = self.load()
        changed = 0
        for conf in rows:
            new_status = compute_status(
                conf.submission_deadline, conf.start_date, conf.end_date
            )
            if new_status != conf.status:
                changed += 1
        self.save(rows)  # save() recomputes status anyway
        return changed

    @staticmethod
    def _dedupe_key(conf: Conference) -> Tuple[str, str]:
        """Group key for collapsing rows: same conference AND same edition.

        Keyed on the normalized name plus the start date so a recurring
        conference keeps one row per edition (distinct dates stay distinct),
        but the *same* edition never appears twice even when the two rows carry
        different contact links (e.g. an archive import vs. the live pipeline).
        """
        return (normalize_name(conf.name), (conf.start_date or "").strip())

    @staticmethod
    def _prefer(a: Conference, b: Conference) -> Conference:
        """Pick which of two same-edition rows to keep as the primary.

        Prefer a live-pipeline row over a stale ``Book1.xlsx`` archive import,
        then a browsable http(s) link over a bare email, then the row with more
        fields filled in.
        """
        def rank(c: Conference) -> tuple:
            is_archive = 1 if c.source.startswith("import:Book1") else 0
            has_web = 0 if (c.contact or "").startswith("http") else 1
            filled = -sum(
                1
                for v in (c.contact, c.location, c.submission_deadline, c.end_date)
                if (v or "").strip()
            )
            return (is_archive, has_web, filled, -len(c.name or ""))

        return a if rank(a) <= rank(b) else b

    def _contact_key(self, conf: Conference) -> Optional[Tuple[str, str]]:
        """Secondary group key: same submission link AND same start date.

        Catches same-edition rows whose names are spelled differently (e.g.
        "UNC/Duke Corporate Finance" vs "UNC Duke Corporate Finance
        Conference") but which point at the same contact URL/email — the name
        key alone would miss those.
        """
        ck = normalize_contact(conf.contact)
        if not ck:
            return None
        return (ck, (conf.start_date or "").strip())

    def dedupe(self) -> int:
        """Collapse rows that are the same conference edition. Returns rows removed.

        Two rows are the same edition when they share a start date and either
        the same normalized name, the same contact link, or the same city and a
        near-identical name (``same_event_name``) — web searches often return a
        conference under a slightly different name and link than an existing
        row. The preferred row is kept and any fields it's missing are filled
        from the other. Order is preserved by emitting each group at the
        position of its first member.
        """
        rows = self.load()
        kept = [c for c in rows if c not in self.exclusions]
        self.excluded_removed = len(rows) - len(kept)
        rows = kept
        # Rows stored before "Annual" and " / <other name>" were dropped from
        # names get the new name.
        for conf in rows:
            conf.name = drop_slash_alternative(drop_annual(conf.name))
        by_name: Dict[Tuple[str, str], Conference] = {}
        by_contact: Dict[Tuple[str, str], Conference] = {}
        by_day_city: Dict[Tuple[str, str], List[Conference]] = {}
        result: List[Conference] = []
        removed = 0

        def day_city(c: Conference) -> Optional[Tuple[str, str]]:
            start, city = (c.start_date or "").strip(), _city_key(c.location)
            return (start, city) if start and city else None

        def register(primary: Conference, replaces: Optional[Conference] = None) -> None:
            by_name[self._dedupe_key(primary)] = primary
            ck = self._contact_key(primary)
            if ck is not None:
                by_contact[ck] = primary
            for lst in by_day_city.values():
                if replaces is not None and any(x is replaces for x in lst):
                    lst[:] = [primary if x is replaces else x for x in lst]
            key = day_city(primary)
            if key is not None:
                lst = by_day_city.setdefault(key, [])
                if not any(x is primary for x in lst):
                    lst.append(primary)

        for conf in rows:
            ck = self._contact_key(conf)
            primary = by_name.get(self._dedupe_key(conf))
            if primary is None and ck is not None:
                primary = by_contact.get(ck)
            if primary is None and day_city(conf) is not None:
                primary = next((c for c in by_day_city.get(day_city(conf), [])
                                if same_event_name(c.name, conf.name)
                                or same_event_via_search(c, conf)), None)
            if primary is None:
                result.append(conf)
                register(conf)
                continue
            # Same edition seen already: merge into the kept row.
            removed += 1
            winner = self._prefer(primary, conf)
            loser = conf if winner is primary else primary
            # Fill only fields the winner is missing, so we never clobber good data.
            for fieldname in ("contact", "location", "submission_deadline",
                              "start_date", "end_date", "source"):
                if not (getattr(winner, fieldname) or "").strip():
                    val = (getattr(loser, fieldname) or "").strip()
                    if val:
                        setattr(winner, fieldname, val)
            # Keep the web-search tag: it is how the search rotation knows the
            # watchlist name is covered; losing it would re-search the name
            # (and re-create this duplicate) a month later.
            if loser.source.startswith("search:") and not winner.source.startswith("search:"):
                winner.source = loser.source
            if winner is not primary:
                result[next(i for i, x in enumerate(result) if x is primary)] = winner
            # Register whatever keys the surviving row now answers to (its name
            # and contact may differ from the row that seeded the group).
            register(winner, replaces=primary if winner is not primary else None)
        self.save(result)
        return removed
