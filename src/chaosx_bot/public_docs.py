"""The public tool documentation as a knowledge root: docs.hoi4factory.app and each tool's README at its latest
release.

The bot used to know the tools only from git clones of their main branches, which describe unreleased work. Members
run releases, so the answers now come first from what a member can read: the public docs site and the README of
the release they download. `refresh` writes one Markdown file per page into a folder that the index treats as a
tooling root (`public-docs`); a file is rewritten only when its text changed, so an unchanged site causes no
re-index. Pages that disappear are deleted, so the bot stops answering from them.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse

from . import projects

ROOT_NAME = "public-docs"
DOCS_SITE = "https://docs.hoi4factory.app/"
MAX_PAGES = 200
MAX_PAGE_CHARS = 60_000
USER_AGENT = "chaosx-bot (public docs refresh)"

Getter = Callable[[str], str]


def _get(url: str) -> str:  # pragma: no cover - network
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310 - fixed public hosts
        return response.read(2_000_000).decode("utf-8", errors="replace")


class _PageParser(HTMLParser):
    SKIP = {"script", "style", "nav", "footer", "header", "svg", "noscript", "template"}
    BLOCK = {"p", "li", "h1", "h2", "h3", "h4", "h5", "pre", "tr", "br", "div", "section", "article", "dt", "dd"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.title = ""
        self._in_title = False
        self._skip = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "a":
            href = dict(attrs).get("href") or ""
            if href:
                self.links.append(href)
        if tag == "title":
            self._in_title = True
        if tag in self.SKIP:
            self._skip += 1
        if tag in {"h1", "h2", "h3", "h4"} and not self._skip:
            self._parts.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag in self.BLOCK and not self._skip:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skip:
            self._parts.append(data)

    def text(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        out: list[str] = []
        for line in lines:
            if line or (out and out[-1]):
                out.append(line)
        return "\n".join(out).strip()


def _same_site(url: str, site: str) -> bool:
    a, b = urlparse(url), urlparse(site)
    return a.scheme in {"http", "https"} and a.netloc == b.netloc


def _normal(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path or "/"
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80] or "index"
    return f"{slug}-{hashlib.sha1(text.encode()).hexdigest()[:6]}"


@dataclass
class RefreshResult:
    written: int = 0
    unchanged: int = 0
    removed: int = 0
    pages: int = 0
    readmes: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.written or self.removed)

    def line(self) -> str:
        text = f"{self.pages} docs pages, {self.readmes} release READMEs, {self.written} changed, {self.removed} removed"
        return text + (f"; problems: {'; '.join(self.problems[:3])}" if self.problems else "")


def crawl_site(site: str, get: Getter, *, max_pages: int = MAX_PAGES) -> dict[str, tuple[str, str]]:
    """url -> (title, text) for every page of the docs site reachable from its home page."""
    pages: dict[str, tuple[str, str]] = {}
    queue = [_normal(site)]
    seen = set(queue)
    while queue and len(pages) < max_pages:
        url = queue.pop(0)
        try:
            html = get(url)
        except Exception:  # noqa: BLE001 - one bad page must not stop the rest
            continue
        parser = _PageParser()
        parser.feed(html)
        title = re.sub(r"\s+", " ", parser.title).strip()
        if "page not found" in title.lower():
            continue
        pages[url] = (title, parser.text()[:MAX_PAGE_CHARS])
        for href in parser.links:
            target = _normal(urljoin(url, href.split("#", 1)[0]))
            if href.startswith("#") or not _same_site(target, site) or target in seen:
                continue
            if re.search(r"\.(?:png|jpe?g|gif|svg|webp|ico|zip|exe|dmg|json|xml|css|js)$", target, re.IGNORECASE):
                continue
            seen.add(target)
            queue.append(target)
    return pages


def release_readmes(get: Getter) -> dict[str, tuple[str, str, str]]:
    """project key -> (tag, readme url, text) for each tool's latest release."""
    out: dict[str, tuple[str, str, str]] = {}
    for project in projects.PROJECTS:
        if project.kind != "tool":
            continue
        try:
            latest = json.loads(get(f"https://api.github.com/repos/{project.repo}/releases/latest"))
            tag = str(latest.get("tag_name") or "")
            if not tag:
                continue
            url = f"https://raw.githubusercontent.com/{project.repo}/{tag}/README.md"
            out[project.key] = (tag, url, get(url)[:MAX_PAGE_CHARS])
        except Exception:  # noqa: BLE001 - no release yet, or GitHub rate limited: keep the old file
            continue
    return out


def _write(path: Path, text: str) -> bool:
    data = text.encode("utf-8")
    if path.exists() and path.read_bytes() == data:
        return False
    path.write_bytes(data)
    return True


def refresh(root: Path, *, get: Getter = _get, site: str = DOCS_SITE, today: str | None = None) -> RefreshResult:
    """Bring the folder in line with the public docs. Never raises; a source that fails keeps its old files."""
    result = RefreshResult()
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    root.mkdir(parents=True, exist_ok=True)
    keep: set[str] = set()
    site_failed = False
    try:
        pages = crawl_site(site, get)
        site_failed = not pages
    except Exception as exc:  # noqa: BLE001
        pages, site_failed = {}, True
        result.problems.append(f"docs site: {type(exc).__name__}")
    if site_failed and not result.problems:
        result.problems.append("docs site: no pages")
    for url, (title, text) in pages.items():
        name = f"docs-{_slug(urlparse(url).path or 'index')}.md"
        keep.add(name)
        body = (
            f"# {title or url}\n\nSource: {url} (public HOI4 Factory docs). This is the current public documentation; "
            "when it does not cover a question, say so instead of guessing.\n\n" + text + "\n"
        )
        result.pages += 1
        if _write(root / name, body):
            result.written += 1
        else:
            result.unchanged += 1
    try:
        readmes = release_readmes(get)
    except Exception as exc:  # noqa: BLE001
        readmes = {}
        result.problems.append(f"releases: {type(exc).__name__}")
    for key, (tag, url, text) in readmes.items():
        name = f"readme-{key}.md"
        keep.add(name)
        label = projects.get(key).name
        body = f"# {label} {tag} README\n\nSource: {url} (README of the latest release, {tag}).\n\n{text}\n"
        result.readmes += 1
        if _write(root / name, body):
            result.written += 1
        else:
            result.unchanged += 1
    for path in root.glob("*.md"):
        stale_doc = path.name.startswith("docs-") and not site_failed
        tool_keys = {p.key for p in projects.PROJECTS if p.kind == "tool"}
        stale_readme = path.name.startswith("readme-") and path.stem[len("readme-"):] not in tool_keys
        if path.name not in keep and (stale_doc or stale_readme):
            path.unlink(missing_ok=True)
            result.removed += 1
    return result
