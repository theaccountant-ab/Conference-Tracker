"""Command-line interface for the conference tracker.

Commands:
    update-email       Scan the configured mailbox and upsert any conferences found.
    update-urls FILE   Fetch each URL in FILE and upsert any conferences found.
    update-search FILE Web-search each conference name in FILE and upsert results.
    refresh-status     Recompute the Submission/Participation/Ended status column.
    list               Print the current dataset to the terminal.
"""

from __future__ import annotations

import argparse
import sys
from typing import List

from .config import Config, load_config
from .models import Conference
from .sources.base import Source
from .store import CSVStore


# The Gemini API version the calls are written for. google-genai 3.0 switched
# its default to "v1", which rejects system instructions ("Developer
# instruction is not enabled for api version v1"), so every extraction failed
# until this was pinned.
GEMINI_API_VERSION = "v1beta"


def _client(config: Config):
    from google import genai
    from google.genai import types

    http_options = types.HttpOptions(api_version=GEMINI_API_VERSION)
    if not config.gemini_api_key:
        # The SDK also reads GEMINI_API_KEY / GOOGLE_API_KEY from the environment.
        return genai.Client(http_options=http_options)
    return genai.Client(api_key=config.gemini_api_key, http_options=http_options)


# Longest plausible gap between a submission deadline and the conference start.
MAX_DEADLINE_LEAD_DAYS = 400


def deadline_fits_dates(deadline: str, start: str) -> bool:
    """True unless the deadline is after the start date or implausibly early.

    Records without a start date can't be checked and are accepted.
    """
    from datetime import date

    if not (start or "").strip():
        return True
    try:
        lead = (date.fromisoformat(start.strip()) - date.fromisoformat(deadline.strip())).days
    except ValueError:
        return False
    return 0 <= lead <= MAX_DEADLINE_LEAD_DAYS


def run_source(config: Config, source: Source) -> int:
    """Extract conferences from a source and upsert them into the CSV store.

    Returns a process exit code (0 on success).
    """
    from google.genai import errors

    from .extractor import extract_conferences

    client = _client(config)
    store = CSVStore(config.csv_path)

    from . import usage
    from .sources.search_source import (
        call_with_retry,
        describe_quota_error,
        is_billing_error,
        is_quota_error,
    )

    usage.reset()
    billing_error = False

    found: List[Conference] = []
    n_docs = 0
    n_failed = 0
    skipped = 0
    for doc in source.iter_documents():
        n_docs += 1
        try:
            # A single document (especially a newsletter) can hold many.
            extracted = call_with_retry(
                lambda: extract_conferences(client, config.model, doc.text), doc.origin)
        except errors.APIError as exc:
            # Leave the document unprocessed (e.g. email stays unread) so the
            # next run retries it instead of silently dropping it.
            if is_billing_error(exc):
                print(f"  ! Gemini credits are used up while extracting {doc.origin}: "
                      f"{exc}; stopping this run.")
                billing_error = True
                break
            if is_quota_error(exc):
                print(f"  ! quota exhausted while extracting {doc.origin}: "
                      f"{describe_quota_error(exc)}; stopping this run.")
                break
            print(f"  ! extraction failed for {doc.origin}: {exc}")
            n_failed += 1
            continue
        # Processed successfully — let the source finalize (mark email read).
        if doc.on_success is not None:
            doc.on_success()
        if not extracted:
            print(f"  - {doc.origin}: no conference found")
            continue
        for item in extracted:
            conf = Conference.from_extracted(item, source=doc.origin)
            # Only keep records the site can actually use: every listed
            # conference must have a location and a submission deadline.
            if not conf.location.strip() or not conf.submission_deadline.strip():
                print(f"  - {doc.origin}: {conf.name} (skipped: no location/deadline)")
                skipped += 1
                continue
            # A deadline after the conference starts, or long before it, means
            # the extraction mixed up editions (e.g. next year's deadline with
            # this year's dates); such a record would show as an open call for
            # papers when it isn't.
            if not deadline_fits_dates(conf.submission_deadline, conf.start_date):
                print(f"  - {doc.origin}: {conf.name} (skipped: deadline "
                      f"{conf.submission_deadline} does not fit start {conf.start_date})")
                skipped += 1
                continue
            print(f"  + {doc.origin}: {conf.name}")
            found.append(conf)

    added, updated = store.upsert(found)
    print(
        f"\nProcessed {n_docs} document(s): "
        f"{added} added, {updated} updated, {len(found)} conference(s) extracted, "
        f"{skipped} skipped for missing location/deadline."
    )
    print(usage.summary())
    # Unlike a daily limit, used-up credits don't clear by themselves; fail
    # the run so GitHub emails the repository owner to top up in AI Studio.
    if billing_error or getattr(source, "billing_error", False):
        print("\n! The Gemini API's prepaid credits are used up; top up on the "
              "AI Studio billing page.")
        return 1
    # Every Gemini call failing (not merely running out of quota) means
    # something is broken, like the API change that silently stopped every
    # run for six days. Exit non-zero so the workflow run fails and GitHub
    # emails the repository owner.
    source_failed = len(getattr(source, "failed", []))
    attempted = n_docs + source_failed
    if attempted and n_failed + source_failed == attempted:
        print(f"\n! All {attempted} Gemini call(s) in this run failed; "
              "see the errors above.")
        return 1
    return 0


