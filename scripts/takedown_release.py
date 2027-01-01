#!/usr/bin/env python3
"""Takedown-only releases (blueprint B28, PT-E13-P04).

    takedown_release.py build --from <live tarball> --remove <address> [--remove <address>] --out <tarball>
    takedown_release.py check --from <live tarball> --release <tarball> [--json report.json]
                              [--live-digest <sha256>] [--root <repository>]

`build` makes the release from the one that is live, not from a commit. The only differences it makes:
the removed pages become a redirect to the nearest page above that stays; the files of the removed pages go
(those under their addresses and those they use), except one that a page which stays uses, and except the
site's own shared files (SHARED); links to a removed address go (in a `nav` with their list item, a `link` of the head whole,
everywhere else the words stay); the sitemap and the theme's search file lose their entries, and a file
named by its hash takes its new name. `check` makes the same release again from the live one and the
removed addresses it reads in the given release, and fails at the first file that is not byte for byte
that. Every file that stays is read, of any type: a use is any string in it that, read as an address, is that file,
whatever the syntax around it. A page, an SVG and a style sheet are read from where they stand; any other file
(.json, .js, .webmanifest, .md, .htm ...) also from the folder of every page that stays, as a page may be what
reads it. In doubt the file is kept. An address a script puts together is not seen, so the site's pages write none
(tests/site/test_takedown_built_site.py). The one exception: the rows of a list of evidence files
(evidence/files.json and evidence/timed/files.json) are no uses, so a list keeps no file, and it loses the rows of the files that go. The files of a removed page that stay are listed as `kept_files`: they
are still public. It also fails when `--from` is not the live release: the digest of --live-digest (what the
`live.json` of the deploy repository names) or, without it, of the newest live release record.

Refused rather than guessed: a release with packed search (B31 step 2; its builder is PT-E17's and does
not exist yet), a file that names a removed address and cannot be read entry by entry, an alias page
that leads to a removed address, and a remaining page with a link that leads nowhere.

Nothing is deployed, fetched or unpacked to disk. A tarball is .tar, or .tar.zst with a zstd decoder:
Python's, the `zstandard` package, the `zstd` program or the bsdtar of Windows.

Exit codes: 0 ok, 1 `check` refused the release, 2 bad input or a release that cannot be made.
"""
from __future__ import annotations

import argparse
import base64
import functools
import hashlib
import html
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote, urljoin, urlsplit

ROOT = Path(__file__).resolve().parents[2]
BASE = "https://benchmark.aspose.org/"
ROUTE = re.compile(r"/(?:[a-z0-9][a-z0-9_-]*/)+")
MTIME = 1767225600  # 2026-01-01 UTC, as the Site build packs
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
TEMPLATE = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="robots" content="noindex">'
            '<meta http-equiv="refresh" content="0; url={}"><title></title></head><body></body></html>\n')
REDIRECT = re.compile(re.escape(TEMPLATE).replace(re.escape("{}"), r'([^"<>\s]+)'))
VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
LINKS = ("a", "area", "link")
REFERENCES = ("href", "src", "poster", "data")
TEXT_FILES = (".html", ".htm", ".xml", ".json", ".js", ".css", ".txt", ".csv", ".md", ".py", ".webmanifest", ".svg")
# The two lists of evidence copies that the projections write; the rows of both are relative to evidence/.
EVIDENCE_LIST = re.compile(r"((?:^|.*/)evidence)/(?:timed/)?files\.json")
HASHED = re.compile(r"\.([0-9a-f]{32}|[0-9a-f]{64})(\.[a-z0-9]+)$")
CSS_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)|@import\s+['\"]([^'\"]+)['\"]")
TOKEN = re.compile(r"[^\s\"'`<>()\[\]{}=,;|]+")  # what can be one address in any syntax
# What stands between two quotes: an address with a space, a comma or a bracket in it.
QUOTED = [re.compile(rf"(?<={q})[^{q}\n]+(?={q})") for q in "\"'`"]
ESCAPE = re.compile(r"\\(?:u00|x)([0-9a-fA-F]{2})")  # a character written by its number in a script or in JSON
# A browser reads the addresses in these from the file itself; what another file says may be read from a page.
OWN_BASE = (".html", ".svg", ".css")
# Folders of the whole site, not of a page: nothing in them is ever removed.
SHARED = ("css/", "js/", "fonts/", "webfonts/", "icons/", "third_party/")
Files = Dict[str, bytes]


