#!/usr/bin/env python3
"""Releases that are taken off, in releases/live.json (blueprint B28).

    live_releases.py check --live live.json --digest D --published TIME --site DIR [--restores -]
    live_releases.py record --live live.json --before FILE [--smoke-passed] [--takedown-from D]
                            [--replaced D --replaced-since TIME --old DIR --new DIR --corrections DIR] [--wrong-claim]
    live_releases.py claim --corrections DIR --records "ID ID" --old DIR --new DIR
    live_releases.py on-qa --live live.json --digest D [--env qa]
    live_releases.py staged --live live.json --before FILE --digest D

`check` and `record` take --env qa for the QA mode of B13: they then read and write the `qa` part of live.json.
`on-qa` refuses a release production may not take (not the one live on QA, or recorded as failed there); in the QA
mode any release `staged` lists is taken too. `staged` runs after deploy-qa.yml recorded a success: it keeps the
lists of the `qa` part and adds the digest to `staged`.

`check` runs at the moment of the sync, on live.json as it is then. It refuses a release in `taken_off`, one
published before the newest `taken_off_at` (not the release that is live, which may be deployed again to repair a
half-finished deploy, B13) and one that holds an address in `removed` that --restores does not name. `--restores -`
reads the addresses from standard input: the runner's Git Bash rewrites an argument that starts with / into a local
path before this program sees it.

`record` runs when a production route has written the new live digest. The replaced release is to be taken off for a
rollback for a wrong claim, when a page of it is missing from the new release, or when a correction record was open
at any time since it went live. It goes into `taken_off` only with --smoke-passed; until then it waits in
`to_take_off`, so that it can still be rolled back to, and the next passed smoke test (a repair deploy included)
moves it, unless it is the live release again. `removed` is kept either way. --takedown-from keeps, in
`takedown_from`, the release a takedown-only one was made from, for its repair (B13). --before is live.json as it was
before the route wrote the new digest: nothing is lost.

`claim` refuses a rollback for a wrong claim (B28) when the file at the address a named correction record holds
(`route`) is the same in the release that is live and in the one to be put back.

Exit 0; 1 a refusal; 2 bad input. Standard library only; it reads no secret and no environment variable.
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
from pathlib import Path
from typing import List, Optional, Set

sys.path.insert(0, str(Path(__file__).resolve().parent))


def moment(text: str) -> datetime.datetime:
    found = datetime.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if found.tzinfo is None:
        raise ValueError(f"a time without its zone: {text!r}")
    return found


def load(path: str) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not an object")
    return data


def pages(site: str) -> Set[str]:
    """The addresses that show a page: a takedown leaves a redirect at a removed one."""
    from takedown_release import redirect_target

    root = Path(site)
    if not (root / "index.html").is_file():
        raise ValueError(f"{site} holds no index.html: it is not a release of the site")
    found = set()
    for path in root.rglob("index.html"):
        if redirect_target(path.read_bytes()) is None:
            folder = path.parent.relative_to(root).as_posix()
            found.add("/" if folder == "." else f"/{folder}/")
    return found


def refusals(production: dict, digest: str, published: str, held: Set[str], restores: Set[str]) -> List[str]:
    taken_off = production.get("taken_off") or []
    found = []
    if digest in [entry["digest"] for entry in taken_off]:
        found.append("this release is in taken_off: no route deploys it again")
    if taken_off and production.get("digest") != digest:
        newest = max(moment(entry["taken_off_at"]) for entry in taken_off)
        if not published.strip() or moment(published) < newest:
            found.append("this release was published before the newest takedown: build it again")
    for address in sorted(held & set(production.get("removed") or []) - restores):
        found.append(f"this release holds the removed address {address} and `restores` does not name it")
    return found


def open_since(folder: str, since: str) -> bool:
    """A correction record was open at some time since `since` (any open one when that time is not known)."""
    if not Path(folder).is_dir():
        raise ValueError(f"the correction records were not read: there is no folder {folder}")
    start = moment(since) if since.strip() else None
    for path in sorted(Path(folder).glob("*.json")):
        closed = load(str(path)).get("closed_utc")
        if not closed or start is None or moment(closed) >= start:
            return True
    return False


def not_on_qa(data: dict, digest: str, env: str = "production") -> List[str]:
    qa = data.get("qa") or {}
    if (qa.get("failed") or {}).get("digest") == digest:
        return [f"digest {digest} is recorded as a failed QA deploy"]
    if qa.get("digest") == digest or (env == "qa" and digest in (qa.get("staged") or [])):
        return []
    return [f"digest {digest} is not the digest currently live on QA (QA is at '{qa.get('digest') or ''}'): "
            "an un-staged digest is not deployed"]


KEPT = ("taken_off", "to_take_off", "removed", "takedown_from", "staged")


def staged(data: dict, before: dict, digest: str) -> None:
    now, earlier = data.setdefault("qa", {}), before.get("qa") or {}
    for key in KEPT:
        if earlier.get(key):
            now[key] = earlier[key]
    now["staged"] = list(dict.fromkeys((earlier.get("staged") or []) + [digest]))


def record(data: dict, before: dict, replaced: Optional[str], since: str, old: Set[str], new: Set[str],
           corrections: str, wrong_claim: bool, smoke_passed: bool, takedown_from: str, env: str = "production") -> None:
    """`replaced` is None when nothing was replaced (a repair, or the first deploy)."""
    now = data.setdefault(env, {})
    earlier = before.get(env) or {}
    if earlier.get("staged"):
        now["staged"] = earlier["staged"]
    live = now.get("digest")
    taken_off = list(earlier.get("taken_off") or [])
    waiting = list(earlier.get("to_take_off") or [])
    removed = set(earlier.get("removed") or [])
    if replaced:
        if wrong_claim or old - new or open_since(corrections, since):
            waiting.append(replaced)
        removed = (removed | (old - new)) - new
    listed = {entry["digest"] for entry in taken_off}
    waiting = [d for d in dict.fromkeys(waiting) if d != live and d not in listed]
    if smoke_passed:
        at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        taken_off += [{"digest": d, "taken_off_at": at} for d in waiting]
        waiting = []
    now["taken_off"] = taken_off
    now["removed"] = sorted(removed)
    now.pop("to_take_off", None)
    if waiting:
        now["to_take_off"] = waiting
    bases = dict(earlier.get("takedown_from") or {})
    if takedown_from:
        bases[live] = takedown_from
    if bases:
        now["takedown_from"] = bases


def page_file(site: str, route: str) -> Optional[bytes]:
    """The file a release holds at an address, or None."""
    parts = [p for p in route.split("/") if p]
    if not route.startswith("/") or "\\" in route or ".." in parts:
        raise ValueError(f"not an address of the site: {route!r}")
    path = Path(site).joinpath(*parts)
    if route.endswith("/"):
        path = path / "index.html"
    return path.read_bytes() if path.is_file() else None


def unchanged(corrections: str, records: List[str], old: str, new: str) -> List[str]:
    if not records:
        return ["a rollback for a wrong claim names its correction record in the input `correction` (B28)"]
    for folder in (old, new):
        pages(folder)  # each is a release of the site
    found = []
    for name in records:
        if not re.fullmatch(r"[0-9]{8}-[0-9]+", name):
            raise ValueError(f"not the id of a correction record: {name!r}")
        route = load(str(Path(corrections) / f"{name}.json"))["route"]
        if page_file(old, route) == page_file(new, route):
            found.append(f"the file at {route} (correction record {name}) is the same in both releases: "
                         "withdraw the page with a takedown-only release instead (B28)")
    return found


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Releases that are taken off (blueprint B28).")
    commands = ap.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check")
    for name in ("--live", "--digest", "--published", "--site"):
        check.add_argument(name, required=True)
    check.add_argument("--restores", default="")
    check.add_argument("--env", default="production", choices=["production", "qa"])
    write = commands.add_parser("record")
    for name in ("--live", "--before"):
        write.add_argument(name, required=True)
    for name in ("--replaced", "--old", "--new", "--corrections"):
        write.add_argument(name)
    write.add_argument("--replaced-since", default="")
    write.add_argument("--takedown-from", default="")
    write.add_argument("--wrong-claim", action="store_true")
    write.add_argument("--smoke-passed", action="store_true")
    write.add_argument("--env", default="production", choices=["production", "qa"])
    on_qa = commands.add_parser("on-qa")
    for name in ("--live", "--digest"):
        on_qa.add_argument(name, required=True)
    on_qa.add_argument("--env", default="production", choices=["production", "qa"])
    keep = commands.add_parser("staged")
    for name in ("--live", "--before", "--digest"):
        keep.add_argument(name, required=True)
    named = commands.add_parser("claim")
    for name in ("--corrections", "--records", "--old", "--new"):
        named.add_argument(name, required=True)
    args = ap.parse_args(argv)
    try:
        if args.command == "check":
            restores = sys.stdin.read() if args.restores == "-" else args.restores
            found = refusals(load(args.live).get(args.env) or {}, args.digest, args.published,
                             pages(args.site), set(restores.split()))
        elif args.command == "on-qa":
            found = not_on_qa(load(args.live), args.digest, args.env)
        elif args.command == "staged":
            data = load(args.live)
            staged(data, load(args.before), args.digest)
            Path(args.live).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
            found = []
        elif args.command == "claim":
            found = unchanged(args.corrections, args.records.split(), args.old, args.new)
        else:
            replaced = args.replaced or None
            if replaced and not (args.old and args.new and args.corrections):
                raise ValueError("--replaced needs --old, --new and --corrections")
            data = load(args.live)
            record(data, load(args.before), replaced, args.replaced_since,
                   pages(args.old) if replaced else set(), pages(args.new) if replaced else set(),
                   args.corrections, args.wrong_claim, args.smoke_passed, args.takedown_from, args.env)
            Path(args.live).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
            found = []
        for line in found:
            print(f"::error::{line}")
        return 1 if found else 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"::error::live_releases {args.command}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
