#!/usr/bin/env python3
"""Refuse a live build that a search engine may list (Pilot.md Section 53, blueprint B28).

    python3 tools/workflows/scripts/check_hidden.py --site BUILT

Until a legal review covers the release, every page of a live release says noindex, no sitemap is published and
robots.txt blocks nothing, so that a search engine reads the mark. No record of a legal review exists yet, so no switch
turns this off. local_release.py runs it on a live build and deploy-prod.yml on the release it is about to upload, so
that a release built before the mark is refused too. The files that are not pages get the mark from the delivery
service; deploy-prod.yml checks that with check_file_mark.py beside this file.

Exit 0; 1 a finding; 2 a usage error.
"""
from __future__ import annotations

import argparse
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Optional

PAGES = (".html", ".htm")
SITEMAP_ROOT = re.compile(r"<(?:\w+:)?(?:urlset|sitemapindex)[\s/>]")


class _Robots(HTMLParser):
    marked = False
    unread = 0  # inside <template> or <noscript>, where a search engine need not read a mark

    def handle_endtag(self, tag):
        if tag in ("template", "noscript"):
            self.unread = max(0, self.unread - 1)

    def handle_starttag(self, tag, attrs):
        if tag in ("template", "noscript"):
            self.unread += 1
        if self.unread:
            return
        a = {k: (v or "") for k, v in attrs}
        if tag == "meta" and a.get("name", "").strip().lower() == "robots":
            words = {w.strip().lower() for w in a.get("content", "").split(",")}
            self.marked = self.marked or bool(words & {"noindex", "none"})


def marked(text: str) -> bool:
    parser = _Robots()
    parser.feed(text)
    parser.close()
    return parser.marked


def findings(site: Path) -> List[str]:
    site = Path(site)
    found, pages = [], 0
    for path in sorted(p for p in site.rglob("*") if p.is_file()):
        rel, name = path.relative_to(site).as_posix(), path.name.lower()
        if (name.startswith("sitemap") and ".xml" in name) or (
                path.suffix.lower() == ".xml" and SITEMAP_ROOT.search(path.read_text(encoding="utf-8", errors="replace"))):
            found.append(f"{rel}: a sitemap is published")
        elif path.suffix.lower() in PAGES:
            pages += 1
            if not marked(path.read_text(encoding="utf-8", errors="replace")):
                found.append(f"{rel}: the page does not say noindex")
        elif rel == "robots.txt":
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                key, _, value = line.split("#")[0].partition(":")
                if key.strip().lower() == "disallow" and value.strip():
                    found.append(f"{rel}: it blocks {value.strip()}, so a search engine cannot read the mark")
                    break
                if key.strip().lower() == "sitemap":
                    found.append(f"{rel}: it names a sitemap")
                    break
    if not pages:
        found.append(f"{site}: no page at all")
    return found


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Refuse a live build that a search engine may list.")
    ap.add_argument("--site", required=True)
    found = findings(Path(ap.parse_args(argv).site))
    for line in found[:50]:
        print(f"FAIL {line}")
    print(f"check_hidden: {len(found)} finding(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