def cmd_update_email(config: Config, args: argparse.Namespace) -> int:
    from .sources.email_source import EmailSource

    print(f"Scanning mailbox {config.mailbox.host} / {config.mailbox.folder} ...")
    return run_source(config, EmailSource(config.mailbox))


def cmd_update_urls(config: Config, args: argparse.Namespace) -> int:
    from .sources.webpage_source import WebpageSource, read_url_list

    urls = read_url_list(args.file)
    print(f"Fetching {len(urls)} URL(s) ...")
    return run_source(config, WebpageSource(urls))


def cmd_update_search(config: Config, args: argparse.Namespace) -> int:
    from .sources.search_source import SearchSource, read_name_list

    import os
    from datetime import date

    from .sources.search_source import load_search_state, save_search_state

    names = read_name_list(args.file)
    print(f"Web-searching {len(names)} conference name(s) ...")
    client = _client(config)
    source = SearchSource(client, config.model, names)
    rc = run_source(config, source)

    # Record which names were fully searched today so the next run rotates on
    # to names that haven't been looked at recently.
    state_path = os.path.join(os.path.dirname(config.csv_path) or ".", "search_state.csv")
    state = load_search_state(state_path)
    today = date.today().isoformat()
    for name in source.searched:
        state[name] = today
    save_search_state(state_path, state)
    print(f"Recorded {len(source.searched)} searched name(s) in {state_path}.")
    return rc


def cmd_update_tally(config: Config, args: argparse.Namespace) -> int:
    from .sources.tally_source import TallyEmailSource

    print(f"Scanning mailbox for Tally submissions ...")
    return run_source(config, TallyEmailSource(config.mailbox))


def cmd_update_tracked(config: Config, args: argparse.Namespace) -> int:
    import os
    from .sources.tracked_source import TrackedURLSource

    tracked_path = os.path.join(os.path.dirname(config.csv_path), "tracked_urls.csv")
    print(f"Checking tracked conference URLs ({tracked_path}) ...")
    source = TrackedURLSource(
        tracked_path=tracked_path,
        conferences_path=config.csv_path,
    )
    return run_source(config, source)


def cmd_refresh_status(config: Config, args: argparse.Namespace) -> int:
    store = CSVStore(config.csv_path)
    changed = store.refresh_status()
    print(f"Refreshed status for {config.csv_path}: {changed} row(s) changed.")
    return 0


def cmd_dedupe(config: Config, args: argparse.Namespace) -> int:
    store = CSVStore(config.csv_path)
    removed = store.dedupe()
    print(f"Deduped {config.csv_path}: {removed} duplicate row(s) removed, "
          f"{store.excluded_removed} excluded row(s) removed.")
    return 0


def cmd_build_site(config: Config, args: argparse.Namespace) -> int:
    import os

    from .site import render_html

    store = CSVStore(config.csv_path)
    rows = store.load()
    html = render_html(rows, ga_measurement_id=config.ga_measurement_id)
    out = args.output
    parent = os.path.dirname(out)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(html)
    from .status import PARTICIPATION, SUBMISSION

    n_sub = sum(1 for c in rows if c.status == SUBMISSION)
    n_part = sum(1 for c in rows if c.status == PARTICIPATION)
    print(
        f"Wrote {out} ({n_sub} open call(s) for papers + {n_part} upcoming with "
        f"submissions closed, of {len(rows)} on file)."
    )
    return 0


def cmd_list(config: Config, args: argparse.Namespace) -> int:
    store = CSVStore(config.csv_path)
    rows = store.load()
    if not rows:
        print("(no conferences yet)")
        return 0
    for conf in rows:
        print(
            f"[{conf.status or '?':<13}] {conf.name}\n"
            f"    {conf.location or '—'} | deadline: {conf.submission_deadline or '—'} "
            f"| {conf.start_date or '—'} → {conf.end_date or '—'}\n"
            f"    {conf.contact or '—'}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="conference-tracker",
        description="Automatically pull and maintain conference listings.",
    )
    parser.add_argument(
        "-c", "--config", default=None, help="Path to a YAML config file."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("update-email", help="Scan the mailbox for new conferences.")
    sub.add_parser("update-tally", help="Process Tally form-submission emails.")
    sub.add_parser("update-tracked", help="Fetch tracked conference homepages.")

    p_urls = sub.add_parser("update-urls", help="Fetch a list of conference URLs.")
    p_urls.add_argument("file", help="Text file with one URL per line.")

    p_search = sub.add_parser(
        "update-search", help="Web-search a list of conference names."
    )
    p_search.add_argument("file", help="Text file with one conference name per line.")

    sub.add_parser("refresh-status", help="Recompute the status column.")
    sub.add_parser("dedupe", help="Collapse duplicate rows for the same edition.")

    p_site = sub.add_parser("build-site", help="Render the HTML page for the website.")
    p_site.add_argument(
        "output", nargs="?", default="docs/index.html",
        help="Output HTML path (default: docs/index.html).",
    )

    sub.add_parser("list", help="Print the current dataset.")
    return parser


def main(argv: List[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_config(args.config)

    handlers = {
        "update-email": cmd_update_email,
        "update-tally": cmd_update_tally,
        "update-tracked": cmd_update_tracked,
        "build-site": cmd_build_site,
        "update-urls": cmd_update_urls,
        "update-search": cmd_update_search,
        "refresh-status": cmd_refresh_status,
        "dedupe": cmd_dedupe,
        "list": cmd_list,
    }
    handler = handlers[args.command]
    return handler(config, args)


if __name__ == "__main__":
    sys.exit(main())