QA_MARK = "qa-only.txt"  # at the root of a QA-only build, which may show pages the live site must not
QA_REFUSED = f"a QA-only build (it holds {QA_MARK}) is no live release and no base of one"


class TakedownError(Exception):
    """The input cannot be taken, or no takedown-only release can be made of it."""


def redirect(target: str) -> bytes:
    """The one file that stands at a removed address: the same as `correction.py apply` writes."""
    return TEMPLATE.format(target).encode("utf-8")


def redirect_target(data: bytes) -> Optional[str]:
    match = REDIRECT.fullmatch(data.decode("utf-8", errors="replace"))
    return match.group(1) if match else None


# --------------------------------------------------------------------------- tarballs


def _program(args: List[str], data: bytes) -> bytes:
    """One zstd program call over files in a temporary folder of its own."""
    with tempfile.TemporaryDirectory(prefix="takedown-zstd-") as folder:
        source, result = Path(folder) / "in", Path(folder) / "out"
        source.write_bytes(data)
        done = subprocess.run([a.replace("{in}", str(source)).replace("{out}", str(result)) for a in args],
                              capture_output=True, cwd=folder)
        if done.returncode or not result.is_file():
            why = [line for line in done.stderr.decode("utf-8", "replace").splitlines() if "translate" not in line]
            raise TakedownError(f"{args[0]} failed: {' '.join(why)[:300]}")
        return result.read_bytes()


def _bsdtar() -> Optional[str]:
    system = os.path.join(os.environ.get("SystemRoot", ""), "System32", "tar.exe") if os.name == "nt" else None
    return system if system and os.path.isfile(system) else shutil.which("bsdtar")


def zstd(data: bytes, pack: bool) -> bytes:
    try:
        from compression import zstd as module  # Python 3.14
        return module.compress(data, level=19) if pack else module.decompress(data)
    except ImportError:
        pass
    try:
        import zstandard
        if pack:
            return zstandard.ZstdCompressor(level=19).compress(data)
        return zstandard.ZstdDecompressor().stream_reader(io.BytesIO(data), read_across_frames=True).read()
    except ImportError:
        pass
    program = shutil.which("zstd")
    if program:
        return _program([program, "-q", *(["-19"] if pack else ["-d"]), "{in}", "-o", "{out}"], data)
    program = _bsdtar()
    if program:  # "@file" copies the members of an archive; to a file, as a pipe would get padding after the frame
        options = ["--zstd", "--options", "zstd:compression-level=19"] if pack else []
        return _program([program, *options, "-cf", "{out}", "@{in}"], data)
    raise TakedownError("no zstd here: install the zstd program or the zstandard package")


def read_release(path: Path) -> Tuple[Files, str]:
    """The files of a release by their path, and the digest of the tarball. Nothing is written to disk."""
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise TakedownError(f"cannot read {path}: {exc}")
    digest = hashlib.sha256(data).hexdigest()
    plain = zstd(data, pack=False) if data.startswith(ZSTD_MAGIC) else data
    files: Files = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(plain), mode="r:") as tar:
            for member in tar:
                name = posixpath.normpath(member.name)
                if member.isdir():
                    continue
                if not member.isfile() or name.startswith(("/", "..")) or "\\" in name or ":" in name:
                    raise TakedownError(f"{path}: {member.name!r} is not a plain file inside the release")
                if name in files:
                    raise TakedownError(f"{path}: {name} is in the release twice")
                files[name] = tar.extractfile(member).read()
    except tarfile.TarError as exc:
        raise TakedownError(f"{path} is not a release tarball: {exc}")
    if "index.html" not in files:
        raise TakedownError(f"{path} holds no index.html: it is not a release of the site")
    return files, digest


