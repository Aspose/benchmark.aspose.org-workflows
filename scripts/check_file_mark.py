#!/usr/bin/env python3
"""Every file of a release that is not a page is served with noindex (Pilot.md Section 53, blueprint B28).

    python3 scripts/check_file_mark.py --site BUILT --base-url https://benchmark.aspose.org/ [--report-until DATE]

A file cannot hold the mark itself, so the delivery service sends it in the X-Robots-Tag header. This asks the address
of every file of BUILT that is not a page and refuses when one answers without noindex, or does not answer. The pages
are checked before the release is packed (check_hidden.py beside this file).

Pilot.md Section 63: the delivery service has no rule for the header yet. With --report-until, and before that date
in Karachi time, a file served without the mark is named in a warning and does not fail the run. From the date on it
fails again. A file that does not answer always fails. No date later than the signed one is taken.

Exit 0; 1 a finding; 2 a usage error.
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, List, Mapping, Optional

PAGES = (".html", ".htm")
UNMARKED = "served without noindex in X-Robots-Tag"
KARACHI = dt.timezone(dt.timedelta(hours=5))
LATEST_END = dt.date(2027, 1, 31)  # Pilot.md Section 63; a later date needs a new signed change


def end_date(text: str) -> dt.date:
    day = dt.date.fromisoformat(text)
    if day > LATEST_END:
        raise ValueError(text)
    return day


def served_headers(url: str) -> Mapping[str, str]:
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "benchmark-release-check"})
    with urllib.request.urlopen(request, timeout=60) as answer:
        # several X-Robots-Tag lines count together
        return {"x-robots-tag": ",".join(answer.headers.get_all("X-Robots-Tag") or [])}


def findings(site: Path, base_url: str, headers: Callable[[str], Mapping[str, str]] = served_headers) -> List[str]:
    site = Path(site)
    files = sorted(p.relative_to(site).as_posix() for p in site.rglob("*") if p.is_file())
    if not files:
        return [f"{site}: no file at all"]

    def one(rel: str) -> Optional[str]:
        url = base_url.rstrip("/") + "/" + urllib.parse.quote(rel)
        try:
            words = {w.strip().lower() for w in headers(url).get("x-robots-tag", "").split(",")}
        except OSError as exc:
            return f"{rel}: no answer ({exc})"
        return None if words & {"noindex", "none"} else f"{rel}: {UNMARKED}"

    with ThreadPoolExecutor(max_workers=4) as pool:
        return [f for f in pool.map(one, [r for r in files if not r.lower().endswith(PAGES)]) if f]


def main(argv: Optional[List[str]] = None, headers: Callable[[str], Mapping[str, str]] = served_headers,
         now: Optional[dt.datetime] = None) -> int:
    ap = argparse.ArgumentParser(description="Every file that is not a page is served with noindex.")
    ap.add_argument("--site", required=True)
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--report-until", type=end_date, metavar="YYYY-MM-DD",
                    help=f"before this day in Karachi, an unmarked file is only reported; at most {LATEST_END}")
    args = ap.parse_args(argv)
    found = findings(Path(args.site), args.base_url, headers)
    today = (now or dt.datetime.now(KARACHI)).astimezone(KARACHI).date()
    reported: List[str] = []
    if args.report_until and today < args.report_until:
        reported = [f for f in found if f.endswith(f": {UNMARKED}")]
        found = [f for f in found if f not in reported]
    for line in reported:
        print(f"::warning::{line}")
    if reported:
        print(f"check_file_mark: {len(reported)} file(s) served without noindex, allowed before "
              f"{args.report_until} (Pilot.md Section 63)")
    for line in found[:50]:
        print(f"::error::{line}")
    print(f"check_file_mark: {len(found)} finding(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
