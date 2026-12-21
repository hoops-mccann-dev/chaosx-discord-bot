"""The public docs root: docs site pages and release READMEs, rewritten only on change, pruned when gone."""

from __future__ import annotations

import json

from chaosx_bot import public_docs
from chaosx_bot.indexer import iter_tooling_indexable_files

HOME = """<html><head><title>HOI4 Factory docs</title></head><body><nav><a href="/x/">nav</a></nav>
<main><h1>Welcome</h1><p>Start here.</p><a href="/getting-started/">Getting started</a>
<a href="https://docs.example.test/hoi4-agentic-setup/#intro">Setup</a><a href="https://other.test/">out</a>
<a href="/brand.png">logo</a></main></body></html>"""
PAGES = {
    "https://docs.example.test/": HOME,
    "https://docs.example.test/getting-started/": "<title>Getting started</title><p>Install Setup first.</p>",
    "https://docs.example.test/hoi4-agentic-setup/": "<title>Setup</title><h2>Steps</h2><p>Pick components.</p>",
    "https://docs.example.test/x/": "<title>Page not found</title>",
}


def make_get(pages: dict[str, str], releases: dict[str, str]):
    def get(url: str) -> str:
        if url in pages:
            return pages[url]
        if url.startswith("https://api.github.com/repos/"):
            repo = url.split("/repos/", 1)[1].rsplit("/releases", 1)[0]
            if repo in releases:
                return json.dumps({"tag_name": releases[repo]})
            raise OSError("no release")
        if url.startswith("https://raw.githubusercontent.com/"):
            return f"README of {url}"
        raise OSError(url)

    return get


def test_refresh_writes_pages_and_readmes_then_only_changes(tmp_path):
    root = tmp_path / "public-docs"
    get = make_get(PAGES, {"hoops-mccann-dev/HOI4-Mod-Setup": "v1.0.0"})
    first = public_docs.refresh(root, get=get, site="https://docs.example.test/")
    assert first.pages == 3 and first.readmes == 1 and first.changed
    texts = {p.name: p.read_text(encoding="utf-8") for p in root.glob("*.md")}
    assert any("Install Setup first." in t for t in texts.values())
    assert "readme-mod-setup.md" in texts and "v1.0.0" in texts["readme-mod-setup.md"]
    assert all("other.test" not in t for t in texts.values())
    assert sorted(p.name for p in iter_tooling_indexable_files(root)) == sorted(texts)
    mtimes = {p.name: p.stat().st_mtime_ns for p in root.glob("*.md")}
    second = public_docs.refresh(root, get=get, site="https://docs.example.test/")
    assert not second.changed and second.unchanged == 4
    assert {p.name: p.stat().st_mtime_ns for p in root.glob("*.md")} == mtimes


def test_removed_page_is_pruned_but_a_failed_site_keeps_old_files(tmp_path):
    root = tmp_path / "public-docs"
    public_docs.refresh(root, get=make_get(PAGES, {}), site="https://docs.example.test/")
    before = len(list(root.glob("docs-*.md")))
    fewer = dict(PAGES)
    fewer["https://docs.example.test/"] = HOME.replace('<a href="/getting-started/">Getting started</a>', "")
    del fewer["https://docs.example.test/getting-started/"]
    result = public_docs.refresh(root, get=make_get(fewer, {}), site="https://docs.example.test/")
    assert result.removed == 1 and len(list(root.glob("docs-*.md"))) == before - 1
    down = public_docs.refresh(root, get=make_get({}, {}), site="https://docs.example.test/")
    assert down.removed == 0 and down.problems and len(list(root.glob("docs-*.md"))) == before - 1


def test_public_docs_root_is_added_to_knowledge_roots(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from chaosx_bot import bot as bot_module
    from chaosx_bot.bot import _knowledge_roots

    # The configured roots are colon-separated POSIX paths on the host; stand them in directly here.
    monkeypatch.setattr(bot_module, "parse_extra_roots", lambda value: [("kit", tmp_path / "kit")] if value else [])
    settings = SimpleNamespace(
        extra_knowledge_roots=f"kit={tmp_path / 'kit'}", public_docs_enabled=True, public_docs_dir=None,
        db_path=tmp_path / "chaosx.sqlite",
    )
    names = [name for name, _ in _knowledge_roots(settings)]
    assert names == ["kit", "public-docs"]
    settings.public_docs_enabled = False
    assert [name for name, _ in _knowledge_roots(settings)] == ["kit"]
