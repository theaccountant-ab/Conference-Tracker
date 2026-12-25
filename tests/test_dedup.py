import os
import tempfile

from conference_tracker.models import Conference, ExtractedConference
from conference_tracker.store import CSVStore, normalize_contact, normalize_name


def _store():
    fd, path = tempfile.mkstemp(suffix=".csv")
    os.close(fd)
    os.unlink(path)
    return CSVStore(path), path


def test_normalize_name_drops_the_and_subtitle():
    assert normalize_name("The Australasian Finance and Banking Conference") == (
        "australasian finance and banking conference"
    )
    assert normalize_name('MIT GCFP Annual Conference | "Theme"') == (
        "mit gcfp conference"
    )


def test_normalize_name_drops_apostrophes():
    # Straight and curly apostrophes are deleted (not turned into spaces), so
    # "Hawai'i ..." and "Hawaii ..." collapse to the same key.
    assert normalize_name("Hawai'i Accounting Research Conference") == (
        "hawaii accounting research conference"
    )
    assert normalize_name("Hawai‘i Accounting Research Conference") == (
        "hawaii accounting research conference"
    )


def test_dedupe_collapses_same_edition_different_link():
    store, path = _store()
    try:
        store.save(
            [
                Conference(
                    name="Hawaii Accounting Research Conference",
                    contact="https://manoa.hawaii.edu/harc/",
                    location="Hilo, HI",
                    start_date="2027-01-02",
                    end_date="2027-01-05",
                    source="email:x",
                ),
                Conference(
                    name="Hawai'i Accounting Research Conference",
                    contact="",
                    location="Honolulu, HI",
                    start_date="2027-01-02",
                    end_date="2027-01-05",
                    source="import:Book1.xlsx",
                ),
                # A different edition (different start date) must survive.
                Conference(
                    name="Hawaii Accounting Research Conference",
                    start_date="2028-01-02",
                    end_date="2028-01-05",
                    source="import:Book1.xlsx",
                ),
            ]
        )
        removed = store.dedupe()
        assert removed == 1
        rows = store.load()
        assert len(rows) == 2
        kept_2027 = [r for r in rows if r.start_date == "2027-01-02"][0]
        # The pipeline row (http link, non-archive source) is kept.
        assert kept_2027.contact == "https://manoa.hawaii.edu/harc/"
        assert kept_2027.source == "email:x"
    finally:
        os.path.exists(path) and os.unlink(path)


def test_dedupe_collapses_same_link_different_name():
    # Same edition (same start date + same contact link) under two different
    # name spellings must collapse, even though the names normalize differently.
    store, path = _store()
    try:
        store.save(
            [
                Conference(
                    name="UNC Duke Corporate Finance Conference",
                    contact="https://conferences.fuqua.duke.edu/corpfinance/",
                    location="Chapel Hill, North Carolina",
                    start_date="2027-04-02",
                    end_date="2027-04-03",
                    source="email:x",
                ),
                Conference(
                    name="UNC/Duke Corporate Finance",
                    contact="https://conferences.fuqua.duke.edu/corpfinance/",
                    location="Chapel Hill, NC",
                    start_date="2027-04-02",
                    end_date="2027-04-03",
                    source="url:https://conferences.fuqua.duke.edu/corpfinance/",
                ),
            ]
        )
        removed = store.dedupe()
        assert removed == 1
        assert len(store.load()) == 1
    finally:
        os.path.exists(path) and os.unlink(path)


def test_normalize_contact():
    assert normalize_contact("https://www.x.org/") == "x.org"
    assert normalize_contact("mailto:cfp@x.org") == "cfp@x.org"
    assert normalize_contact("HTTP://Y.ORG/sub/") == "y.org/sub"


def test_merges_on_contact_when_name_varies():
    store, path = _store()
    try:
        a = Conference.from_extracted(
            ExtractedConference(
                name="CLIMATE FINANCE & POLICY (CFP)",
                url="https://cfp2026.sciencesconf.org/submission/submit",
                submission_deadline="2026-07-31",
            )
        )
        added, _ = store.upsert([a])
        assert added == 1

        # Same conference, different name, same submission URL -> merge.
        b = Conference.from_extracted(
            ExtractedConference(
                name="Climate Finance & Policy",
                url="https://cfp2026.sciencesconf.org/submission/submit",
                location="Bari, Italy",
            )
        )
        added, updated = store.upsert([b])
        assert (added, updated) == (0, 1)
        rows = store.load()
        assert len(rows) == 1
        assert rows[0].location == "Bari, Italy"
    finally:
        os.path.exists(path) and os.unlink(path)


