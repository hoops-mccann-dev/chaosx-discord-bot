from __future__ import annotations

from pathlib import Path
from typing import Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import commit_feed
from . import issue_drafts
from . import social_feed
from .cost import DEFAULT_PRICING


class Settings(BaseSettings):
    """Runtime settings loaded from environment or .env."""

    model_config = SettingsConfigDict(
        env_prefix="CHAOSX_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    discord_token: str = Field(default="", description="Discord bot token", repr=False)
    application_description: str = Field(default="I'm ChaosX, the bot on the Chaos Redux server. Ask me about the mod, or about modding Hearts of Iron IV with a coding agent: the Agentic Setup, Agent Tools and Live Tools. I look rules up in the docs, preview mod files and take bug reports.")
    owner_id: int = Field(default=789502982122373150, description="Discord user ID with admin/automation access")
    allowed_guild_id: Optional[int] = Field(default=1395459671598436533)
    command_guild_id: Optional[int] = Field(default=1395459671598436533)
    public_ask_limit_per_hour: int = Field(default=-1, ge=-1, le=100, description="Public ask rate limit per user per hour; -1 = unlimited (no check), 0 = disabled")
    # --- public voice channel ---
    voice_enabled: bool = Field(default=False, description="Join the public voice channel and answer spoken questions")
    hermes_subprocess_enabled: bool = Field(
        default=False,
        description=(
            "Route model calls through the Hermes CLI subprocess instead of the direct API. Off by default: "
            "the CLI is absent on the interim host, so that path failed every command that used it "
            "(Hoops 2026-10-18)"
        ),
    )
    answer_cache_enabled: bool = Field(
        default=True,
        description="Serve repeated non-live /ask questions from the answer cache",
    )
    answer_cache_ttl_seconds: int = Field(
        default=3600,
        description="How long a cached answer stays valid, in seconds",
    )
    members_intent_enabled: bool = Field(
        default=True,
        description=(
            "Request the privileged Server Members intent. Without it the member directory, digests and any "
            "who-is-this answer are empty. Must also be enabled in the Discord developer portal"
        ),
    )
    welcome_public_announcement: bool = Field(
        default=False,
        description=(
            "Also post a themed join line in the welcome channel. Off by default: Discord posts its own join "
            "notice in the system channel, so a bot line beside it is a duplicate (Hoops 2026-11-01). The "
            "server-voice greeting lives in the native surfaces instead — welcome screen, onboarding, Server Guide"
        ),
    )
    denial_guard_enabled: bool = Field(
        default=True,
        description=(
            "When an answer claims the bot cannot access something it can, retry once with a correction. "
            "False disables the retry (never the capability prompt)"
        ),
    )
    index_autorebuild: bool = Field(
        default=True,
        description=(
            "Rebuild the knowledge index locally when it is stale. Set False on a host that serves an index "
            "built where the authoritative corpus lives (CHAOSX_INDEX_AUTOREBUILD=0), so a rebuild there does "
            "not replace it with a different revision and drop documents (Hoops 2026-10-12)"
        ),
    )
    voice_channel_id: Optional[int] = Field(default=None, description="Voice channel the bot listens in")
    voice_transcript_channel_id: Optional[int] = Field(default=None, description="Text channel that shares memory with voice: spoken questions and answers are archived here, so text asks in this channel and voice asks see each other. Blank keeps voice memory in the voice channel itself")
    voice_stt_model: str = Field(default="base", description="faster-whisper model size used for voice input")
    voice_stt_provider: str = Field(
        default="auto",
        description="auto = hosted Whisper when GROQ_API_KEY is set, else the local model; local = faster-whisper "
        "only; groq = hosted only (a missing key falls back to local)",
    )
    voice_stt_groq_model: str = Field(default="whisper-large-v3-turbo", description="Groq model used when voice STT runs in the cloud")
    voice_tts_provider: str = Field(
        default="auto",
        description="auto = Edge's free neural voices when edge-tts is installed, else local Piper; piper = local only; "
        "edge = hosted only",
    )
    voice_tts_edge_voice: str = Field(default="en-GB-RyanNeural", description="Edge neural voice used when voice TTS runs in the cloud")
    voice_tts_voice: str = Field(default="/srv/chaosx/piper-voices/en_GB-vctk-medium.onnx", description="Piper .onnx voice used to speak answers")
    voice_tts_speaker: str = Field(default="p254", description="Speaker id inside a multi-speaker Piper voice")
    voice_tts_length_scale: float = Field(default=1.30, ge=0.5, le=2.0, description="Piper pace: 1.0 native, 1.30 trailer pace")
    voice_max_answer_chars: int = Field(default=420, ge=80, le=3000, description="Spoken answers are trimmed to this length")
    voice_cooldown_seconds: int = Field(default=20, ge=0, le=600, description="Per-user cooldown between spoken questions")
    voice_max_queue: int = Field(default=3, ge=1, le=20, description="Bounded utterance queue; speech beyond this is dropped")
    voice_idle_leave_seconds: int = Field(default=600, ge=60, le=86400, description="Leave the voice channel after this much quiet")
    voice_work_dir: str = Field(default="/srv/chaosx/voice-work", description="Scratch directory for utterance and answer audio")
    voice_dave_mode: str = Field(
        default="off",
        description="off = advertise no voice E2EE so the channel falls back to unencrypted audio (the bot cannot "
        "decrypt DAVE frames in this stack); auto = advertise E2EE and hope the library works",
    )
    web_search_enabled: bool = Field(default=True, description="Allow server-side web-search grounding for public asks when local notes have no answer")
    web_evidence_enabled: bool = Field(default=True, description="Fetch the top web-search result pages and use their real page text/tables; attaches a source-table image when one is found")
    web_evidence_max_pages: int = Field(default=2, ge=0, le=3, description="How many search-result pages to fetch as source evidence; 0 disables page fetching")
    thinking_feed_enabled: bool = Field(default=False, description="Show a per-user dismissable thinking feed to the user the bot is answering (owner always gets the raw ephemeral feed); False hides thinking from everyone else")
    owner_thinking_feed: bool = Field(default=True, description="Stream the owner's live reasoning (raw) while ChaosX answers an owner surface: a live-edited DM for /admin ask, owner /ask and owner mentions. False disables the thinking feed for the owner entirely (Hoops 2026-09-24)")
    server_owner_name: str = Field(default="Hoops McCann", description="Display name of the Discord server owner")
    bot_maker_name: str = Field(default="Hoops McCann", description="Who made/maintains the ChaosX bot")
    main_dev_name: str = Field(default="Hoops McCann", description="Main developer of Chaos Redux")
    public_scripted_limit_per_hour: int = Field(default=20, ge=0, le=500)
    # Replaces public_prompt_max_chars (a 600-character refusal): a new name, so an old CHAOSX_PUBLIC_PROMPT_MAX_CHARS=600
    # left in a host .env is ignored instead of quietly bringing the refusal back.
    public_paste_max_chars: int = Field(
        default=12_000, ge=1000, le=50_000,
        description="How much of a member's message or pasted file reaches the model. Nothing is refused for its "
        "length: a longer paste keeps its beginning and end with the middle left out",
    )
    large_paste_warning_enabled: bool = Field(default=True, description="Give an automatic warning, a timeout and a chaos ladder penalty when a member deliberately feeds the bot a large paste unrelated to the mod, the tools or the server (also needs the auto soft-warning switch on)")
    large_paste_min_chars: int = Field(default=1500, ge=500, le=50_000, description="Pastes shorter than this are never judged for relevance")
    large_paste_timeout_minutes: int = Field(default=10, ge=0, le=1440, description="Timeout for an irrelevant large paste; 0 = warning and ladder penalty only")
    mention_ask_enabled: bool = Field(default=True, description="Allow direct @ChaosX mentions to act like public /ask; requires Discord Message Content Intent")
    auto_scan_enabled: bool = Field(default=True, description="Scan every new guild message with local rules, then use the public model for any posted auto-scan response")
    auto_scan_auto_answer_enabled: bool = Field(default=True, description="Allow auto-scan to route clearly in-domain questions plus local/catalog context through the public model")
    auto_scan_soft_warning_enabled: bool = Field(default=True, description="Allow auto-scan to route obvious rule problems through the public model for soft warnings")
    auto_scan_bot_topic_enabled: bool = Field(default=True, description="Allow auto-scan to route explicit ChaosX/the-bot conversation through the public model for dynamic banter")
    auto_scan_shadow_mode: bool = Field(default=False, description="Classify and log auto-scan actions without posting public replies")
    auto_scan_max_message_chars: int = Field(default=800, ge=80, le=4000)
    auto_scan_min_confidence: int = Field(default=100, ge=1, le=100)
    auto_scan_answer_limit_per_user_hour: int = Field(default=6, ge=0, le=100)
    auto_scan_warning_limit_per_user_hour: int = Field(default=3, ge=0, le=50)
    auto_scan_banter_limit_per_user_hour: int = Field(default=8, ge=0, le=100)
    auto_scan_notify_channel_id: Optional[int] = Field(default=None, description="Channel for auto-scan moderation notices; defaults to automation_reminder_channel_id")
    auto_scan_excluded_channel_ids: str = Field(default="", description="Comma-separated Discord channel/thread IDs ignored by auto-scan")
    auto_scan_answer_channel_ids: str = Field(
        default="",
        description="Comma-separated channel/thread IDs where ChaosX may answer without being mentioned or replied "
        "to. Empty = the channels already on duty (help center, issues, the banter channels). Everywhere else it "
        "only speaks when a message mentions it or replies to it.",
    )
    admin_context_message_limit: int = Field(default=120, ge=10, le=500, description="Max recent Discord messages /admin ask may fetch for explicit analysis requests")
    video_processing_enabled: bool = Field(default=True, description="Analyse video attachments and video links (sampled frames + speech transcript)")
    video_max_bytes: int = Field(default=40_000_000, ge=0, le=500_000_000, description="Max bytes of a video attachment/link to download and analyse")
    video_max_seconds: int = Field(default=300, ge=0, le=3600, description="Max video seconds analysed; longer clips are cut to this window")
    video_frame_count: int = Field(default=4, ge=0, le=8, description="Frames sampled per video for the vision model")
    video_frame_width: int = Field(default=768, ge=240, le=1600, description="Width of each sampled frame in pixels")
    video_max_processed_images: int = Field(default=6, ge=1, le=10, description="Total images (attachments + video frames) sent to the model per message")
    video_link_ytdlp_enabled: bool = Field(default=True, description="Use yt-dlp for platform video links (YouTube etc.) when the binary is available")
    context_attachment_enabled: bool = Field(default=True, description="Pull attachments from the replied-to message or recent channel messages when the ask itself carries none")
    context_attachment_lookback_messages: int = Field(default=10, ge=1, le=50, description="How many recent channel messages to scan for a context attachment")
    context_attachment_lookback_minutes: int = Field(default=120, ge=1, le=1440, description="Ignore context attachments older than this many minutes")
    context_attachment_guild_scan_enabled: bool = Field(default=True, description="Look for an already-sent attachment in other server channels when the request points at media")
    context_attachment_guild_channels: int = Field(default=25, ge=1, le=100, description="Max other channels scanned for an already-sent attachment")
    context_attachment_guild_messages: int = Field(default=20, ge=1, le=100, description="Messages read per channel during the server-wide attachment scan")
    context_attachment_guild_max_age_minutes: int = Field(default=360, ge=5, le=10080, description="Ignore server-wide attachments older than this many minutes")
    stt_enabled: bool = Field(default=True, description="Transcribe speech in videos/audio with the local speech model")
    stt_model: str = Field(default="base", description="Local faster-whisper model size (tiny|base|small|medium|large-v3)")
    stt_language: str = Field(default="en", description="Speech language hint; blank = auto-detect")
    stt_max_seconds: int = Field(default=180, ge=0, le=1800, description="Max seconds of audio transcribed per video")
    stt_timeout_seconds: int = Field(default=300, ge=10, le=1800, description="Hard cap for a single transcription run")

    @model_validator(mode="before")
    @classmethod
    def blank_optionals_to_none(cls, data):
        if isinstance(data, dict):
            for key in (
                "allowed_guild_id",
                "command_guild_id",
                "automation_reminder_channel_id",
                "content_dump_channel_id",
                "routine_posts_channel_id",
                "routine_release_channel_id",
                "announcements_channel_id",
                "community_event_ideas_channel_id",
                "access_reaction_channel_id",
                "access_reaction_message_id",
                "access_reaction_chaos_emoji_id",
                "access_reaction_member_role_id",
                "access_reaction_modder_role_id",
                "auto_scan_notify_channel_id",
                "focus_tree_repo",
                "focus_mcp_state_dir",
            ):
                if data.get(key) == "":
                    data[key] = None
        return data

    chaos_redux_repo: Path = Field(default=Path("/home/klim/projects/chaos_redux"))
    focus_tree_repo: Path | None = Field(default=None, description="Optional live mod checkout used to discover focus trees; defaults to chaos_redux_repo")
    focus_tree_graphs_enabled: bool = Field(default=True, description="Render public focus-tree graphs through HOI4 Agent Tools MCP")
    focus_mcp_command: str = Field(default="npx", description="Executable used to launch the HOI4 Agent Tools MCP server")
    focus_mcp_args: str = Field(default="-y hoi4-agent-tools@4.22.3", description="Shell-style arguments for the HOI4 Agent Tools MCP command")
    focus_mcp_config_path: Path = Field(default=Path("/home/klim/.config/hoi4-agent-tools/config.json"))
    focus_mcp_workspace_id: str = Field(default="", description="Optional exact HOI4 Agent Tools workspace ID")
    focus_mcp_workspace_name: str = Field(default="chaos_redux", description="Workspace ID or short name passed to every tool call when no exact ID is configured (4.x resolves a mod's folder or workspace name itself)")
    focus_mcp_state_dir: Path | None = Field(
        default=None,
        description=(
            "Optional persistent folder for the MCP server's analysis cache. Unset keeps every bot start on a "
            "disposable cache, which makes the first event-chain render after a restart several times slower."
        ),
    )
    focus_mcp_plugins: str = Field(
        default="",
        description=(
            "Comma-separated absolute paths of HOI4 Agent Tools plugin modules for the isolated config. "
            "Empty means the ChaosX plugin in the Chaos Redux vault (OBSIDIAN_VAULT_PATH/hoi4-agent-tools-plugin/chaosx-plugin.mjs)."
        ),
    )
    focus_mcp_timeout_seconds: int = Field(default=300, ge=30, le=900)
    focus_tree_max_graphs: int = Field(default=6, ge=1, le=20)
    focus_tree_review_scale: float = Field(default=1.0, ge=0.25, le=1.0)
    focus_tree_max_attachment_bytes: int = Field(default=8_000_000, ge=1024, le=25_000_000)
    event_chain_graphs_enabled: bool = Field(default=True, description="Attach MCP-rendered event-chain diagrams to event lookups")
    event_chain_max_depth: int = Field(default=2, ge=1, le=12)
    event_chain_max_nodes: int = Field(default=60, ge=1, le=240)
    event_chain_graphviz_command: str = Field(default="dot", min_length=1, max_length=256)
    event_chain_graphviz_dpi: int = Field(default=192, ge=96, le=300)
    scripted_gui_previews_enabled: bool = Field(default=True, description="Attach MCP-rendered offline scripted-GUI previews")
    reference_lookup_enabled: bool = Field(default=True, description="Answer /docs from the HOI4 Agent Tools documentation search (game docs and Paradox wiki)")
    ui_preview_enabled: bool = Field(default=True, description="Answer /preview type:Interface window with an MCP-rendered preview of any interface window")
    scripted_gui_max_previews: int = Field(default=2, ge=1, le=6)
    scripted_gui_preview_width: int = Field(default=1920, ge=320, le=3840)
    scripted_gui_preview_height: int = Field(default=1080, ge=200, le=2160)
    hermes_bin: Path = Field(default=Path("/home/klim/.local/bin/hermes"))
    hermes_profile: str = Field(default="chaos_redux")
    knowledge_refresh_log: Path = Field(
        default=Path.home() / "chaosx" / "knowledge-refresh.log",
        description="Log appended by chaosx-knowledge-refresh.sh; /admin sync and /admin reindex show its tail",
    )
    hermes_timeout_seconds: int = Field(default=900, ge=30, le=1800)
    admin_ask_timeout_seconds: int = Field(default=0, ge=0, le=86400, description="Max seconds for /admin ask Hermes runs; 0 disables the subprocess timeout")
    admin_ask_memory_turns: int = Field(default=5, ge=0, le=20, description="Previous /admin ask turns to inject for owner follow-up context; 0 disables follow-up memory")
    admin_ask_memory_keep_last: int = Field(default=20, ge=1, le=100, description="Stored /admin ask turns to retain per owner/channel/thread")
    reply_context_turns: int = Field(default=6, ge=0, le=20, description="Previous model-backed ChaosX reply-chain turns to inject when a user replies to a stored bot answer; 0 disables reply-chain context")
    reply_memory_keep_last: int = Field(default=0, ge=0, le=10000, description="Stored model-backed message asks to retain per guild/channel; 0 keeps all stored asks")
    ask_model: str = Field(default="deepseek-flash", description="Model override for broad ask commands")
    ask_provider: str = Field(default="deepseek", description="Provider override for broad ask commands")
    ask_reasoning_effort: str = Field(default="low", description="Reasoning effort for broad ask commands")
    operator_model: str = Field(default="deepseek-flash", description="Model override for protected autonomous server operations")
    operator_provider: str = Field(default="deepseek", description="Provider override for protected autonomous server operations")
    operator_reasoning_effort: str = Field(default="high", description="Reasoning effort for protected autonomous server operations")
    model_pricing: dict[str, dict[str, float]] = Field(
        default_factory=lambda: dict(DEFAULT_PRICING),
        description="Per-million-token USD price table: model -> {input, output}. JSON string via CHAOSX_MODEL_PRICING.",
    )
    cost_usage_path: Path = Field(
        default=Path("./data/cost_usage.json"),
        description="JSON file accumulating per-call token usage + estimated cost for self-awareness lookups.",
    )
    webhook_host: str = Field(default="127.0.0.1")
    webhook_port: int = Field(default=8787, ge=1, le=65535)
    github_webhook_secret: str = Field(default="", repr=False)
    webhook_public_base_url: str = Field(default="")
    db_path: Path = Field(default=Path("./chaosx.db"))
    tool_faults_enabled: bool = Field(default=True, description="Record HOI4 Agent Tools fault signatures (tool, version, call, codes; never arguments) for the owner-only /admin jobs action:faults")
    fault_reporter_path: str = Field(default="", description="The kit's .tools/report_fault.py; empty finds it in CHAOSX_EXTRA_KNOWLEDGE_ROOTS")
    fault_report_state_dir: Path | None = Field(default=None, description="Reporter workspace (settings, ledger); defaults to fault-reports beside the database")
    fault_report_auto: bool = Field(default=True, description="File tool faults upstream automatically (D-395), under the caps below; the owner commands stay for review and dismissal")
    fault_report_min_days: int = Field(default=3, ge=2, le=30, description="A tool fault is filed only after it occurred on this many separate UTC days")
    fault_report_daily_cap: int = Field(default=3, ge=0, le=3, description="At most this many new automatic filings a day; 0 stops automatic filing")
    share_usage_data: bool = Field(default=True, description="Send daily question totals (per category and outcome, no member text, names or ids) to the improvement loop (D-397)")
    usage_data_home: Path | None = Field(default=None, description="Folder of the improvement loop's settings.json and outbox; defaults to hoi4-agent beside the database")
    accounts_url: str = Field(default="https://api.hoi4factory.app/api/v1", description="HOI4 Factory accounts service base URL, for the shared setup state of members who linked Discord and turned sharing on (separate from the usage totals)")
    accounts_token_file: str = Field(default="/etc/hoi4-accounts-bot/token", description="The bot's service token for the accounts service, written by its install script; setup-aware help is off while it is unreadable")
    linked_fault_min_members: int = Field(default=3, ge=2, le=50, description="A Setup error signature from this many different linked members is recorded as a fault (count and signature only)")
    public_docs_enabled: bool = Field(default=True, description="Index docs.hoi4factory.app and each tool's README at its latest release as the public-docs knowledge root")
    public_docs_dir: Path | None = Field(default=None, description="Folder of the public-docs root; defaults to public-docs beside the database")
    assistant_host: str = Field(default="127.0.0.1", description="Bind address of the web assistant API (assistant/1); reached only by the accounts service on this host")
    assistant_port: int = Field(default=8789, ge=1, le=65535, description="Port of the web assistant API; the accounts service itself uses 8788")
    assistant_hourly_limit: int = Field(default=8, ge=0, le=1000, description="Web assistant messages per account per hour; keep it at or above the daily limit so the daily message (with the Discord invite) is the one users see; 0 turns the web chat off")
    assistant_daily_limit: int = Field(default=8, ge=0, le=5000, description="Web assistant messages per account per UTC day in the app and on the website (Discord is unlimited); 0 turns the web chat off")
    assistant_service_daily_cap: int = Field(default=800, ge=0, le=100000, description="Web assistant messages per UTC day for all accounts together (about $0.002 each on deepseek-flash); 0 turns the web chat off")
    public_docs_refresh_hours: int = Field(default=6, ge=1, le=168, description="How often the public docs are fetched again")
    github_repo: str = Field(default="hoopsmc/Chaos-Redux", description="GitHub repo for public /issue creation")
    self_update_repo: str = Field(default="hoopsmc/chaosx-discord-bot", description="GitHub repo whose main /admin jobs action:update fast-forwards to (its CI must be green)")
    idea_issues_enabled: bool = Field(default=True, description="When the owner moves a community idea to Planned, file one issue in github_repo that its author and voters follow; closed as completed moves the idea to In the mod")
    obsidian_vault_path: Path = Field(default=Path("/mnt/c/Users/klimp/Documents/Chaos Redux Vault"), description="Chaos Redux Obsidian/LLM wiki vault path")
    qoder_repowiki_path: Path | None = Field(default=None, description="Qoder repo-knowledge store root (e.g. .../knowledges/chaos_redux/master__en-US) indexed as an extra knowledge root")
    extra_knowledge_roots: str = Field(default="", description="Colon-separated name=/abs/path extra knowledge roots indexed as public tooling docs")
    memory_exclude_channels: str = Field(default="", description="Comma-separated channel ids whose messages never feed durable member memory")
    moderation_dry_run: bool = Field(default=True, description="Log moderation decisions without acting")
    moderator_channel_id: int = Field(default=1395464062367698977, description="Channel for unsure cases and ban approvals")
    help_center_channel_id: int = Field(
        default=1576569379028598914,
        description="#help-center: every question is answered without a mention; casual chat is redirected to #bot-spam",
    )
    issues_channel_id: int = Field(
        default=1490285093955309850,
        description="#issues: problem reports get a support answer without a mention, like #help-center",
    )
    sticky_panels_enabled: bool = Field(
        default=True,
        description="Keep the Report an issue panel as the newest message in #issues (sticky.py; re-posted after quiet)",
    )
    sticky_quiet_seconds: float = Field(
        default=90.0, description="Seconds of quiet in a sticky channel before the panel is re-posted at the bottom"
    )
    server_text_sync_enabled: bool = Field(
        default=True,
        description="Edit the managed #info posts (server_map.MANAGED_MESSAGES) on startup and daily when they differ",
    )
    commit_feed_enabled: bool = Field(
        default=True,
        description="Post default-branch commits from every ecosystem repo in #git-commits (commit_feed.py)",
    )
    commit_feed_channel_id: int = Field(default=1411735816975421640, description="#git-commits (opt-in channel)")
    commit_feed_repos: str = Field(
        default=commit_feed.DEFAULT_REPOS,
        description="Comma-separated owner/repo=Label list the commit feed follows; the label names the product",
    )
    commit_feed_poll_seconds: int = Field(default=300, ge=60, description="How often the commit feed polls GitHub")
    commit_feed_quiet_minutes: float = Field(
        default=10, ge=0, description="Hold a repo's new commits until it has been quiet this long, then post them together"
    )
    commit_feed_max_wait_minutes: float = Field(
        default=60, ge=0, description="Post held commits after this long even if the repo is still busy"
    )
    commit_feed_max_lines: int = Field(
        default=8, ge=1, le=25, description="Commit lines per repo in one post; the rest become '…and N earlier'"
    )
    social_feed_enabled: bool = Field(
        default=True,
        description="Mirror Hoops' posts from YouTube, Reddit, Bluesky and any RSS feed into #social-posts (social_feed.py)",
    )
    social_feed_channel_id: int = Field(default=1579787077665427506, description="#social-posts")
    social_feed_sources: str = Field(
        default=social_feed.DEFAULT_SOURCES,
        description="Comma-separated platform:key=Label sources the social feed follows "
        "(youtube:<channel id>, reddit:<username>, bluesky:<handle>, rss:<feed url>)",
    )
    social_feed_poll_seconds: int = Field(default=900, ge=300, description="How often the social feed polls its sources")
    social_feed_backfill: int = Field(
        default=20,
        ge=0,
        le=50,
        description="How many of a newly added source's newest posts to publish on its first poll (0 = only new ones)",
    )
    social_feed_body_chars: int = Field(
        default=400, ge=0, le=1500, description="Characters of each post's own text shown in its embed"
    )
    reddit_client_id: str = Field(
        default="", description="Reddit 'script' app client id for app-only OAuth (reddit:<username> social sources)"
    )
    reddit_client_secret: str = Field(default="", repr=False, description="Reddit app secret")
    reddit_user_agent: str = Field(
        default="ChaosX/1.0 (by /u/KlimPaskov)", description="User-Agent Reddit asks clients to identify themselves with"
    )
    auto_issue_enabled: bool = Field(
        default=True,
        description="After a support answer, check whether the member reported a bug or an idea and file an issue "
        "for it (issue_drafts.py); issue_drafts_auto_file decides whether the bot files it itself",
    )
    issue_drafts_enabled: bool = Field(
        default=True,
        description="Member reports (messages and /report) become GitHub issues; false turns the whole feature off",
    )
    issue_drafts_auto_file: bool = Field(
        default=True,
        description="File a recognised report as a GitHub issue right away (Hoops, 2026-12-24); false posts it to the "
        "review channel for the owner's File click instead",
    )
    issue_drafts_channel_id: int = Field(
        default=0,
        description="Private channel that logs every issue the bot wrote, and where a failed filing waits for the "
        "owner's File, Edit or Discard; 0 keeps the whole feature off",
    )
    issue_drafts_member_daily_cap: int = Field(
        default=3, ge=0, le=50, description="Issue drafts per member per UTC day"
    )
    issue_drafts_daily_cap: int = Field(
        default=20, ge=0, le=500, description="Issue drafts per UTC day for all members together"
    )
    issue_drafts_routes: str = Field(
        default=issue_drafts.DEFAULT_ROUTES,
        description="Comma-separated project=owner/repo routing table for issue drafts (keys: issue_drafts.COVERS)",
    )
    banter_channel_ids: str = Field(
        default="1396551514469699765",
        description="Comma-separated channels where ChaosX answers casual chat freely, without a mention or a question",
    )
    banter_hour_limit: int = Field(
        default=10,
        description="Hidden hourly cap on casual/banter replies per member outside banter channels. 0 disables it.",
    )
    chat_gate_enabled: bool = Field(
        default=True,
        description=(
            "Deterministic casual-reply gates: repeat coalescing, one model call per identical line, a "
            "minimum gap between replies, one reply per N member messages, and a silent troll cooldown."
        ),
    )
    chat_reply_gap_seconds: int = Field(
        default=25,
        ge=0,
        le=3600,
        description="Minimum gap between two casual ChaosX replies in the same channel",
    )
    chat_reply_one_in: int = Field(
        default=3,
        ge=1,
        le=20,
        description="Casual chat: answer at most one message in every N sent by the same member",
    )
    chat_repeat_window_seconds: int = Field(
        default=180,
        ge=10,
        le=3600,
        description="How long the same normalised message from a member counts as already answered",
    )
    chat_troll_cooldown_seconds: int = Field(
        default=900,
        ge=60,
        le=86400,
        description="Silent cooldown applied to a member who is only repeating, flooding or insulting",
    )
    chat_flood_messages: int = Field(
        default=6,
        ge=2,
        le=60,
        description="Messages inside one minute that count as a flood for the troll cooldown",
    )
    community_notes_enabled: bool = Field(default=True, description="Write approved public suggestions/event ideas to the Chaos Redux vault")
    community_event_specs_folder: str = Field(default="Events/Event Specs", description="Vault-relative folder for approved community event idea specs")
    community_suggestions_folder: str = Field(default="Planning/Community Suggestions", description="Vault-relative folder for approved community suggestion notes")
    community_event_ideas_channel_id: Optional[int] = Field(default=1395464994639839356, description="Discord forum/text channel for approved /event-idea posts; blank disables auto-posting")
    automation_reminder_channel_id: Optional[int] = Field(default=1395464062367698977, description="Discord channel for automation reminders/digests")
    rules_channel_id: Optional[int] = Field(default=1395464062367698974, description="Discord #rules channel whose announcements the bot learns for rule questions and soft warnings")
    content_dump_channel_id: Optional[int] = Field(default=1516054706286235768, description="Discord channel for weekly image-led content dumps")
    routine_posts_channel_id: Optional[int] = Field(default=1516054706286235768, description="Discord channel for autonomous routine posts (weekly dev digest)")
    routine_release_channel_id: Optional[int] = Field(default=None, description="Discord channel for autonomous release announcements; blank reuses routine_posts_channel_id")
    announcements_channel_id: Optional[int] = Field(default=1395467364916662392, description="Discord announcements channel where owner-requested announcements are posted")
    routine_posts_enabled: bool = Field(default=True, description="Master switch for autonomous routine posts (weekly dev digest + release announcements)")
    dev_digest_weekday: int = Field(default=0, ge=0, le=6, description="Weekday for the weekly dev digest post (0=Monday)")
    dev_digest_hour_utc: int = Field(default=12, ge=0, le=23, description="UTC hour for the weekly dev digest post")
    intel_digest_weekday: int = Field(default=6, ge=0, le=6, description="Weekday for the private server-intel digest DM (0=Monday)")
    intel_digest_hour_utc: int = Field(default=18, ge=0, le=23, description="UTC hour for the private server-intel digest DM")
    playtest_reminder_lead_minutes: int = Field(default=30, ge=5, le=240, description="How long before a playtest the reminder post goes out")
    playtest_result_grace_minutes: int = Field(default=10, ge=0, le=240, description="How long after a playtest window to ask for results")
    activity_rollup_tick_seconds: int = Field(
        default=600, ge=120, le=3600,
        description="How often the chaos-tier activity rollup folds new archive messages in",
    )
    tier_up_posts_enabled: bool = Field(
        default=True,
        description="Post a written congratulation when a member reaches a new chaos tier",
    )
    tier_up_channel_id: int = Field(
        default=0,
        description="Channel for tier-up congratulations (0 = the banter channel)",
    )
    tier_roles_enabled: bool = Field(
        default=True,
        description="Give each member a coloured chaos-tier role (the mod's tier colours)",
    )
    never_mention_user_ids: list[int] = Field(
        default_factory=list,
        description=(
            "Members the bot must never name in its own writing (digest, release posts, tier-up posts). "
            "Their activity still counts in the numbers; only the name is withheld."
        ),
    )
    never_mention_names: list[str] = Field(
        default_factory=list,
        description="Display names scrubbed from generated posts, as a last line of defence.",
    )
    chaosx_role_color: int = Field(
        default=0xD6453C,
        description=(
            "Colour applied to the bot's own role (ChaosX) on each roles pass, so the bot always shows "
            "the mod's red. 0 disables it (Hoops 2026-09-23: 'it should use the red color by default')."
        ),
    )
    owner_title: str = Field(
        default=(
            "The One and Only, First of His Name, Creator of Everything, Sovereign of the Chaos Ladder"
        ),
        description=(
            "The owner's member title. Deliberately over-the-top royalty, because he is the creator of "
            "everything (Hoops 2026-09-23); it is never model-generated, so it cannot drift."
        ),
    )
    idle_banter_excluded_ids: list[int] = Field(
        default_factory=lambda: [110546365032968192],  # Holly — never a banter target (Hoops, 2026-09-23)
        description="Members idle banter must never target (the owner is always excluded in code as well)",
    )
    tooling_sync_enabled: bool = Field(
        default=True,
        description=(
            "Pull the tooling knowledge roots (Agentic HOI4 Modding, Agent Tools, Live Tools, Agentic Setup, portraits) "
            "from their branches and re-index the changed roots. Turn off to leave the clones alone."
        ),
    )
    tooling_sync_interval_minutes: int = Field(
        default=20, ge=5, le=720, description="How often to fetch the tooling knowledge roots"
    )
    bot_spam_banter_enabled: bool = Field(
        default=True,
        description=(
            "Occasional spontaneous banter in #bot-spam, started by the bot and aimed at recently active members. "
            "Only ever posts in bot_spam_banter_channel_id and never pings."
        ),
    )
    bot_spam_banter_channel_id: int = Field(
        default=1396551514469699765, description="#bot-spam — the only channel spontaneous banter may post in"
    )
    bot_spam_banter_source_channels: str = Field(
        default="1525485352742031400,1395459672055480344,1396551514469699765",
        description=(
            "Comma-separated channels (#off-topic, #jazz-and-conversation, #bot-spam) read for recent activity and "
            "topics. Only public messages, only the last few hours, and only as bounded context."
        ),
    )
    bot_spam_banter_min_gap_minutes: int = Field(
        default=180, ge=30, le=1440, description="Minimum gap between spontaneous banter posts"
    )
    bot_spam_banter_max_per_day: int = Field(default=3, ge=1, le=12, description="Daily cap on spontaneous banter posts")
    bot_spam_banter_quiet_hours: str = Field(
        default="23-10", description="Local-server hours (UTC) when no banter starts, e.g. 23-10"
    )
    bot_spam_banter_target_cooldown_hours: int = Field(
        default=48, ge=1, le=720, description="How long before the same member can be the subject of banter again"
    )
    idle_banter_enabled: bool = Field(
        default=False,
        description="Idle banter: bot may open a conversation in the banter channel after real silence. Off by default (Hoops 2026-09-23).",
    )
    idle_banter_channel_id: int = Field(
        default=1395459672055480344, description="#jazz-and-conversation — the only channel idle banter may post in"
    )
    idle_banter_shadow: bool = Field(
        default=True,
        description="Idle banter shadow mode: log what it would post without posting anything",
    )
    idle_banter_silence_minutes: int = Field(default=45, ge=15, le=360, description="Required silence before an idle banter post")
    idle_banter_max_per_day: int = Field(default=3, ge=1, le=12, description="Daily cap on idle banter posts")
    idle_banter_min_gap_minutes: int = Field(default=180, ge=30, le=1440, description="Minimum gap between idle banter posts")
    routine_posts_tick_seconds: int = Field(default=600, ge=60, le=3600, description="How often the bot checks whether a routine post is due")
    release_check_interval_hours: int = Field(default=6, ge=1, le=48, description="How often to check for a new mod version/GitHub release")
    access_reaction_channel_id: Optional[int] = Field(default=1396027815786188890, description="Info channel for the access reaction-role message")
    access_reaction_message_id: Optional[int] = Field(default=1526508030886154331, description="Message whose reactions control community access roles")
    access_reaction_chaos_emoji_id: Optional[int] = Field(default=1525495423949864960, description="Custom Chaos Redux logo emoji ID for the community-only role")
    access_reaction_chaos_emoji_name: str = Field(default="chaosx_logo", description="Custom Chaos Redux logo emoji name")
    access_reaction_mod_emoji: str = Field(default="💻", description="Unicode computer emoji for mod-development access")
    access_reaction_member_role_id: Optional[int] = Field(default=1526507892310675539, description="Role granted for Chaos Redux community access")
    access_reaction_modder_role_id: Optional[int] = Field(default=1526507893837529138, description="Role granted for mod-development access")
    jam_role_id: int = Field(
        default=0,
        description=(
            "Grant 'Interest · Modding jams' to new members on join. Off (0): members who joined before 2026-11-29 "
            "got it once; new members opt in through onboarding or Channels & Roles (Hoops 2026-11-29)."
        ),
    )
    default_access_roles_enabled: bool = Field(
        default=True,
        description="Grant the community (Member) and mod-development (Modder) roles to every new member automatically",
    )

    @model_validator(mode="after")
    def default_allowed_guild_to_command_guild(self):
        if self.allowed_guild_id is None and self.command_guild_id is not None:
            self.allowed_guild_id = self.command_guild_id
        return self

    @field_validator("discord_token")
    @classmethod
    def token_not_placeholder(cls, value: str) -> str:
        if value.strip() in {"", "changeme", "paste-token-here"}:
            return ""
        return value.strip()

    @field_validator("hermes_profile")
    @classmethod
    def profile_is_simple(cls, value: str) -> str:
        value = value.strip()
        if not value.replace("_", "").replace("-", "").isalnum():
            raise ValueError("Hermes profile may contain only letters, numbers, dash, underscore")
        return value

    @field_validator("ask_reasoning_effort", "operator_reasoning_effort")
    @classmethod
    def reasoning_effort_is_supported(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
        if value not in allowed:
            raise ValueError(f"reasoning effort must be one of {sorted(allowed)}")
        return value


def load_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