def pack(files: Files, path: Path) -> str:
    """Write the release as the Site build packs one; the same files give the same bytes."""
    folders = {"."}
    for name in files:
        while "/" in name:
            name = name.rsplit("/", 1)[0]
            folders.add(name)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:", format=tarfile.GNU_FORMAT) as tar:
        for name in sorted(folders | set(files)):
            info = tarfile.TarInfo("./" if name == "." else "./" + name)
            info.mtime, info.uname, info.gname = MTIME, "", ""
            if name in files:
                info.size, info.mode = len(files[name]), 0o644
                tar.addfile(info, io.BytesIO(files[name]))
            else:
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
    data = buffer.getvalue()
    if str(path).endswith(".zst"):
        data = zstd(data, pack=True)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    part = Path(path).with_name(Path(path).name + ".part")
    try:
        part.write_bytes(data)
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- pages and addresses


class Element:
    __slots__ = ("tag", "attrs", "parent", "start", "open_end", "close_start", "end")

    def __init__(self, tag: str, attrs: dict, parent: Optional["Element"], start: int, open_end: int) -> None:
        self.tag, self.attrs, self.parent = tag, attrs, parent
        self.start, self.open_end = start, open_end
        self.close_start: Optional[int] = None
        self.end: Optional[int] = open_end if tag in VOID else None

    def ancestors(self) -> Iterable["Element"]:
        node = self.parent
        while node:
            yield node
            node = node.parent


@functools.lru_cache(maxsize=1024)
def parsed(text: str) -> "Page":
    """One reading of one text; nothing changes a Page after it is made."""
    return Page(text)


class Page(HTMLParser):
    """The elements of a page with their places in the text."""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self.text = text
        self.lines = [0] + [m.end() for m in re.finditer("\n", text)]
        self.elements: List[Element] = []
        self.stack: List[Element] = []
        self.seen: List[str] = []  # the text outside every nav
        self.feed(text)
        self.close()

    def words(self) -> List[str]:
        return "".join(self.seen).split()

    def here(self) -> int:
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def handle_starttag(self, tag: str, attrs: list) -> None:
        start = self.here()
        raw = self.get_starttag_text()
        node = Element(tag, {k: v or "" for k, v in attrs}, self.stack[-1] if self.stack else None, start, start + len(raw))
        self.elements.append(node)
        if raw.endswith("/>"):
            node.end = node.open_end
        elif tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index].tag == tag:
                node = self.stack[index]
                node.close_start = self.here()
                node.end = self.text.index(">", node.close_start) + 1
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if not any(n.tag in ("nav", "script", "style") for n in self.stack):
            self.seen.append(data)


def decode(files: Files, name: str) -> str:
    try:
        return files[name].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TakedownError(f"{name} is not UTF-8 text: {exc}")


def route_of(name: str) -> Optional[str]:
    """The address of a page file."""
    if name == "index.html":
        return "/"
    return "/" + name[: -len("index.html")] if name.endswith("/index.html") else None


def file_of(route: str) -> str:
    return route.lstrip("/") + "index.html"


def is_site_page(name: str) -> bool:
    """A page of the site, whose links may be edited: an evidence copy is never touched."""
    return (name == "404.html" or route_of(name) is not None) and "/evidence/" not in "/" + name


def address(link: str, name: str) -> Optional[str]:
    """The path on this site a link in file `name` leads to, or None when it leaves the site."""
    link = link.strip()
    if not link:
        return None
    try:
        parts = urlsplit(urljoin(BASE + name, link))
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.netloc.lower() != urlsplit(BASE).netloc:
        return None
    path = unquote(parts.path) or "/"
    return path[: -len("index.html")] if path.endswith("/index.html") else path


def text_of(data: bytes) -> str:
    """Any file as text to look for addresses in; bytes that are no text do no harm."""
    return data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8", errors="replace")


def evidence_list(files: Files, name: str) -> Optional[dict]:
    """The content of a list of evidence files (B13: one row for each copy), else None."""
    if not EVIDENCE_LIST.fullmatch(name):
        return None
    try:
        data = json.loads(files[name].decode("utf-8"))
    except ValueError:
        return None
    rows = data.get("files") if isinstance(data, dict) else None
    return data if isinstance(rows, list) and all(isinstance(row, dict) for row in rows) else None


def readable(files: Files, name: str) -> str:
    """The text of a file in which a use is looked for: of an evidence list everything but its rows."""
    data = evidence_list(files, name)
    if data is None:
        return text_of(files[name])
    return json.dumps({key: value for key, value in data.items() if key != "files"}, ensure_ascii=False)


