"""Daily refresh: read CBCA's 8 listing pages, fetch the PDFs of new entries, merge into the Hugging Face table.

    python src/refresh.py --dry-run   # fetch and merge, write out/decisions.parquet, upload nothing
    python src/refresh.py             # uploads if HF_TOKEN is set and something was added

Rows are keyed by `id` (listing page + PDF URL + case number + date). A row CBCA drops from its listings is
kept: the table never shrinks. The run stops without uploading if a page fails to load, a page parses to
far fewer rows than the table already holds for it, a row can't be read at all, or more than
MAX_NEW PDFs would have to be fetched (rerun the full crawl for that).
"""
import json, os, sys
from datetime import date

import pandas as pd
import requests

sys.path.insert(0, os.path.dirname(__file__))
import build, cbca, crawl
from hf_retry import hf_retry

REPO = "abigailhaddad/cbca-decisions"
FILE = "data/decisions.parquet"
MAX_NEW = 300
# Rows whose last fetch failed ("HTTP n", "extract failed") are fetched again, this many per run.
MAX_RETRY = 50
# The run fails (after uploading what it got) when more than this many fetches in the run hit a transient
# failure: no answer, 403, 429 or 5xx. A 404 is a dead link, retried but not counted.
MAX_FETCH_FAILURES = 3
# Fail when the newest decision on the listings is older than this. Since 2007 CBCA's longest gap between
# decision dates is 38 days (checked 2026-12-05 on the 6,354 rows). On 2026-12-27 the newest had been 61 days
# old, and the limit was raised from 60 to 90: past that, it stopped posting or the listing froze.
STALE_DAYS = 90
OUT = build.OUT


def fetch_pages(session):
    pages = {}
    for page in cbca.PAGES:
        r = crawl.get(cbca.BASE + page + ".html", session)
        if r.status_code != 200:
            sys.exit(f"STOP: HTTP {r.status_code} on {page}; nothing uploaded")
        pages[page] = r.content.decode("utf-8", errors="replace")
    return pages


def merge(old, new):
    """Old rows keep their text; new ids are added; nothing is removed."""
    added = new[~new["id"].isin(set(old["id"]))]
    return pd.concat([old, added], ignore_index=True), added


def retry_urls(old, limit=MAX_RETRY):
    """decision_urls whose stored fetch failed (HTTP n, HTTP None, extract failed), at most `limit`."""
    st = old.text_status.fillna("")
    bad = old[(st.str.startswith("HTTP") | (st == "extract failed")) & old.decision_url.notna()]
    return list(bad.decision_url.drop_duplicates())[:limit]


def transient_failures(fetched):
    """How many of the fetches {url: (record, text)} got no answer, 403, 429 or 5xx."""
    n = 0
    for d, _ in fetched.values():
        st = d.get("status")
        if st is None or st in (403, 429) or st >= 500:
            n += 1
    return n


def stale_days(newest, today=None):
    return ((today or date.today()) - pd.Timestamp(newest).date()).days