def test_distinct_conferences_stay_separate():
    store, path = _store()
    try:
        store.upsert(
            [
                Conference.from_extracted(
                    ExtractedConference(name="Conf A", url="https://a.org")
                ),
                Conference.from_extracted(
                    ExtractedConference(name="Conf B", url="https://b.org")
                ),
            ]
        )
        assert len(store.load()) == 2
    finally:
        os.path.exists(path) and os.unlink(path)


def test_from_extracted_rejects_non_date_values():
    # A model that leaks stray output into a date field must not have it stored.
    c = Conference.from_extracted(
        ExtractedConference(
            name="IBEFA Annual Meeting",
            start_date="2027-01-03",
            end_date="2027-01-05}]}``` </div> </body> </html>",
            submission_deadline="sometime in spring",
        )
    )
    assert c.start_date == "2027-01-03"
    assert c.end_date == ""
    assert c.submission_deadline == ""


def test_from_extracted_unwraps_outlook_safelinks():
    wrapped = (
        "https://nam02.safelinks.protection.outlook.com/?url=https%3A%2F%2F"
        "afajof.org%2Fconference-calendar%2F&data=05%7C02%7Cperson%40example.edu"
        "&reserved=0"
    )
    c = Conference.from_extracted(ExtractedConference(name="X Conf", url=wrapped))
    assert c.contact == "https://afajof.org/conference-calendar/"
    assert "example.edu" not in c.contact


def _wfa(start, end, dl="", loc="", contact="https://westernfinance.org/conference/"):
    return Conference(
        name="Western Finance Association Annual Meeting",
        contact=contact, location=loc, submission_deadline=dl,
        start_date=start, end_date=end, source="test",
    )


def test_upsert_new_year_is_a_new_row_not_an_overwrite():
    store, path = _store()
    try:
        store.save([_wfa("2020-06-19", "2020-06-22", "2019-11-18", "San Francisco, CA"),
                    _wfa("2026-06-21", "2026-06-24", "2025-11-18", "Denver, CO")])
        added, updated = store.upsert(
            [_wfa("2027-06-27", "2027-06-30", "2026-11-18", "Indian Wells, CA")]
        )
        assert (added, updated) == (1, 0)
        starts = sorted(r.start_date for r in store.load())
        assert starts == ["2020-06-19", "2026-06-21", "2027-06-27"]
        old = [r for r in store.load() if r.start_date == "2020-06-19"][0]
        assert old.location == "San Francisco, CA"  # past edition untouched
    finally:
        os.path.exists(path) and os.unlink(path)


def test_upsert_same_edition_merges_including_small_date_fix():
    store, path = _store()
    try:
        store.save([_wfa("2027-06-27", "2027-06-30", "", "Indian Wells, CA")])
        # Deadline arrives later, with a one-day date correction.
        added, updated = store.upsert([_wfa("2027-06-28", "2027-06-30", "2026-11-18")])
        assert (added, updated) == (0, 1)
        rows = store.load()
        assert len(rows) == 1
        assert rows[0].submission_deadline == "2026-11-18"
        assert rows[0].location == "Indian Wells, CA"
    finally:
        os.path.exists(path) and os.unlink(path)


def test_upsert_undated_update_goes_to_latest_edition():
    store, path = _store()
    try:
        store.save([_wfa("2020-06-19", "2020-06-22", "2019-11-18", "San Francisco, CA"),
                    _wfa("2027-06-27", "2027-06-30", "", "Indian Wells, CA")])
        store.upsert([_wfa("", "", "2026-11-18")])
        by_start = {r.start_date: r for r in store.load()}
        assert by_start["2027-06-27"].submission_deadline == "2026-11-18"
        assert by_start["2020-06-19"].submission_deadline == "2019-11-18"
    finally:
        os.path.exists(path) and os.unlink(path)


def test_bare_web_address_gets_https():
    c = Conference.from_extracted(ExtractedConference(name="X Conf", url="www.fma.org/Tampa"))
    assert c.contact == "https://www.fma.org/Tampa"
    e = Conference.from_extracted(ExtractedConference(name="Y Conf", url="cfp@x.org"))
    assert e.contact == "cfp@x.org"


def test_merge_keeps_web_link_over_email():
    store, path = _store()
    try:
        store.save([Conference(name="HKUST Accounting Research Symposium",
                               contact="https://acct.hkust.edu.hk/symposium",
                               location="Hong Kong", submission_deadline="2026-09-15",
                               start_date="2026-12-14", end_date="2026-12-15")])
        store.upsert([Conference(name="HKUST Accounting Research Symposium",
                                 contact="acconf@ust.hk", location="Hong Kong",
                                 submission_deadline="2026-09-15",
                                 start_date="2026-12-14", end_date="2026-12-15")])
        assert store.load()[0].contact == "https://acct.hkust.edu.hk/symposium"
    finally:
        os.path.exists(path) and os.unlink(path)


