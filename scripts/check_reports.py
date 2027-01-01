#!/usr/bin/env python3
"""Refuse a production release without its two passed reports of the live build (blueprints B20 step 9 and B26).

    python3 tools/workflows/scripts/check_reports.py --folder DIR --notes FILE

DIR holds page-checker-live.json and coverage-live.json as downloaded from release-<digest>; FILE holds the notes of
that release, which name each report by its SHA-256 (tools/cli/release_publish.py). deploy-prod.yml runs it before the
upload. A report that is missing, is not the one the notes name, or did not pass refuses the deploy.

A takedown-only release that is already live is deployed again to repair a half-finished deploy (B13). The release it
was made from is named in live.json by `takedown_from`, or else is `previous`: the same check is made against that one,
and --from is its tarball. --base-out gets that digest whenever a release passes as takedown-only.

Two releases are not asked for them (B26, B28). Each is known only with --live (releases/live.json) and --digest (the
release to deploy): the previous release put back, the digest live.json names as `previous` and does not list in
`taken_off`; and a takedown-only release, one that takedown_release.py check (beside this file) passes against the
release live.json names as live, given as --release and --from. What that check finds is not printed: it quotes file
contents, and the log of this run is public.

Exit 0; 1 a refusal; 2 a usage error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import List, Optional

# the report and the field that says it passed
REPORTS = (("page-checker-live.json", "passed"), ("coverage-live.json", "ok"))


def findings(folder: Path, notes: str) -> List[str]:
    found = []
    for name, key in REPORTS:
        path = folder / name
        if not path.is_file():
            found.append(f"{name}: the release holds no such report")
            continue
        data = path.read_bytes()
        mark = f"{name} sha256: "
        named = [line[len(mark):].strip() for line in notes.splitlines() if line.startswith(mark)]
        if named != [hashlib.sha256(data).hexdigest()]:
            found.append(f"{name}: not the report the release notes name")
            continue
        try:
            report = json.loads(data.decode("utf-8"))
        except ValueError:
            report = None
        if not isinstance(report, dict) or report.get(key) is not True:
            found.append(f"{name}: it did not pass")
    return found


def production_of(live: Path, env: str = "production") -> dict:
    """The production part of releases/live.json (in the QA mode of B13 the qa part), or nothing when it can't be
    read."""
    try:
        part = json.loads(live.read_text(encoding="utf-8")).get(env)
    except (OSError, ValueError, AttributeError):
        return {}
    return part if isinstance(part, dict) else {}


def put_back(production: dict, digest: str) -> bool:
    taken_off = [entry.get("digest") for entry in production.get("taken_off") or []]
    return production.get("previous") == digest and digest not in taken_off


def takedown_only(production: dict, digest: str, release: Path, source: Path) -> bool:
    """takedown_release.py check passes, on the very tarball of this digest. Anything else is a normal release."""
    live = production.get("digest")
    if not live:
        return False
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import takedown_release
        report = takedown_release.check(source, release, live=live)
    except Exception as exc:  # fail closed: a release the check can't read is not exempt
        print(f"takedown check: not made ({type(exc).__name__})")
        return False
    return report["ok"] is True and report["release"] == digest


def keep_base(path: Optional[str], digest: str) -> None:
    if path:
        Path(path).write_text(digest, encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    ap.add_argument("--folder", required=True)
    ap.add_argument("--notes", required=True)
    ap.add_argument("--live", help="releases/live.json")
    ap.add_argument("--digest", help="the release to deploy")
    ap.add_argument("--env", default="production", choices=["production", "qa"], help="the part of live.json to read")
    ap.add_argument("--release", help="its tarball")
    ap.add_argument("--from", dest="source", help="the tarball of the release live.json names as live")
    ap.add_argument("--base-out", help="gets the digest a takedown-only release was made from")
    args = ap.parse_args(argv)
    if args.live and args.digest:
        production = production_of(Path(args.live), args.env)
        if put_back(production, args.digest):
            print("no report is asked for: this is the previous release put back (B28)")
            return 0
        if args.release and args.source and takedown_only(production, args.digest, Path(args.release),
                                                          Path(args.source)):
            print("no report is asked for: this is a takedown-only release and takedown_release.py check passed (B28)")
            keep_base(args.base_out, production["digest"])
            return 0
        repaired = {}
        if production.get("digest") == args.digest:
            repaired = {"digest": (production.get("takedown_from") or {}).get(args.digest) or production.get("previous")}
        if args.release and args.source and takedown_only(repaired, args.digest, Path(args.release), Path(args.source)):
            print("no report is asked for: this is the live takedown-only release deployed again (B13, B28)")
            keep_base(args.base_out, repaired["digest"])
            return 0
    notes = Path(args.notes)
    if not notes.is_file():
        print("::error::the notes of the release were not read", file=sys.stderr)
        return 2
    found = findings(Path(args.folder), notes.read_text(encoding="utf-8"))
    for line in found:
        print(f"::error::{line}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