def without_rows(files: Files, name: str, gone: set) -> bytes:
    """An evidence list without the rows of the files in `gone`, written as project_publication.py writes it; a list
    that loses no row keeps its bytes."""
    data = evidence_list(files, name)
    folder = EVIDENCE_LIST.fullmatch(name).group(1)
    rows = [row for row in data["files"]
            if not (isinstance(row.get("path"), str) and posixpath.normpath(f"{folder}/{row['path']}") in gone)]
    if len(rows) == len(data["files"]):
        return files[name]
    return (json.dumps({**data, "files": rows}, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def references(files: Files, name: str, pages: Iterable[str] = ()) -> set:
    """The files of the release that file `name`, of any type, uses: every string in it that, read as an address, is
    one of them (D149). No syntax and no file type decides what is a use. `pages` are the folders of the pages that
    stay: a relative address in a file outside OWN_BASE is read from each of them as well."""
    raw = readable(files, name)
    text = ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), html.unescape(raw)).replace("\\/", "/")
    links = TOKEN.findall(text)
    links += [a or b for a, b in CSS_URL.findall(text)]  # an address with a space or a bracket in it
    for quoted in QUOTED:
        links += quoted.findall(text)
    if name.endswith(".html"):
        links += [value for node in parsed(raw).elements for key, value in node.attrs.items()
                  if key in REFERENCES or key == "content" or key.startswith("data-")]
    names = {posixpath.basename(n) for n in files}  # only a string that ends in a file's name can be that file
    links = {form for link in links for form in (link, link.rstrip(".:!?"))
             if unquote(form.split("#")[0].split("?")[0]).rstrip().rsplit("/", 1)[-1] in names}
    found = {address(link, name) for link in links}
    if not name.endswith(OWN_BASE):
        relative = [link for link in links if not link.lstrip().startswith("/") and ":" not in link]
        found |= {address(link, posixpath.join(folder, "-")) for folder in pages for link in relative}
    return {path.lstrip("/") for path in found - {None}} & set(files)


def page_above(files: Files, name: str) -> str:
    """The address of the nearest page at or above the folder of a file: the page the file belongs to."""
    folder = posixpath.dirname(name)
    while folder:
        own = folder + "/index.html"
        if own in files and redirect_target(files[own]) is None:
            return "/" + folder + "/"
        folder = posixpath.dirname(folder)
    return "/"


def may_go(name: str) -> bool:
    """A file a takedown may remove: no page file, not 404.html and nothing the whole site shares."""
    return name != "404.html" and route_of(name) is None and not name.startswith(SHARED)


# --------------------------------------------------------------------------- the edits


def without_links(text: str, name: str, removed: set) -> str:
    """The page without its links to the removed addresses (B28, rule 3)."""
    page = parsed(text)

    def leads(node: Element) -> Optional[str]:
        return address(node.attrs["href"], name) if "href" in node.attrs else None

    def gone(node: Element) -> bool:
        path = leads(node)
        return path is not None and (path in removed or path + "/" in removed)

    def whole(node: Element) -> Tuple[int, int]:
        if node.end is None:
            raise TakedownError(f"{name}: a <{node.tag}> with no end tag holds a link to a removed page")
        return node.start, node.end

    # the list items that also link to a page that stays
    keeps = {above for node in page.elements
             if node.tag in ("a", "area") and leads(node) is not None and not gone(node)
             for above in node.ancestors() if above.tag == "li"}
    cuts: List[Tuple[int, int]] = []
    for node in page.elements:
        if node.tag not in LINKS or not gone(node):
            continue
        if node.tag == "link":
            cuts.append(whole(node))
        elif any(a.tag == "nav" for a in node.ancestors()):
            item = None
            for above in node.ancestors():
                if above.tag == "nav":
                    break
                if above.tag == "li":
                    item = above
                    break
            cuts.append(whole(node if item is None or item in keeps else item))
        elif node.tag in VOID:
            cuts.append(whole(node))
        else:
            whole(node)
            cuts.extend([(node.start, node.open_end), (node.close_start, node.end)])
    out, at = [], 0
    for start, end in sorted(cuts, key=lambda c: (c[0], -c[1])):
        if start < at:  # inside what is already cut
            continue
        out.append(text[at:start])
        at = end
    return "".join(out) + text[at:]