def test_same_event_name_matches_rewordings():
    from conference_tracker.store import same_event_name

    assert same_event_name("Olin Finance Conference at Washu",
                           "Annual Olin Finance Conference at Washington University in ST. Louis")
    assert same_event_name("Private Equity Research Consortium Symposium",
                           "Private Equity Research Consortium Chapel Hill Symposium")
    assert same_event_name("Tokenomics",
                           "Tokenomics: International Conference on Blockchain Economics")


def test_same_event_name_keeps_different_events_apart():
    from conference_tracker.store import same_event_name

    # Different kinds of event by the same organizer.
    assert not same_event_name("EFMA Annual Meeting", "EFMA Doctoral Seminar")
    # A society's session held at a host meeting is not the host meeting.
    assert not same_event_name("IBEFA Annual Meeting at ASSA", "ASSA Annual Meeting")
    # Same series, different field.
    assert not same_event_name("Asu Sonoran Winter Real Estate Conference",
                               "Asu Sonoran Winter Finance Conference")
    # An acronym is not the same event when the kind of event differs.
    assert not same_event_name("FIRS Conference",
                               "Financial Intermediation Research Society Doctoral Workshop")
    # Same school, different conference.
    assert not same_event_name("NYU Stern Corporate Governance Conference",
                               "NYU Stern Women in Finance Conference")


def test_dedupe_merges_reworded_name_same_city_and_day():
    store, path = _store()
    try:
        store.save(
            [
                Conference(
                    name="Olin Finance Conference at Washu",
                    contact="https://event.olin.washu.edu/washu-finance-conference-2026",
                    location="St. Louis, MO",
                    submission_deadline="2026-07-31",
                    start_date="2026-11-12",
                    end_date="2026-11-13",
                    source="search:Olin Finance Conference",
                ),
                Conference(
                    name="Annual Olin Finance Conference at Washington University in ST. Louis",
                    location="St. Louis, MO",
                    submission_deadline="2026-08-12",
                    start_date="2026-11-12",
                    end_date="2026-11-13",
                    source="email:x",
                ),
                # Same city and day but a different event: must survive.
                Conference(
                    name="St. Louis Fed Community Banking Research Conference",
                    location="St. Louis, MO",
                    start_date="2026-11-12",
                    end_date="2026-11-13",
                    source="email:y",
                ),
            ]
        )
        assert store.dedupe() == 1
        rows = store.load()
        assert len(rows) == 2
        olin = [r for r in rows if "Olin" in r.name][0]
        assert olin.contact.startswith("https://event.olin.washu.edu/")
        # The web-search tag survives so the rotation still sees the name as covered.
        assert olin.source == "search:Olin Finance Conference"
    finally:
        os.path.exists(path) and os.unlink(path)


def test_dedupe_drops_annual_from_stored_names_and_merges_on_it():
    store, path = _store()
    try:
        store.save(
            [
                Conference(name="Midwest Finance Association Annual Meeting",
                           location="Chicago, IL", start_date="2027-03-03",
                           source="email:x"),
                Conference(name="Midwest Finance Association Meeting",
                           contact="https://www.mfa-2027.com", location="Chicago, IL",
                           start_date="2027-03-03", source="search:MFA"),
            ]
        )
        assert store.dedupe() == 1
        rows = store.load()
        assert [r.name for r in rows] == ["Midwest Finance Association Meeting"]
        assert rows[0].contact == "https://www.mfa-2027.com"
    finally:
        os.path.exists(path) and os.unlink(path)


def test_same_event_name_matches_acronym_to_spelled_out_name():
    from conference_tracker.store import same_event_name

    assert same_event_name("FIRS Conference",
                           "Financial Intermediation Research Society Conference")
    assert same_event_name("MIT GCFP Conference",
                           "MIT Golub Center for Finance and Policy Conference: Financial Regulation")
    assert same_event_name(
        "CEAR-RSI Household Finance Workshop",
        "Center for the Economic Analysis of Risk - Retirement and Savings Institute "
        "Household Finance Workshop")


def test_dedupe_merges_acronym_listing_same_city_and_day():
    store, path = _store()
    try:
        store.save(
            [
                Conference(name="Financial Intermediation Research Society Conference",
                           contact="https://www.conftool.org/firs2027",
                           location="Glasgow, Scotland", submission_deadline="2026-11-18",
                           start_date="2027-06-03", end_date="2027-06-05", source="email:x"),
                Conference(name="FIRS Conference",
                           contact="https://firsociety.org/conference/2027-conference/",
                           location="Glasgow, UK", submission_deadline="2026-11-18",
                           start_date="2027-06-03", end_date="2027-06-05",
                           source="url:https://firsociety.org/conference/2027-conference/"),
            ]
        )
        assert store.dedupe() == 1
        assert len(store.load()) == 1
    finally:
        os.path.exists(path) and os.unlink(path)


