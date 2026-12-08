#!/usr/bin/env python3
"""Create a local static snapshot of a public, same-origin website.

This is a scraper for the published Ascot site, not a recovery of its original
authoring repository. It uses only Python's standard library.
"""

from __future__ import annotations

import argparse
import html
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from html.parser import HTMLParser
from pathlib import Path


DEFAULT_URL = "https://ascot-formations.com/"
USER_AGENT = "AscotStaticSnapshot/1.0 (polite public-site mirror)"
ASSET_ATTRS = {"src", "poster"}
PAGE_ATTRS = {"href"}
URL_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.I)
IMPORT_RE = re.compile(r"@import\s+(['\"])(.*?)\1", re.I)
SRCSET_RE = re.compile(r"\s*,\s*(?![^()]*\))")


def canonical(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    path = parts.path or "/"
    # Keep query strings for pages that use them, but discard cache-busting
    # queries on common static assets so one asset has one local copy.
    query = parts.query if not Path(path).suffix else ""
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, ""))


def is_same_origin(url: str, origin: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    base = urllib.parse.urlsplit(origin)
    return parsed.scheme in {"http", "https"} and parsed.netloc.lower() == base.netloc.lower()


def local_path(url: str, root: Path) -> Path:
    parts = urllib.parse.urlsplit(url)
    rel = urllib.parse.unquote(parts.path).lstrip("/")
    if not rel:
        rel = "index.html"
    path = root / rel
    if parts.path.endswith("/") or not path.suffix:
        path = path / "index.html"
    if parts.query:
        suffix = path.suffix or ".html"
        tag = re.sub(r"[^A-Za-z0-9]+", "_", parts.query).strip("_")[:40]
        path = path.with_name(path.stem + ("__" + tag if tag else "") + suffix)
    return path


def relative_url(source_file: Path, target_file: Path) -> str:
    return Path(os.path.relpath(target_file, source_file.parent)).as_posix()


class LinkCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.urls: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = dict(attrs)
        for name, value in attrs:
            if not value:
                continue
            if name in PAGE_ATTRS:
                self.urls.append((value, "page" if tag == "a" else "asset"))
            elif name in ASSET_ATTRS:
                self.urls.append((value, "asset"))
            elif name == "srcset":
                for item in SRCSET_RE.split(value):
                    candidate = item.strip().split()[0] if item.strip() else ""
                    if candidate:
                        self.urls.append((candidate, "asset"))
            elif name == "style":
                self.urls.extend((u, "asset") for u in css_urls(value))
        if tag == "meta" and attrs_map.get("http-equiv", "").lower() == "refresh":
            match = re.search(r"url\s*=\s*([^;]+)", attrs_map.get("content", ""), re.I)
            if match:
                self.urls.append((match.group(1).strip(" '\""), "page"))


def css_urls(text: str) -> list[str]:
    found = [m.group(2).strip() for m in URL_RE.finditer(text)]
    found.extend(m.group(2).strip() for m in IMPORT_RE.finditer(text))
    return [u for u in found if u and not u.startswith(("data:", "#"))]


def rewrite_url(original: str, base_url: str, current_file: Path, root: Path, origin: str) -> str:
    value = html.unescape(original.strip())
    if not value or value.startswith(("#", "data:", "mailto:", "tel:", "javascript:")):
        return original
    absolute = canonical(urllib.parse.urljoin(base_url, value))
    if not is_same_origin(absolute, origin):
        return original
    target = local_path(absolute, root)
    suffix = urllib.parse.urlsplit(value).fragment
    result = relative_url(current_file, target)
    if suffix:
        result += "#" + suffix
    return result


def rewrite_html(source: str, base_url: str, current_file: Path, root: Path, origin: str) -> str:
    # Rewrite only URL-bearing attributes while preserving the page markup.
    attr_re = re.compile(r"(?P<name>\b(?:href|src|poster|srcset)\s*=\s*)(?P<quote>['\"])(?P<value>.*?)(?P=quote)", re.I | re.S)

    def replace(match: re.Match[str]) -> str:
        name = match.group("name").split("=")[0].strip().lower()
        value = match.group("value")
        if name == "srcset":
            rewritten = []
            for item in SRCSET_RE.split(value):
                bits = item.strip().split()
                if bits:
                    bits[0] = rewrite_url(bits[0], base_url, current_file, root, origin)
                    rewritten.append(" ".join(bits))
            value = ", ".join(rewritten)
        elif name in {"href", "src", "poster"}:
            value = rewrite_url(value, base_url, current_file, root, origin)
        return match.group("name") + match.group("quote") + value + match.group("quote")

    return attr_re.sub(replace, source)


def rewrite_css(source: str, base_url: str, current_file: Path, root: Path, origin: str) -> str:
    def replace_url(match: re.Match[str]) -> str:
        quote = match.group(1)
        value = match.group(2)
        rewritten = rewrite_url(value, base_url, current_file, root, origin)
        return f"url({quote}{rewritten}{quote})"

    source = URL_RE.sub(replace_url, source)

    def replace_import(match: re.Match[str]) -> str:
        value = match.group(2)
        rewritten = rewrite_url(value, base_url, current_file, root, origin)
        return f"@import {match.group(1)}{rewritten}{match.group(1)}"

    return IMPORT_RE.sub(replace_import, source)


class SiteMirror:
    def __init__(self, start_url: str, destination: Path, delay: float, max_pages: int) -> None:
        self.start_url = canonical(start_url)
        parts = urllib.parse.urlsplit(self.start_url)
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.root = destination.resolve()
        self.delay = delay
        self.max_pages = max_pages
        self.seen_pages: set[str] = set()
        self.seen_assets: set[str] = set()
        self.errors: list[str] = []

    def fetch(self, url: str) -> tuple[bytes, str] | None:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return response.read(), response.headers.get_content_type()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            self.errors.append(f"{url}: {exc}")
            return None

    def save_asset(self, url: str) -> None:
        url = canonical(urllib.parse.urljoin(self.start_url, url))
        if not is_same_origin(url, self.origin) or url in self.seen_assets:
            return
        self.seen_assets.add(url)
        result = self.fetch(url)
        if not result:
            return
        data, content_type = result
        target = local_path(url, self.root)
        target.parent.mkdir(parents=True, exist_ok=True)
        if content_type == "text/css" or target.suffix.lower() == ".css":
            text = data.decode("utf-8", errors="replace")
            for ref in css_urls(text):
                self.save_asset(urllib.parse.urljoin(url, ref))
            target.write_text(rewrite_css(text, url, target, self.root, self.origin), encoding="utf-8")
        else:
            target.write_bytes(data)
        if self.delay:
            time.sleep(self.delay)

    def crawl(self) -> None:
        queue = deque([self.start_url])
        while queue and len(self.seen_pages) < self.max_pages:
            url = canonical(queue.popleft())
            if url in self.seen_pages or not is_same_origin(url, self.origin):
                continue
            target = local_path(url, self.root)
            if target.suffix.lower() not in {".html", ".htm"}:
                continue
            self.seen_pages.add(url)
            result = self.fetch(url)
            if not result:
                continue
            data, content_type = result
            if content_type not in {"text/html", "application/xhtml+xml"}:
                continue
            text = data.decode("utf-8", errors="replace")
            collector = LinkCollector()
            collector.feed(text)
            for raw, kind in collector.urls:
                absolute = canonical(urllib.parse.urljoin(url, raw))
                if not is_same_origin(absolute, self.origin):
                    continue
                path = urllib.parse.urlsplit(absolute).path.lower()
                if kind == "page" and (not Path(path).suffix or path.endswith((".html", ".htm"))):
                    if absolute not in self.seen_pages:
                        queue.append(absolute)
                else:
                    self.save_asset(absolute)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rewrite_html(text, url, target, self.root, self.origin), encoding="utf-8")
            if self.delay:
                time.sleep(self.delay)

        sitemap = urllib.parse.urljoin(self.origin, "/sitemap.xml")
        if sitemap not in self.seen_assets:
            result = self.fetch(sitemap)
            if result and result[1] in {"application/xml", "text/xml"}:
                try:
                    root = ET.fromstring(result[0])
                    for loc in root.iter():
                        if loc.tag.endswith("loc") and loc.text:
                            url = canonical(loc.text.strip())
                            if is_same_origin(url, self.origin) and url not in self.seen_pages and len(self.seen_pages) < self.max_pages:
                                queue.append(url)
                    while queue and len(self.seen_pages) < self.max_pages:
                        url = canonical(queue.popleft())
                        if url in self.seen_pages or not is_same_origin(url, self.origin):
                            continue
                        result = self.fetch(url)
                        if not result or result[1] not in {"text/html", "application/xhtml+xml"}:
                            continue
                        self.seen_pages.add(url)
                        target = local_path(url, self.root)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        text = result[0].decode("utf-8", errors="replace")
                        collector = LinkCollector()
                        collector.feed(text)
                        for raw, kind in collector.urls:
                            absolute = canonical(urllib.parse.urljoin(url, raw))
                            if kind == "asset":
                                self.save_asset(absolute)
                            elif is_same_origin(absolute, self.origin) and absolute not in self.seen_pages:
                                queue.append(absolute)
                        target.write_text(rewrite_html(text, url, target, self.root, self.origin), encoding="utf-8")
                except ET.ParseError:
                    pass

    def write_report(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        report = [
            "# Ascot Formations - copie statique depuis le site public",
            "",
            f"Source : {self.start_url}",
            "",
            "Cette copie contient les pages et ressources publiques accessibles au moment de l'aspiration. Ce n'est pas le d�p�t source original : les fonctions connect�es � un service externe (formulaires, inscription, analytics, etc.) peuvent ne pas fonctionner hors ligne.",
            "",
            f"Pages enregistr�es : {len(self.seen_pages)}",
            f"Ressources enregistr�es : {len(self.seen_assets)}",
            "",
            "Les pages locales commencent par index.html.",
        ]
        if self.errors:
            report.extend(["", "## Fichiers non r�cup�r�s", ""])
            report.extend(f"- {error}" for error in self.errors)
        (self.root / "README.md").write_text("\n".join(report) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Crawl and save a same-origin static website.")
    parser.add_argument("--url", default=DEFAULT_URL, help="Starting page URL")
    parser.add_argument("--output", default="ascot-site-copy", help="Destination directory")
    parser.add_argument("--delay", type=float, default=0.25, help="Delay between requests, in seconds")
    parser.add_argument("--max-pages", type=int, default=500, help="Maximum HTML pages to save")
    args = parser.parse_args()
    destination = Path(args.output)
    mirror = SiteMirror(args.url, destination, max(0, args.delay), max(1, args.max_pages))
    mirror.crawl()
    mirror.write_report()
    print(f"Saved {len(mirror.seen_pages)} pages and {len(mirror.seen_assets)} resources to {destination.resolve()}")
    if mirror.errors:
        print(f"Some requests failed; see {destination / 'README.md'}")


if __name__ == "__main__":
    main()