def without_entries(text: str, name: str, removed: set) -> str:
    """The search file without the entries of the removed pages; every other entry keeps its bytes."""
    decoder = json.JSONDecoder()
    start = len(text) - len(text.lstrip())
    spans, at = [], start + 1
    try:
        if not isinstance(json.loads(text), list):
            raise ValueError("it is no list")
        while True:
            at += len(text[at:]) - len(text[at:].lstrip(" \t\r\n,"))
            if text[at] == "]":
                break
            entry, end = decoder.raw_decode(text, at)
            spans.append((entry, at, end))
            at = end
    except (ValueError, IndexError) as exc:
        raise TakedownError(f"{name} cannot be read entry by entry: {exc}")
    kept = [(s, e) for entry, s, e in spans
            if not (isinstance(entry, dict) and address(str(entry.get("ref") or ""), "index.html") in removed)]
    if len(kept) == len(spans):
        return text
    return text[:start + 1] + ",".join(text[s:e] for s, e in kept) + text[at:]


def without_urls(text: str, removed: set) -> str:
    """A sitemap or a feed without the entries of the removed pages."""
    def drop(match: "re.Match") -> str:
        link = re.search(r"<(?:loc|link)>\s*([^<]+?)\s*</(?:loc|link)>|<link\b[^>]*\bhref=\"([^\"]+)\"", match.group(0))
        leads = address(link.group(1) or link.group(2), "index.html") if link else None
        return "" if leads in removed else match.group(0)

    return re.sub(r"[ \t]*<(url|item|entry)\b[^>]*>.*?</\1>[ \t]*(?:\r?\n)?", drop, text, flags=re.S)


def renamed(files: Files, old: str, new: bytes) -> None:
    """Put a changed list file in place; one named by its hash takes the new name in every page that loads it."""
    before = files[old]
    match = HASHED.search(old)
    if not match:
        files[old] = new
        return
    method = hashlib.md5 if len(match.group(1)) == 32 else hashlib.sha256
    if method(before).hexdigest() != match.group(1):
        raise TakedownError(f"{old}: the hash in its name is not the hash of its content, so no new name can be made")
    name = old[: match.start()] + "." + method(new).hexdigest() + match.group(2)
    swaps = [(posixpath.basename(old), posixpath.basename(name))]
    for kind in ("sha256", "sha384", "sha512"):
        was, now = (f"{kind}-" + base64.b64encode(hashlib.new(kind, data).digest()).decode() for data in (before, new))
        swaps += [(was, now), (was.replace("+", "&#43;"), now.replace("+", "&#43;"))]
    del files[old]
    files[name] = new
    for page in [p for p in files if is_site_page(p)]:
        text = files[page]
        for was, now in swaps:
            text = text.replace(was.encode(), now.encode())
        files[page] = text


def mentions(route: str) -> "re.Pattern":
    """The address written out: as a path or with the site's own name, not as the start of a longer one."""
    return re.compile(r"(?<![\w/.-])(?:" + re.escape(BASE.rstrip("/")) + r")?" + re.escape(route)
                      + r"(?=$|[\"'#?<>\s\\)&]|index\.html)")