def test_meeting_and_conference_are_the_same_kind_of_event():
    from conference_tracker.store import same_event_name

    assert same_event_name("Meeting of the Financial Research Association",
                           "Financial Research Association Conference")
    # A seminar, workshop or school is still a different event.
    assert not same_event_name("European Financial Management Association Meeting",
                               "European Financial Management Doctoral Seminar")


def test_update_keeps_city_over_a_venue_name():
    store, path = _store()
    try:
        store.save([Conference(name="UNC Duke Corporate Finance Conference",
                               location="Chapel Hill, NC", start_date="2027-04-02",
                               source="url:x")])
        incoming = Conference(name="UNC Duke Corporate Finance Conference",
                              location="Rizzo Conference Center at UNC",
                              start_date="2027-04-02", source="url:x")
        store.upsert([incoming])
        assert store.load()[0].location == "Chapel Hill, NC"
    finally:
        os.path.exists(path) and os.unlink(path)


def _store_with_exclusions(text):
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "excluded.txt"), "w", encoding="utf-8") as fh:
        fh.write(text)
    return CSVStore(os.path.join(d, "conferences.csv"))


def test_excluded_conferences_are_removed_and_never_added_back():
    store = _store_with_exclusions(
        "# comment\n"
        "Indiacom   # computing\n"
        "International Conference on Accounting and Finance | Toronto\n"
        "link: iserd.co\n"
        "link: mill.example\n")
    store.save([
        Conference(name="Indiacom", location="New Delhi, India", start_date="2027-04-07"),
        Conference(name="International Conference on Accounting and Finance",
                   location="Toronto, Canada", start_date="2027-01-28"),
        # Same name in another city is a different, real conference.
        Conference(name="International Conference on Accounting and Finance",
                   location="Danang, Vietnam", start_date="2027-07-10"),
        Conference(name="Behavioral Finance Summit", contact="team@mill.example",
                   location="Prague, Czech Republic", start_date="2027-06-10"),
        Conference(name="Global Finance Conference", contact="https://glofin.org/",
                   location="Mexico City, Mexico", start_date="2027-06-14"),
    ])
    store.dedupe()
    assert store.excluded_removed == 3
    assert sorted((r.name, r.location) for r in store.load()) == [
        ("Global Finance Conference", "Mexico City, Mexico"),
        ("International Conference on Accounting and Finance", "Danang, Vietnam"),
    ]
    added, _ = store.upsert([
        Conference(name="Indiacom", location="New Delhi, India", start_date="2028-04-07"),
        Conference(name="Accounting Summit", contact="https://www.iserd.co/x",
                   location="Paris, France", start_date="2028-01-01"),
    ])
    assert added == 0


def test_same_words_with_a_different_event_word_are_one_event():
    from conference_tracker.store import same_event_name

    assert same_event_name("Risk Theory Society Meeting", "Risk Theory Society Seminar")
    # Extra words still keep a doctoral seminar or workshop apart.
    assert not same_event_name("European Financial Management Association Meeting",
                               "European Financial Management Merton H. Miller Doctoral Student Seminar")
    assert not same_event_name("FIRS Conference",
                               "Financial Intermediation Research Society Doctoral Workshop")


def test_dedupe_matches_on_the_name_a_search_was_run_for():
    store, path = _store()
    try:
        store.save([
            Conference(name="Experimental Research in Management Accounting: Summer School",
                       contact="https://www.exrima.org/de/summerschool", location="Bochum, Germany",
                       submission_deadline="2027-03-15", start_date="2027-06-22", source="email:x"),
            Conference(name="Exrima Summer School", contact="https://www.exrima.org",
                       location="Bochum, Germany", submission_deadline="2027-03-15",
                       start_date="2027-06-22",
                       source="search:Experimental Research in Management Accounting"),
        ])
        assert store.dedupe() == 1
        assert len(store.load()) == 1
    finally:
        os.path.exists(path) and os.unlink(path)


def test_vague_search_name_does_not_merge_conflicting_conferences():
    store, path = _store()
    try:
        store.save([
            Conference(name="Asu Sonoran Winter Real Estate Conference", location="Scottsdale, AZ",
                       start_date="2027-02-04", source="search:Asu Sonoran Winter Conference"),
            Conference(name="Asu Sonoran Winter Finance Conference", location="Scottsdale, AZ",
                       start_date="2027-02-04", source="search:Asu Sonoran Winter Conference"),
        ])
        assert store.dedupe() == 0
        assert len(store.load()) == 2
    finally:
        os.path.exists(path) and os.unlink(path)
