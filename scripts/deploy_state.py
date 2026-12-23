#!/usr/bin/env python3
"""Post-deploy smoke test and releases/live.json records for the deploy workflows.

Standard library only. It reads no secret and no environment variable.

  smoke           check the home page and three pages that the release contains
  record-success  write the newly live digest
  record-failure  write a failed deploy that was not restored; `digest` is not changed
"""
import argparse
import datetime
import json
import os
import subprocess
import sys
import urllib.parse

PAGES_BESIDE_HOME = 3


def release_files(site_dir):
    found = []
    for root, _dirs, names in os.walk(site_dir):
        for name in names:
            found.append(os.path.relpath(os.path.join(root, name), site_dir).replace(os.sep, "/"))
    return found


def choose_paths(files):
    """Return (URL paths to check, notes). The same file list always gives the same paths.

    Pages are the directories that hold an index.html: shallowest first, then
    by name. "/" is always checked, so a release without a home page fails.
    """
    pages = sorted(
        (f[: -len("index.html")] for f in files if f.endswith("/index.html")),
        key=lambda d: (d.count("/"), d),
    )
    chosen = pages[:PAGES_BESIDE_HOME]
    paths = ["/"] + ["/" + urllib.parse.quote(d) for d in chosen]
    notes = []
    if len(chosen) < PAGES_BESIDE_HOME:
        notes.append(
            "the release has only %d page(s) beside the home page; checking all of them" % len(chosen)
        )
    if "sitemap.xml" in files:
        paths.append("/sitemap.xml")
    else:
        notes.append("the release has no sitemap.xml; not checked")
    return paths, notes


def fetch(url):
    """Return (HTTP status, body size). A connection error is ("000", 0), not a crash."""
    result = subprocess.run(
        ["curl", "-s", "--max-time", "30", "-o", os.devnull, "-w", "%{http_code} %{size_download}", url],
        capture_output=True,
        text=True,
    )
    parts = result.stdout.split()
    if result.returncode != 0 or len(parts) != 2:
        return "000", 0
    return parts[0], int(float(parts[1]))


def smoke(site_dir, base_url):
    files = release_files(site_dir)
    failed = False
    if "index.html" not in files:
        print("the release has no home page (index.html)")
        failed = True
    paths, notes = choose_paths(files)
    for note in notes:
        print(note)
    for path in paths:
        code, size = fetch(base_url.rstrip("/") + path)
        print("GET %s -> HTTP %s, %d bytes" % (path, code, size))
        if code != "200" or size == 0:
            failed = True
    return 1 if failed else 0


def empty_entry():
    return {"digest": None, "previous": None, "deployed_at": None, "run_url": None}


def load(path):
    data = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        if text.strip():
            data = json.loads(text)
    for env in ("qa", "production"):
        data.setdefault(env, empty_entry())
    return data


def save(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def record_success(path, env, digest, previous, run_url):
    data = load(path)
    data[env] = {"digest": digest, "previous": previous or None, "deployed_at": now(), "run_url": run_url}
    save(path, data)


def record_failure(path, env, digest, run_url):
    """Add `failed` to the environment's entry and leave the rest as it was.

    `digest` stays the last good one (null before the first), so a failed
    digest is never a rollback target and never passes the production guard.
    """
    data = load(path)
    data[env]["failed"] = {
        "digest": digest,
        "failed_at": now(),
        "run_url": run_url,
        "bucket": "not restored: it may hold all or part of this digest",
    }
    save(path, data)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("smoke")
    check.add_argument("--site", required=True)
    check.add_argument("--base-url", required=True)
    for name in ("record-success", "record-failure"):
        record = commands.add_parser(name)
        record.add_argument("--file", default="releases/live.json")
        record.add_argument("--env", required=True, choices=["qa", "production"])
        record.add_argument("--digest", required=True)
        record.add_argument("--run-url", required=True)
        if name == "record-success":
            record.add_argument("--previous", default="")
    args = parser.parse_args(argv)
    if args.command == "smoke":
        return smoke(args.site, args.base_url)
    if args.command == "record-success":
        record_success(args.file, args.env, args.digest, args.previous, args.run_url)
    else:
        record_failure(args.file, args.env, args.digest, args.run_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
