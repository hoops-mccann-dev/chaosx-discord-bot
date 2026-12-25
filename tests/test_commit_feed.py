"""#git-commits feed: every ecosystem repo, default branch only, deduplicated, batched (Hoops McCann, 2026-12-07)."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from chaosx_bot import commit_feed, server_map
from chaosx_bot.config import Settings
from chaosx_bot.storage import Store

T0 = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def _c(sha: str, title: str = "Do a thing", parents: int = 1) -> dict:
    return {
        "sha": sha,
        "html_url": f"https://github.com/x/commit/{sha}",
        "commit": {"message": f"{title}\n\nbody", "author": {"name": "Hoops"}},
        "author": {"login": "hoopsmc", "avatar_url": "https://avatars/x"},
        "parents": [{}] * parents,
    }


class FakeGitHub:
    """`gh api` stand-in: per-repo default branch and newest-first commit list; records the paths asked for."""

    def __init__(self) -> None:
        self.commits: dict[str, list[dict]] = {}
        self.meta: dict[str, dict] = {}
        self.paths: list[str] = []

    async def __call__(self, path: str) -> str:
        self.paths.append(path)
        if "/commits?" in path:
            repo = path.split("/commits?")[0].removeprefix("repos/")
            return json.dumps(self.commits.get(repo, []))
        return json.dumps(self.meta.get(path.removeprefix("repos/"), {"default_branch": "main"}))


def _repos() -> list[commit_feed.FeedRepo]:
    return commit_feed.parse_repos("hoopsmc/Chaos-Redux=Chaos Redux,hoopsmc/HOI4-Mod-Setup=HOI4 Agentic Setup")


def test_repo_list_is_config_driven_and_covers_the_ecosystem():
    default = {r.full_name: r.label for r in commit_feed.parse_repos(Settings().commit_feed_repos)}
    for repo in ("Chaos-Redux", "zin", "HOI4-Mod-Setup", "Agentic-HOI4-Modding", "hoi4-agent-tools",
                 "HOI4-Live-Tools", "hoi4-imagegen-mcp", "chaosx-discord-bot", "ChaosX-Music",
                 "hoi4-engine-accelerator", "hoi4-script-extender", "hoi4-blender-tools"):
        assert f"hoopsmc/{repo}" in default
    assert default["hoopsmc/HOI4-Mod-Setup"] == "HOI4 Agentic Setup"
    assert default["hoopsmc/hoi4-script-extender"] == "HOI4 Script Extender"
    assert default["hoopsmc/hoi4-blender-tools"] == "HOI4 Blender Tools"
    assert default["hoopsmc/hoi4-engine-accelerator"] == "HOI4 Engine Accelerator"
    for unrelated in ("tennis-ref-app", "form-pilot", "appsea", "ai-video-editor", "OpenSwarm", "hoi4-live-log"):
        assert f"hoopsmc/{unrelated}" not in default
    parsed = commit_feed.parse_repos(" a/b = Bee ,a/b,c/d,,bad ")
    assert [(r.full_name, r.label) for r in parsed] == [("a/b", "Bee"), ("c/d", "d")]


def test_first_poll_is_a_baseline_then_new_commits_wait_for_quiet_and_post_once(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    gh = FakeGitHub()
    gh.meta["hoopsmc/Chaos-Redux"] = {"default_branch": "master"}
    gh.commits["hoopsmc/Chaos-Redux"] = [_c("b" * 40), _c("a" * 40)]
    gh.commits["hoopsmc/HOI4-Mod-Setup"] = [_c("1" * 40)]

    async def run():
        await store.init()
        ready, notes = await commit_feed.poll(store, _repos(), gh, now=T0)
        assert ready == [] and len(notes) == 2 and all("baseline" in n for n in notes)
        # only the default branch is ever asked for
        assert any("Chaos-Redux/commits?sha=master" in p for p in gh.paths)

        gh.commits["hoopsmc/Chaos-Redux"].insert(0, _c("c" * 40, "Add event 900"))
        gh.commits["hoopsmc/Chaos-Redux"].insert(0, _c("m" * 40, "Merge pull request #5", parents=2))
        ready, _ = await commit_feed.poll(store, _repos(), gh, now=T0 + timedelta(minutes=5))
        assert ready == []  # still inside the quiet window
        ready, _ = await commit_feed.poll(store, _repos(), gh, now=T0 + timedelta(minutes=16))
        assert len(ready) == 1 and [c.sha[0] for c in ready[0].commits] == ["c"]  # merge commit skipped
        assert ready[0].branch == "master" and ready[0].previous_sha == "b" * 40
        # not marked yet (a failed send must retry), then marked -> never again
        again, _ = await commit_feed.poll(store, _repos(), gh, now=T0 + timedelta(minutes=17))
        assert len(again) == 1
        await commit_feed.mark_posted(store, again)
        after, _ = await commit_feed.poll(store, _repos(), gh, now=T0 + timedelta(minutes=30))
        assert after == []

    asyncio.run(run())


def test_busy_repo_is_posted_after_max_wait_even_without_a_quiet_gap(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    gh = FakeGitHub()
    repos = commit_feed.parse_repos("hoopsmc/zin=ZIN")
    gh.commits["hoopsmc/zin"] = [_c("0" * 40)]

    async def run():
        await store.init()
        await commit_feed.poll(store, repos, gh, now=T0)
        for minute in range(0, 70, 5):
            gh.commits["hoopsmc/zin"].insert(0, _c(f"{minute:02d}".ljust(40, "f")))
            ready, _ = await commit_feed.poll(store, repos, gh, now=T0 + timedelta(minutes=minute),
                                              quiet_minutes=10, max_wait_minutes=60)
            if minute < 60:
                assert ready == []
        assert len(ready) == 1 and len(ready[0].commits) == 14

    asyncio.run(run())


def test_private_or_archived_repos_are_never_posted(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite")
    gh = FakeGitHub()
    gh.meta["a/private"] = {"default_branch": "main", "private": True}
    gh.commits["a/private"] = [_c("9" * 40)]

    async def run():
        await store.init()
        ready, notes = await commit_feed.poll(store, commit_feed.parse_repos("a/private"), gh, now=T0)
        assert ready == [] and "no default branch" in notes[0]
        assert not any("/commits?" in p for p in gh.paths)

    asyncio.run(run())


def test_embed_is_labelled_with_product_and_repo_and_caps_lines():
    repo = commit_feed.FeedRepo("hoopsmc/HOI4-Mod-Setup", "HOI4 Agentic Setup")
    commits = [commit_feed.commit_from_api(_c(f"{i:02d}".ljust(40, "a"), f"Commit number {i} " + "x" * 80))
               for i in range(12)]
    batch = commit_feed.RepoBatch(repo=repo, branch="main", commits=commits, previous_sha="f" * 40)
    embed = commit_feed.render_embed(batch, max_lines=8)
    assert embed["title"] == "[HOI4 Agentic Setup:main] 12 new commits"
    assert embed["footer"]["text"] == "hoopsmc/HOI4-Mod-Setup"
    assert "/compare/ffffffffffff..." in embed["url"]
    lines = embed["description"].splitlines()
    assert lines[0].startswith("[…and 4 earlier]") and len(lines) == 9
    assert lines[-1].startswith("[`11aaaaa`]") and lines[-1].endswith(" - hoopsmc") and "..." in lines[-1]
    single = commit_feed.render_embed(commit_feed.RepoBatch(repo=repo, branch="main", commits=commits[:1]))
    assert single["title"].endswith("1 new commit") and single["url"] == commits[0].url


def test_embeds_pack_into_few_messages_within_discord_limits():
    big = {"title": "t", "description": "x" * 1500, "footer": {"text": "r"}, "author": {"name": "a"}}
    small = {"title": "t", "description": "x" * 100}
    packed = commit_feed.pack_messages([big] * 5 + [small] * 12)
    assert all(len(group) <= 10 for group in packed)
    assert all(sum(commit_feed._embed_chars(e) for e in group) <= commit_feed.MESSAGE_CHAR_BUDGET for group in packed)
    assert sum(len(group) for group in packed) == 17 and len(packed) <= 3


def test_bot_round_posts_one_message_and_marks_only_after_send(tmp_path: Path):
    from chaosx_bot.bot import ChaosXBot

    store = Store(tmp_path / "db.sqlite")
    gh = FakeGitHub()
    gh.commits["hoopsmc/zin"] = [_c("0" * 40)]
    sent: list[dict] = []

    class Channel:
        async def send(self, **kwargs):
            sent.append(kwargs)

    settings = Settings(commit_feed_repos="hoopsmc/zin=ZIN,hoopsmc/HOI4-Mod-Setup=HOI4 Agentic Setup",
                        commit_feed_quiet_minutes=0)
    fake = SimpleNamespace(settings=settings, store=store, get_channel=lambda _id: Channel())

    async def run():
        await store.init()
        first = await ChaosXBot.run_commit_feed_once(fake, gh)
        assert first["posted"] == 0 and not sent
        gh.commits["hoopsmc/zin"].insert(0, _c("1" * 40, "New focus tree"))
        result = await ChaosXBot.run_commit_feed_once(fake, gh)
        assert result["posted"] == 1 and len(sent) == 1
        assert sent[0]["embeds"][0].title == "[ZIN:main] 1 new commit"
        assert sent[0]["allowed_mentions"].everyone is False
        assert (await ChaosXBot.run_commit_feed_once(fake, gh))["posted"] == 0 and len(sent) == 1

    asyncio.run(run())


def test_commits_channel_is_opt_in_and_the_guide_says_how():
    assert server_map.COMMITS.id == Settings().commit_feed_channel_id
    assert server_map.COMMITS_ROLE_ID
    assert "Channels & Roles" in server_map.COMMITS.purpose
    assert "Channels & Roles" in server_map.render_server_guide()