def takedown(live: Files, removed: Iterable[str]) -> Files:
    """The release `live` with the pages at `removed` taken down, and nothing else changed."""
    removed = set(removed)
    if QA_MARK in live:
        raise TakedownError(QA_REFUSED)
    if not removed:
        raise TakedownError("no page is removed")
    if any(n.startswith("pagefind/") or (n.startswith("search/") and n != "search/index.html") for n in live):
        raise TakedownError("the release holds packed search (B31 step 2), which this program cannot build again yet")
    for route in sorted(removed):
        if not ROUTE.fullmatch(route):
            raise TakedownError(f"{route!r} is not the address of a page that can be removed: the home page and "
                                "/404.html never are; write it as /slides/python/python-pptx/")
        if file_of(route) not in live:
            raise TakedownError(f"the release has no page {route}")
        if redirect_target(live[file_of(route)]) is not None:
            raise TakedownError(f"{route} is already taken down in this release: leave it out")

    def stays(route: str) -> bool:
        return route not in removed and file_of(route) in live and redirect_target(live[file_of(route)]) is None

    def above(route: str) -> str:
        while route != "/":
            route = route.rstrip("/").rsplit("/", 1)[0] + "/"
            if stays(route):
                break
        return route

    out = dict(live)
    for name in live:
        route = route_of(name)
        target = redirect_target(live[name]) if name.endswith(".html") else None
        if route in removed:
            out[name] = redirect(above(route))
        elif target is not None:  # a page removed before; its way up may go now
            if target in removed:
                out[name] = redirect(above(route))
        elif is_site_page(name):
            text = decode(live, name)
            if re.search(r'http-equiv="?refresh', text, re.I) and any(mentions(r).search(text) for r in removed):
                raise TakedownError(f"{name} leads to a removed page by itself and is not this program's redirect")
            out[name] = without_links(text, name, removed).encode("utf-8")

    # the files of the removed pages: those under their addresses and those they use, unless a page that stays uses one
    used = set().union(*(references(live, file_of(r)) for r in removed))
    used |= {n for n in live if page_above(live, n) in removed}
    candidates = {n for n in used if n in out and may_go(n)}
    kept = set(out) - candidates
    pages = sorted({posixpath.dirname(n) for n in out if n.endswith(".html") and redirect_target(out[n]) is None})
    queue = list(kept)
    while queue and candidates - kept:
        name = queue.pop()
        found = references(out, name, pages)
        text = readable(out, name)
        found |= {c for c in candidates - kept if c in text}
        fresh = (found & candidates) - kept
        kept |= fresh
        queue.extend(fresh)
    for name in candidates - kept:
        del out[name]
    for name in [n for n in out if evidence_list(out, n) is not None]:
        out[name] = without_rows(out, name, candidates - kept)

    # lists
    for name in sorted(out):
        base = posixpath.basename(name)
        if "/evidence/" in "/" + name:
            continue
        if base.startswith("offline-search-index") and base.endswith(".json"):
            new = without_entries(decode(out, name), name, removed).encode("utf-8")
        elif base.endswith(".xml"):
            new = without_urls(decode(out, name), removed).encode("utf-8")
        else:
            continue
        if new != out[name]:
            renamed(out, name, new)

    # what is left names no removed address, and no link of a page leads nowhere
    patterns = [(r, mentions(r)) for r in sorted(removed)]
    for name in sorted(out):
        if not name.endswith(TEXT_FILES) or "/evidence/" in "/" + name or redirect_target(out[name]) is not None:
            continue
        text = out[name].decode("utf-8", errors="replace")
        for route, pattern in patterns:
            if pattern.search(text):
                raise TakedownError(f"{name} still names the removed address {route}, in a form this program does not "
                                    "edit: a takedown-only release cannot be made; ask for a normal release")
    for name in sorted(out):
        if is_site_page(name) and redirect_target(out[name]) is None:
            for node in parsed(decode(out, name)).elements:
                for key in ("href", "src"):
                    path = address(node.attrs.get(key, ""), name) if node.tag != "base" else None
                    if path is None:
                        continue
                    rel = path.lstrip("/")
                    if not (rel in out or file_of(path.rstrip("/") + "/").lstrip("/") in out):
                        raise TakedownError(f"{name} links to {path}, which the release does not hold")
    return out


# --------------------------------------------------------------------------- the verbs


def live_digest(root: Path, given: Optional[str]) -> str:
    if given:
        if not re.fullmatch(r"[0-9a-f]{64}", given):
            raise TakedownError("--live-digest is 64 hex digits")
        return given
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import page_ledger
    try:
        live = [r for r in page_ledger.load_releases(Path(root)) if r["site"] == "live"]
    except page_ledger.LedgerError as exc:
        raise TakedownError(str(exc))
    if not live:
        raise TakedownError("no live release record names what is live: give --live-digest from live.json")
    return live[-1]["digest"]


