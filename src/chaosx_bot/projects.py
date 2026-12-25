"""The projects this community covers — Chaos Redux and Hoops McCann's modding tools.

Hoops, 2026-11-29: the community channels are general, not Chaos Redux only ("the issues channel ... should also be
general ... the mod-updates channel could become like a general updates channel for workflows and stuff as well").
One registry feeds `/issue` (which GitHub repo a report goes to) and the release announcements in #updates.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Project:
    key: str
    name: str
    repo: str  # owner/name on GitHub
    kind: str  # "mod" | "tool" | "bot" | "site"
    log_label: str  # what to paste for a bug/crash
    announce_releases: bool = True


PROJECTS: tuple[Project, ...] = (
    Project("chaos-redux", "Chaos Redux (the mod)", "hoopsmc/Chaos-Redux", "mod", "Relevant error.log lines", announce_releases=False),
    Project("mod-setup", "HOI4 Agentic Setup", "hoopsmc/HOI4-Mod-Setup", "tool", "Error text or Copy diagnostics output"),
    Project("agent-tools", "HOI4 Agent Tools (MCP)", "hoopsmc/hoi4-agent-tools", "tool", "Error text or the agent's tool output"),
    Project("live-tools", "HOI4 Live Tools (MCP)", "hoopsmc/HOI4-Live-Tools", "tool", "Error text or the agent's tool output"),
    Project("imagegen", "hoi4-imagegen (MCP)", "hoopsmc/hoi4-imagegen-mcp", "tool", "Error text or the agent's tool output"),
    Project("comfyui-portraits", "ComfyUI HOI4 portraits", "hoopsmc/comfyui-hoi4-portraits", "tool", "ComfyUI console error text"),
    Project("agentic-modding", "Agentic HOI4 Modding (skills & workflow)", "hoopsmc/Agentic-HOI4-Modding", "tool", "Error text or what the agent did"),
    Project("script-extender", "HOI4 Script Extender", "hoopsmc/hoi4-script-extender", "tool", "Extender log and game version"),
    Project("blender-tools", "HOI4 Blender Tools", "hoopsmc/hoi4-blender-tools", "tool", "Blender version and error text"),
    Project("engine-accelerator", "HOI4 Engine Accelerator", "hoopsmc/hoi4-engine-accelerator", "tool", "Accelerator log and game version"),
    Project("hoi4-factory", "HOI4 Factory (website and accounts)", "hoopsmc/hoi4-factory", "site", "What the page showed (or the error)", announce_releases=False),
    Project("chaosx", "ChaosX bot", "hoopsmc/chaosx-discord-bot", "bot", "What ChaosX replied (or the error)", announce_releases=False),
)

BY_KEY = {project.key: project for project in PROJECTS}
DEFAULT_KEY = "chaos-redux"


def get(key: str | None) -> Project:
    return BY_KEY.get((key or "").strip(), BY_KEY[DEFAULT_KEY])


def release_projects() -> list[Project]:
    return [project for project in PROJECTS if project.announce_releases]
