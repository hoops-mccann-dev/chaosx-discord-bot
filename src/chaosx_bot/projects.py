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
    Project("chaos-redux", "Chaos Redux (the mod)", "hoops-mccann-dev/Chaos-Redux", "mod", "Relevant error.log lines", announce_releases=False),
    Project("mod-setup", "HOI4 Agentic Setup", "hoops-mccann-dev/HOI4-Mod-Setup", "tool", "Error text or Copy diagnostics output"),
    Project("agent-tools", "HOI4 Agent Tools (MCP)", "hoops-mccann-dev/hoi4-agent-tools", "tool", "Error text or the agent's tool output"),
    Project("live-tools", "HOI4 Live Tools (MCP)", "hoops-mccann-dev/HOI4-Live-Tools", "tool", "Error text or the agent's tool output"),
    Project("imagegen", "hoi4-imagegen (MCP)", "hoops-mccann-dev/hoi4-imagegen-mcp", "tool", "Error text or the agent's tool output"),
    Project("comfyui-portraits", "ComfyUI HOI4 portraits", "hoops-mccann-dev/comfyui-hoi4-portraits", "tool", "ComfyUI console error text"),
    Project("agentic-modding", "Agentic HOI4 Modding (skills & workflow)", "hoops-mccann-dev/Agentic-HOI4-Modding", "tool", "Error text or what the agent did"),
    Project("hoi4-factory", "HOI4 Factory (website and accounts)", "hoops-mccann-dev/hoi4-factory", "site", "What the page showed (or the error)", announce_releases=False),
    Project("chaosx", "ChaosX bot", "hoops-mccann-dev/chaosx-discord-bot", "bot", "What ChaosX replied (or the error)", announce_releases=False),
)

BY_KEY = {project.key: project for project in PROJECTS}
DEFAULT_KEY = "chaos-redux"


def get(key: str | None) -> Project:
    return BY_KEY.get((key or "").strip(), BY_KEY[DEFAULT_KEY])


def release_projects() -> list[Project]:
    return [project for project in PROJECTS if project.announce_releases]