def differences(live: Files, release: Files) -> Tuple[List[str], Optional[str]]:
    """The removed addresses the release shows, and the first difference a takedown-only release may not have."""
    removed = sorted(route_of(n) for n in live if route_of(n) and redirect_target(live[n]) is None
                     and n in release and redirect_target(release[n]) is not None)
    if not removed:
        for name in sorted(set(live) | set(release)):
            if live.get(name) != release.get(name):
                return removed, f"no page is removed, and {name} differs from the live release"
        return removed, "no page is removed"
    try:
        expected = takedown(live, removed)
    except TakedownError as exc:
        return removed, str(exc)
    for name in sorted(set(expected) | set(release)):
        was, now = expected.get(name), release.get(name)
        if was == now:
            continue
        if was is None:
            what = "a file the live release does not have" if name not in live else "a file that only removed pages used, still there"
        elif now is None:
            what = "removed although a takedown keeps it"
        elif redirect_target(was) is not None:
            what = "not the redirect a takedown puts there"
        else:
            at = next((i for i, (a, b) in enumerate(zip(was, now)) if a != b), min(len(was), len(now)))
            what = (f"changed beyond what a takedown changes, from byte {at}: expected {was[at:at + 60]!r}, "
                    f"found {now[at:at + 60]!r}")
        return removed, f"{name}: {what}"
    # a second reading, apart from the edits above: no page that stays lost or gained a word outside its menus
    for name in sorted(release):
        if is_site_page(name) and name in live and release[name] != live[name] and redirect_target(release[name]) is None:
            if parsed(decode(live, name)).words() != parsed(decode(release, name)).words():
                return removed, f"{name}: its words outside the menus are not those of the live release"
    return removed, None


def left_public(live: Files, release: Files, removed: Iterable[str]) -> List[str]:
    """The files of the removed pages that the release still holds, because a page that stays uses them."""
    removed = set(removed)
    return sorted(n for n in release if n in live and may_go(n) and page_above(live, n) in removed)


def check(source: Path, release: Path, *, live: str) -> Dict[str, object]:
    old, old_digest = read_release(source)
    new, new_digest = read_release(release)
    removed, problem = differences(old, new)
    if QA_MARK in old or QA_MARK in new:
        problem = QA_REFUSED
    if old_digest != live:
        problem = f"--from is {old_digest}, but the live release is {live}: build the release again from the live one"
    return {"ok": problem is None, "from": old_digest, "live": live, "release": new_digest, "removed": removed,
            "removed_files": sorted(set(old) - set(new)), "new_files": sorted(set(new) - set(old)),
            "changed_files": sorted(n for n in set(old) & set(new) if old[n] != new[n]),
            "kept_files": left_public(old, new, removed), "problem": problem}


def build(source: Path, removed: List[str], out: Path) -> Dict[str, object]:
    if Path(out).resolve() == Path(source).resolve():
        raise TakedownError("--out is the live tarball itself")
    live, old_digest = read_release(source)
    release = takedown(live, removed)
    seen, problem = differences(live, release)
    if problem or seen != sorted(set(removed)):
        raise TakedownError(f"the release made does not pass its own check: {problem or seen}")
    digest = pack(release, out)
    return {"from": old_digest, "release": digest, "removed": sorted(set(removed)),
            "removed_files": sorted(set(live) - set(release)),
            "changed_files": sorted(n for n in set(live) & set(release) if live[n] != release[n]),
            "kept_files": left_public(live, release, removed)}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Takedown-only releases (blueprint B28).")
    parser.add_argument("command", choices=("build", "check"))
    parser.add_argument("--from", dest="source", required=True)
    parser.add_argument("--remove", action="append", default=[])
    parser.add_argument("--out")
    parser.add_argument("--release")
    parser.add_argument("--json")
    parser.add_argument("--live-digest")
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            if not (args.remove and args.out):
                raise TakedownError("build needs --remove and --out")
            print(json.dumps(build(Path(args.source), args.remove, Path(args.out)), indent=2))
            return 0
        if not args.release:
            raise TakedownError("check needs --release")
        report = check(Path(args.source), Path(args.release), live=live_digest(Path(args.root), args.live_digest))
        if args.json:
            Path(args.json).write_bytes((json.dumps(report, indent=2) + "\n").encode("utf-8"))
        if report["ok"]:
            print(f"takedown check: passed, {len(report['removed'])} page(s) removed, release {report['release']}")
            return 0
        print(f"takedown check: refused: {report['problem']}")
        return 1
    except (TakedownError, OSError, ValueError) as exc:
        print(f"takedown_release: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
