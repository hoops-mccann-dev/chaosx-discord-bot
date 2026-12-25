"""The project's official links, in one place.

The answering model never invents a URL: this module is the only source of links
that can reach a member. `resources_block()` goes into every public answer prompt,
`help_resources_section()` into `/help`, and the curated vault page
`Tooling/Chaos Redux Official Links.md` mirrors the same list for retrieval.

Every entry here is public. Never add a private repo (for example the vault repo).
"""

from __future__ import annotations

from dataclasses import dataclass

from .video_catalog import catalog, videos_block


@dataclass(frozen=True)
class Resource:
    key: str
    label: str
    url: str
    when: str


OFFICIAL_RESOURCES: tuple[Resource, ...] = (
    Resource(
        key="youtube",
        label="YouTube channel (@ChaosRedux)",
        url="https://www.youtube.com/@ChaosRedux",
        when="devlogs, showcases, and the AI/agentic HOI4 modding tutorials",
    ),
    Resource(
        key="donate",
        label="Donation page (Ko-fi)",
        url="https://ko-fi.com/hoopsmccann",
        when="if someone wants to support the mod's development",
    ),
    Resource(
        key="github",
        label="Chaos Redux repository",
        url="https://github.com/hoopsmc/Chaos-Redux",
        when="browsing the mod's source, reporting issues, or contributing",
    ),
    Resource(
        key="tester-video",
        label="How to become a tester (video)",
        url="https://www.youtube.com/watch?v=feD3BDelD_U",
        when="the full setup: repo into the mods folder, descriptor, launcher playset, debug mode, reporting bugs",
    ),
    Resource(
        key="modding-tutorial",
        label="How to use AI for HOI4 modding (July 2026 tutorial, outdated)",
        url="https://www.youtube.com/watch?v=_ES5Dv3L5rs",
        when="OUTDATED: the older hand-built Codex/AGENTS.md workflow; only a specific chapter, never as the setup guide",
    ),
    Resource(
        key="portrait-tutorial",
        label="HOI4 portraits with ComfyUI + FLUX LoRA (video)",
        url="https://www.youtube.com/watch?v=t4cwY4u5UUU",
        when="the portrait workflow: batch folders, text-to-image, old photos, PNG/156x210/DDS export",
    ),
    Resource(
        key="hoi4-agent-tools",
        label="HOI4 Agent Tools (MCP server for modding agents)",
        url="https://github.com/hoopsmc/hoi4-agent-tools",
        when="the agent tooling behind focus-tree, event-chain and scripted-GUI previews, plus map/tech/probability inspection",
    ),
    Resource(
        key="hoi4-live-tools",
        label="HOI4 Live Tools (MCP server that plays/tests the mod)",
        url="https://github.com/hoopsmc/HOI4-Live-Tools",
        when="letting a coding agent launch HOI4, drive the game and test a mod build",
    ),
    Resource(
        key="hoi4-mod-setup",
        label="HOI4 Agentic Setup (AI-ready mod scaffold)",
        url="https://github.com/hoopsmc/HOI4-Mod-Setup",
        when="preparing a HOI4 mod for AI-assisted development (desktop app and browser edition)",
    ),
    Resource(
        key="agentic-modding",
        label="Agentic HOI4 Modding (agent kit)",
        url="https://github.com/hoopsmc/Agentic-HOI4-Modding",
        when="the skills, rules and workflows for using coding agents on HOI4 mods",
    ),
    Resource(
        key="comfyui-portraits",
        label="ComfyUI HOI4 portraits (workflow pack)",
        url="https://github.com/hoopsmc/comfyui-hoi4-portraits",
        when="identity-preserving portrait workflows for ComfyUI",
    ),
    Resource(
        key="hoi4-script-extender",
        label="HOI4 Script Extender (new script features for HOI4 mods)",
        url="https://github.com/hoopsmc/hoi4-script-extender",
        when="mods reacting to battles, closing borders or changing the ground with ordinary script (Windows, single player)",
    ),
    Resource(
        key="hoi4-blender-tools",
        label="HOI4 Blender Tools (models and animations in Blender)",
        url="https://github.com/hoopsmc/hoi4-blender-tools",
        when="opening, editing, checking and exporting Hearts of Iron IV models and animations in Blender",
    ),
    Resource(
        key="hoi4-engine-accelerator",
        label="HOI4 Engine Accelerator (faster simulation for testing)",
        url="https://github.com/hoopsmc/hoi4-engine-accelerator",
        when="speeding up Hearts of Iron IV's simulation while testing a mod (Windows, macOS, Linux)",
    ),
    Resource(
        key="discord",
        label="Community Discord",
        url="https://discord.gg/rAXesGcT2t",
        when="joining the community to talk about the mod, testing, or the modding tools",
    ),
    Resource(
        key="playlist",
        label="Video tutorials playlist",
        url="https://www.youtube.com/playlist?list=PLh6JmuEabQioc4V8IYGEsMtqiw-xemeX3",
        when="the modding-with-AI video series (its older full tutorial is outdated)",
    ),
    Resource(
        key="agentic-guide",
        label="Agentic HOI4 Modding guide",
        url="https://hoopsmc.github.io/Agentic-HOI4-Modding/",
        when="setting up an agent on a mod and looking up the skills, workflows and tools",
    ),
    Resource(
        key="portrait-lora",
        label="HOI4 portrait style LoRA (FLUX.2 Klein 9B)",
        url="https://huggingface.co/Hoops-McCann/hoi4-portraits-flux2-klein-9b-lora",
        when="the LoRA used by the ComfyUI portrait workflows",
    ),
)


def resources_block(question: str = "") -> str:
    """Prompt-ready block of official links and channel videos. Never empty, never generates a URL."""
    lines = [f"- {r.label} — {r.url} ({r.when})" for r in OFFICIAL_RESOURCES]
    return (
        "\nOfficial Chaos Redux links (authoritative — these are the only URLs you may give a member; "
        "never invent, guess, shorten or reconstruct a link). Give a link only when the member asks for a tool, "
        "app, repository, download, video or tutorial, or when the link is needed to do what they asked. An "
        "answer that explains how something works carries no link. Never repeat a link that was already given "
        "in this conversation (say \"the repo linked above\" instead), and never end an answer with a \"here is "
        "the repo/playlist\" pointer:\n" + "\n".join(lines) + "\n\n"
        "The mod itself is not released yet: there is no Steam Workshop page or download link. If someone asks "
        "where to get it, say it is coming soon and offer the devlogs instead. Never produce a workshop or "
        "download URL.\n" + videos_block(question)
    )


def help_resources_section() -> str:
    """Markdown section for the public `/help` body."""
    lines = []
    for r in OFFICIAL_RESOURCES:
        if r.key == "modding-tutorial":
            # The July tutorial is outdated: /help shows the zero-to-hero tutorial, or that it is coming.
            tutorial = catalog().zero_to_hero()
            if tutorial:
                lines.append(f"- HOI4 modding from zero to hero (full tutorial) — {tutorial.url}")
            else:
                lines.append("- HOI4 modding from zero to hero (full tutorial) — coming soon")
            continue
        lines.append(f"- {r.label} — {r.url}")
    return "### Official links\n" + "\n".join(lines)