def main():
    dry = "--dry-run" in sys.argv
    if not dry and not os.environ.get("HF_TOKEN"):
        sys.exit("STOP: HF_TOKEN is not set, so this run cannot upload. Add a repo secret HF_TOKEN with write access to "
                 f"{REPO} (Settings > Secrets and variables > Actions).")
    s = requests.Session()
    # --old PATH tests against a local copy instead of the Hugging Face file
    src = sys.argv[sys.argv.index("--old") + 1] if "--old" in sys.argv else f"https://huggingface.co/datasets/{REPO}/resolve/main/{FILE}"
    old = hf_retry(pd.read_parquet, src)
    pages = fetch_pages(s)
    live, rep = build.listing_frame(pages)

    unread = [p for p in rep["parse_problems"] if p["why"] == "unexpected cells"]
    if unread:
        sys.exit(f"STOP: {len(unread)} listing rows could not be read, e.g. {unread[0]}; nothing uploaded")

    # a listing page that suddenly parses to much less than we hold for it means the markup changed
    held = old.groupby(old.listing_page.map(cbca.family_url)).size()
    got = live.groupby(live.listing_page.map(cbca.family_url)).size()
    for lp, n in held.items():
        if got.get(lp, 0) < 0.9 * n:
            sys.exit(f"STOP: {lp} parsed to {got.get(lp, 0)} rows, table holds {n}; nothing uploaded")

    same = build.already_there(live.to_dict("records"), old.to_dict("records"))
    new = live[~live["id"].isin(set(old["id"])) & ~pd.Series(same, index=live.index)].copy()
    known_text = old[old.text_status.notna() & (old.text_status != "not fetched")].drop_duplicates("decision_url").set_index("decision_url")
    need = [u for u in new.decision_url.dropna().unique() if u not in known_text.index]
    print(f"live rows {len(live)}, held {len(old)}, new {len(new)}, PDFs to fetch {len(need)}")
    if len(need) > MAX_NEW:
        sys.exit(f"STOP: {len(need)} new PDFs (> {MAX_NEW}); run the full crawl instead. Nothing uploaded.")

    again = retry_urls(old)
    print(f"earlier failed fetches to retry: {len(again)}")
    fetched = {}
    for u in need + [u for u in again if u not in need]:
        fetched[u] = crawl.fetch_pdf(u, s)

    def lookup(u):
        if u in fetched:
            return fetched[u]
        k = known_text.loc[u]
        # reuse what the table already has for a PDF that is now listed on a second page
        return {"status": 200, "is_pdf": k.file_format == "pdf", "format": k.file_format, "pages": k.pdf_pages,
                "fetched_at": k.fetched_at,
                "extract_error": None if k.text_status in ("ok", "little or no text (likely scanned)") else "earlier"}, k.text

    if len(new):
        new = build.enrich(new, lookup)
    # rows whose earlier fetch failed take the new result
    redo = old.decision_url.isin(set(again))
    if redo.any():
        again_rows = build.enrich(old[redo].copy(), lookup)
        old = old.copy()
        old.loc[redo, build.ENRICHED] = again_rows[build.ENRICHED]
    fixed = int(sum(1 for u in again if fetched[u][0].get("status") == 200))
    merged, added = merge(old, new)
    home = crawl.get("https://www.cbca.gov/", s)
    unknown = cbca.unread_pages(home.content.decode("utf-8", errors="replace")) if home.status_code == 200 else None
    merged = build.finish(merged)
    if len(merged) < len(old):
        sys.exit("STOP: would shrink the table; nothing uploaded")

    os.makedirs(OUT, exist_ok=True)
    build.write(merged, f"{OUT}/decisions.parquet")
    failures = transient_failures(fetched)
    age = stale_days(merged.decision_date.max())
    summ = {"rows": len(merged), "added": len(added), "pdfs_fetched": len(fetched),
            "retried": len(again), "retried_now_ok": fixed,
            "fetch_failures": sum(1 for d, _ in fetched.values() if d.get("status") != 200),
            "transient_failures": failures, "newest_decision_age_days": age,
            "parse_problems": len(rep["parse_problems"]), "decision_date_max": merged.decision_date.max()}
    json.dump({**summ, "added_rows": added[["case_number", "decision_date", "party", "listing_page"]].to_dict("records"),
               "parse_problem_list": rep["parse_problems"]}, open(f"{OUT}/summary.json", "w"), indent=1, default=str)
    print(summ)

    if dry:
        print("dry run: nothing uploaded")
        return
    if not len(added) and not fixed:
        print("nothing new")
    else:
        from huggingface_hub import HfApi
        hf_retry(HfApi().upload_file, path_or_fileobj=f"{OUT}/decisions.parquet", path_in_repo=FILE, repo_id=REPO,
                 repo_type="dataset", commit_message=f"Refresh: +{len(added)} rows, {fixed} earlier failed fetches fixed")
    # Checked after the upload, so what was fetched is kept; the failing run is what alerts the owner.
    if failures > MAX_FETCH_FAILURES:
        sys.exit(f"FAILED: {failures} fetches got no answer, 403, 429 or 5xx (limit {MAX_FETCH_FAILURES}); "
                 "those rows are stored as HTTP errors and retried on the next run")
    if unknown is None:
        sys.exit(f"FAILED: HTTP {home.status_code} on the cbca.gov home page, so new listing pages weren't checked for")
    if unknown:
        sys.exit(f"FAILED: cbca.gov links decision pages that aren't read: {unknown}; add them to cbca.PAGES")
    if age > STALE_DAYS:
        sys.exit(f"FAILED: newest decision is {merged.decision_date.max()}, {age} days old (limit {STALE_DAYS}); "
                 "CBCA stopped posting or its listing is frozen")


if __name__ == "__main__":
    main()
