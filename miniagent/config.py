"""Configuration: prompts, tool schemas, and the server config live in files.

The **system prompt** is policy text you tune constantly. The **tool schemas**
are the JSON the model reads to decide what it can call. **config/server.json**
holds the server's own settings: bind address, providers, Google, Gmail, and
the web search and browser tool blocks.

No file is allowed to fail silently: a missing or malformed file raises
`ConfigError` so a run never quietly uses stale built-in defaults.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Everything is resolved from the project root, so the CLI works from any cwd.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
# Each agent keeps its policy and its run record together under agents/:
#   agents/<agent>/system_prompt.md   what that agent is told
#   agents/<agent>/worklog/           what it did, one JSONL file per run
AGENTS_DIR = PROJECT_ROOT / "agents"
# Per-user runtime data: documents, memory, transcripts, uploads, chats, gmail.
USERS_DATA_ROOT = PROJECT_ROOT / "users"
DEFAULT_PROMPT_PATH = AGENTS_DIR / "franky" / "system_prompt.md"
DEFAULT_TOOLS_PATH = PROJECT_ROOT / "config" / "tools.json"
# The loop's own cap when an agent profile sets no budget. Profiles own the
# real numbers now (`agents/<name>/agent.json`).
DEFAULT_MAX_STEPS = 50
# Server-wide deployment values (LAN address, host names, provider endpoints,
# credentials, tool settings) live in one gitignored file. `sample.server.json`
# documents the shape; `server.json` is the copy this machine actually uses.
# See `config/README.md` for the full field list and rules.
SERVER_CONFIG_PATH = PROJECT_ROOT / "config" / "server.json"

# The model providers this harness knows how to talk to. Each is an
# OpenAI-compatible endpoint that differs only in its defaults, so a provider is
# a block in server.json plus a branch in `app._connect` — not a new class.
# `provider.main` names the block in use, like `tools.websearch.provider`.
KNOWN_PROVIDERS = ("ollama", "openai", "strata", "opencode")

# A shared group name becomes a folder under groups/<group>/ at the repo root.
# A member is a user id. Both use the same safe lowercase shape as user ids.
GROUP_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class ConfigError(RuntimeError):
    """A configuration file is missing, unreadable, or malformed."""


@dataclass(frozen=True)
class ServerSettings:
    """Where this deployment listens, and how browsers reach it."""

    host: str | None = None
    port: int | None = None
    allow_hosts: tuple[str, ...] = ()
    context_tokens: int | None = None
    # The reasoning level new sessions of every user start at, unless their
    # own record overrides it (see users.json's `reasoning_effort`). One of
    # Qwen4's four template levels; absent keeps the code default, `low`.
    reasoning_effort: str | None = None
    # Minutes after any chat turn ends before background model calls
    # (Gmail triage, knowledge extraction, cron) may start. 0 disables.
    quiet_minutes: int = 15
    # Seconds the typing dots show before each first-sign-in welcome message.
    # 0 sends the messages back to back.
    welcome_delay: float = 0.5


@dataclass(frozen=True)
class ProviderSettings:
    """One provider block: an endpoint, the model on it, and its key."""

    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None


@dataclass(frozen=True)
class GoogleSettings:
    """The Google OAuth client and redirect for sign-in and Gmail."""

    client_id: str | None = None
    client_secret: str | None = None
    redirect: str | None = None


@dataclass(frozen=True)
class GmailSearchSettings:
    """Limits for the `gmail_search` tool.

    `max_results` is the highest number of messages one call may return;
    `body_chars` caps each message's cleaned body excerpt.
    """

    max_results: int = 10
    body_chars: int = 400


@dataclass(frozen=True)
class GmailAttachmentSettings:
    """Limits for the `gmail_attachment` tool.

    `max_mb` is the largest single attachment the tool downloads, in MB.
    """

    max_mb: int = 10


@dataclass(frozen=True)
class GmailSettings:
    """Gmail poller settings: legacy owner, poll interval and OAuth redirect.

    Each signed-in user connects their own mailbox now, so `user` only names
    the owner of an old single-mailbox token file (absent means the operator).
    `poll` is a duration like `5m`; absent means every 5 minutes. `triage` is
    the model pass interval like `2h`; absent means every 2 hours. `redirect`
    is the registered `/gmail/google` URI; absent rebuilds it from the Google
    client's redirect origin. `search` tunes the on-demand search tool;
    `attachment` tunes attachment downloads.
    """

    user: str | None = None
    poll: str | None = None
    triage: str | None = None
    redirect: str | None = None
    search: GmailSearchSettings = field(default_factory=GmailSearchSettings)
    attachment: GmailAttachmentSettings = field(
        default_factory=GmailAttachmentSettings)


@dataclass(frozen=True)
class EmbedSettings:
    """Optional embeddings endpoint for knowledge ranking.

    Off by default: ranking is keyword-only until `enabled` is true and both
    `base_url` and `model` are set. Any failure falls back to keywords.
    """

    enabled: bool = False
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None


@dataclass(frozen=True)
class ExtractSettings:
    """Optional separate chat model for knowledge extraction.

    `provider` names a provider block to take defaults from; `base_url`,
    `model` and `api_key` override that block. With all four fields empty,
    extraction reuses the main chat provider.
    """

    provider: str | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None

    @property
    def configured(self) -> bool:
        return any((self.provider, self.base_url, self.model, self.api_key))


@dataclass(frozen=True)
class GroupSettings:
    """One shared knowledge group from `knowledge.groups`.

    `name` is an arbitrary display name. `key` is the safe lowercase id derived
    from the name; it names the folder under `groups/<key>/` (with `documents/`
    and `knowledge/`) and the `group/entry` id prefix. `type` is optional
    metadata such as "family".
    """

    name: str
    type: str = ""
    users: tuple[str, ...] = ()
    key: str = ""

    @property
    def label(self) -> str:
        return f"{self.name} ({self.type})" if self.type else self.name


@dataclass(frozen=True)
class KnowledgeSettings:
    """Scheduled knowledge extraction and prompt injection.

    Extraction is checkpointed per chat and runs only after a chat has been
    idle, at startup, or on the daily pass. No model call happens during a
    turn. `daily_at` is 24-hour ``HH:MM``; an empty string disables that pass.
    """

    idle_minutes: int = 5
    startup_catchup: bool = True
    daily_at: str = "03:00"
    verify_day: str = "sunday"
    # Weekly no-model pass that removes the files of deleted chats whose
    # knowledge extraction is done. `cleanup_day` empty disables it.
    cleanup_day: str = "sunday"
    cleanup_at: str = "03:00"
    # Also remove duplicate active knowledge entries and exact duplicate
    # records/aliases during the weekly cleanup pass.
    cleanup_dedupe: bool = True
    verify_web: bool = True
    verify_checks: bool = True
    verify_max_steps: int = 6
    verify_max_entries: int = 100
    worklog: bool = True
    # Shared group knowledge. Empty keeps knowledge personal only. A member's
    # injection includes every group they are in, and writes can be tagged
    # with one of those groups.
    groups: tuple[GroupSettings, ...] = ()
    extract: ExtractSettings = field(default_factory=ExtractSettings)
    embed: EmbedSettings = field(default_factory=EmbedSettings)


@dataclass(frozen=True)
class TodoSettings:
    """Universal to-do lists: REST API, widget and agent tools.

    `enabled` turns the `/api/todo/*` routes and the todo tools off.
    `db_path` overrides the default `todo/todos.db` (relative paths resolve
    from the project root).
    """

    enabled: bool = True
    db_path: str | None = None


@dataclass(frozen=True)
class RemindersSettings:
    """Chat reminder tool settings."""

    default_time: str = "09:00"
    push: bool = True


@dataclass(frozen=True)
class UserPromptSettings:
    """Per-user behavior prompt appended to the main chat system prompt.

    `enabled` turns the injection off; `max_chars` caps how much of
    `users/<user>/user_prompt.md` is appended.
    """

    enabled: bool = True
    max_chars: int = 2000


@dataclass(frozen=True)
class PagesSettings:
    """Built web pages: per-user static files served at `/pages/<path>`."""

    enabled: bool = True


@dataclass(frozen=True)
class SkillsSettings:
    """Skill system settings. `enabled` turns every skill tool off; each skill
    has its own on/off switch beside it.

    `swim_distance_unit` is the unit of the raw `<DistanceMeters>` lap values
    the watch exports: "meters" (default) or "yards". With "yards" the
    swim-record path stores the raw number as `distance_yards` and derives
    `distance_meters = round(yards * 0.9144)`.
    """

    enabled: bool = True
    swim: bool = True
    swim_distance_unit: str = "meters"


@dataclass(frozen=True)
class PokerSettings:
    """Online multiplayer poker at `/poker/` (single player stays browser only).

    `max_seats` is the number of seats at the one shared table. `top_up` is
    the balance a busted player gets back, `0` to turn top-ups off.
    """

    enabled: bool = True
    sb: int = 2
    bb: int = 4
    start_stack: int = 10000
    top_up: int = 10000
    max_seats: int = 6
    min_players: int = 2
    turn_seconds: int = 60
    hand_delay_seconds: int = 5
    redirect: str | None = None


@dataclass(frozen=True)
class ReadDocumentSettings:
    """Limits for the `read_document` tool.

    `max_chars` caps one call's returned text; `max_pages` caps how many
    pages one call reads. Both stay under the toolbox output cap (10000).
    """

    max_chars: int = 10000
    max_pages: int = 20


@dataclass(frozen=True)
class SmbSettings:
    """Settings for the SMB file-share tools.

    Credential files live in each user's own `users/<user>/secrets/smb/`
    folder. Only admin users get the `smb` tool. `allow_write` turns the
    write and update actions on or off; read and list stay on.
    """

    enabled: bool = False
    max_read_chars: int = 10000
    max_file_mb: int = 10
    timeout_seconds: int = 30
    allow_write: bool = True
    allow_delete: bool = True


@dataclass(frozen=True)
class ToolsSettings:
    """The `tools` blocks from config/server.json, still unparsed.

    Each tool's own config module validates its block, so the tool stays
    workable on its own. A missing or empty block means the tool is not set up.
    """

    websearch: dict[str, Any] | None = None
    browser: dict[str, Any] | None = None
    read_document: ReadDocumentSettings = field(
        default_factory=ReadDocumentSettings)
    smb: SmbSettings = field(default_factory=SmbSettings)
    # Back up files removed by `delete_file` in `trashcan/<user>/`.
    trashcan: bool = True


@dataclass(frozen=True)
class ServerConfig:
    """Values from config/server.json, the server's one settings file.

    Every field is optional: a missing file, or a missing key, means "use the
    generic default". An existing but malformed file raises `ConfigError`, so a
    typo is never silently ignored.
    """

    server: ServerSettings = field(default_factory=ServerSettings)
    main_provider: str | None = None
    providers: dict[str, ProviderSettings] = field(default_factory=dict)
    google: GoogleSettings = field(default_factory=GoogleSettings)
    gmail: GmailSettings = field(default_factory=GmailSettings)
    knowledge: KnowledgeSettings = field(default_factory=KnowledgeSettings)
    reminders: RemindersSettings = field(default_factory=RemindersSettings)
    todo: TodoSettings = field(default_factory=TodoSettings)
    user_prompt: UserPromptSettings = field(default_factory=UserPromptSettings)
    pages: PagesSettings = field(default_factory=PagesSettings)
    skills: SkillsSettings = field(default_factory=SkillsSettings)
    poker: PokerSettings = field(default_factory=PokerSettings)
    tools: ToolsSettings = field(default_factory=ToolsSettings)

    def provider_settings(self, name: str | None = None) -> ProviderSettings:
        """The block for `name` (default: the selected one), or empty settings."""
        return self.providers.get(
            name or self.main_provider or "ollama", ProviderSettings()
        )


def load_server_config(path: str | Path | None = None) -> ServerConfig:
    """Read config/server.json, or return empty settings when it is absent."""
    target = Path(path) if path is not None else SERVER_CONFIG_PATH
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ServerConfig()
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{target} is not valid JSON: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"could not read {target}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{target} must contain a JSON object")

    server = _settings_section(raw, "server", target,
                               ("host", "port", "allow_hosts", "context_tokens",
                                "reasoning_effort", "quiet_minutes",
                                "welcome_delay"))
    provider_block = _settings_section(
        raw, "provider", target, ("main", *KNOWN_PROVIDERS))
    google = _settings_section(raw, "google", target,
                               ("client_id", "client_secret", "redirect"))
    gmail = _settings_section(raw, "gmail", target,
                              ("user", "poll", "triage", "redirect",
                               "search", "attachment"))
    gmail_search_block = _settings_section(
        gmail, "search", target, ("max_results", "body_chars"))
    gmail_search_max = _optional_int(
        gmail_search_block, "max_results", "gmail.search", target,
        minimum=1, maximum=50)
    gmail_search_body = _optional_int(
        gmail_search_block, "body_chars", "gmail.search", target,
        minimum=50, maximum=4000)
    gmail_search = GmailSearchSettings(
        max_results=10 if gmail_search_max is None else gmail_search_max,
        body_chars=400 if gmail_search_body is None else gmail_search_body,
    )
    gmail_attachment_block = _settings_section(
        gmail, "attachment", target, ("max_mb",))
    gmail_attachment_max = _optional_int(
        gmail_attachment_block, "max_mb", "gmail.attachment", target,
        minimum=1, maximum=100)
    gmail_attachment = GmailAttachmentSettings(
        max_mb=10 if gmail_attachment_max is None else gmail_attachment_max)
    knowledge_block = _settings_section(
        raw, "knowledge", target,
        ("idle_minutes", "startup_catchup", "daily_at", "verify_day",
         "cleanup_day", "cleanup_at", "cleanup_dedupe", "verify_web",
         "verify_checks",
         "verify_max_steps", "verify_max_entries", "worklog", "groups",
         "extract", "embed"))
    extract_block = _settings_section(
        knowledge_block, "extract", target,
        ("_comment", "provider", "base_url", "model", "api_key"))
    extract_provider = _optional_str(extract_block, "provider",
                                     "knowledge.extract", target)
    extract = ExtractSettings(
        provider=extract_provider,
        base_url=_optional_str(extract_block, "base_url",
                               "knowledge.extract", target),
        model=_optional_str(extract_block, "model", "knowledge.extract",
                            target),
        api_key=_optional_str(extract_block, "api_key", "knowledge.extract",
                              target),
    )
    embed_block = _settings_section(knowledge_block, "embed", target,
                                    ("enabled", "base_url", "model", "api_key"))
    embed = EmbedSettings(
        enabled=_bool_setting(embed_block, "enabled", "knowledge.embed",
                              target, False),
        base_url=_optional_str(embed_block, "base_url", "knowledge.embed",
                               target),
        model=_optional_str(embed_block, "model", "knowledge.embed", target),
        api_key=_optional_str(embed_block, "api_key", "knowledge.embed",
                              target),
    )
    if embed.enabled and not (embed.base_url and embed.model):
        raise ConfigError(
            f"{target}: knowledge.embed needs base_url and model when enabled")
    groups_block = knowledge_block.get("groups")
    groups = _parse_groups(groups_block, target)
    verify_max_steps = _optional_int(
        knowledge_block, "verify_max_steps", "knowledge", target,
        minimum=1, maximum=20)
    verify_max_entries = _optional_int(
        knowledge_block, "verify_max_entries", "knowledge", target,
        minimum=1, maximum=500)
    todo_block = _settings_section(raw, "todo", target,
                                   ("enabled", "db_path"))
    todo = TodoSettings(
        enabled=_bool_setting(todo_block, "enabled", "todo", target, True),
        db_path=_optional_str(todo_block, "db_path", "todo", target),
    )
    reminders_block = _settings_section(
        raw, "reminders", target, ("default_time", "push"))
    reminders_time = _clock_setting(reminders_block, "default_time",
                                    "reminders", target, "09:00")
    if not reminders_time:
        raise ConfigError(f"{target}: reminders.default_time must be HH:MM")
    user_prompt_block = _settings_section(
        raw, "user_prompt", target, ("enabled", "max_chars"))
    user_prompt_chars = _optional_int(
        user_prompt_block, "max_chars", "user_prompt", target,
        minimum=100, maximum=10000)
    user_prompt = UserPromptSettings(
        enabled=_bool_setting(user_prompt_block, "enabled", "user_prompt",
                              target, True),
        max_chars=(2000 if user_prompt_chars is None else user_prompt_chars),
    )
    pages_block = _settings_section(raw, "pages", target, ("enabled",))
    pages = PagesSettings(
        enabled=_bool_setting(pages_block, "enabled", "pages", target, True))
    skills_block = _settings_section(raw, "skills", target, ("enabled", "swim"))
    swim_block = _settings_section(skills_block, "swim", target,
                                   ("enabled", "distance_unit"))
    skills = SkillsSettings(
        enabled=_bool_setting(skills_block, "enabled", "skills", target, True),
        swim=_bool_setting(swim_block, "enabled", "skills.swim", target, True),
        swim_distance_unit=_swim_distance_unit(swim_block, target),
    )
    poker_block = _settings_section(
        raw, "poker", target,
        ("enabled", "sb", "bb", "start_stack", "top_up", "max_seats",
         "min_players", "turn_seconds", "hand_delay_seconds", "redirect"))
    poker = PokerSettings(
        enabled=_bool_setting(poker_block, "enabled", "poker", target, True),
        sb=_int_setting(poker_block, "sb", "poker", target, 2, minimum=1),
        bb=_int_setting(poker_block, "bb", "poker", target, 4, minimum=1),
        start_stack=_int_setting(poker_block, "start_stack", "poker", target,
                                 10000, minimum=1),
        top_up=_int_setting(poker_block, "top_up", "poker", target, 10000,
                            minimum=0),
        max_seats=_int_setting(poker_block, "max_seats", "poker", target, 6,
                               minimum=2),
        min_players=_int_setting(poker_block, "min_players", "poker",
                                 target, 2, minimum=2),
        turn_seconds=_int_setting(poker_block, "turn_seconds", "poker",
                                  target, 60, minimum=0),
        hand_delay_seconds=_int_setting(poker_block, "hand_delay_seconds",
                                        "poker", target, 5, minimum=0),
        redirect=_optional_str(poker_block, "redirect", "poker", target),
    )
    if poker.bb < poker.sb:
        raise ConfigError(f"{target}: poker.bb must be at least poker.sb")
    if poker.min_players > poker.max_seats:
        raise ConfigError(
            f"{target}: poker.min_players must not exceed poker.max_seats")
    tools_block = _settings_section(raw, "tools", target,
                                    ("websearch", "browser", "read_document",
                                     "smb", "trashcan"))
    read_document_block = _settings_section(
        tools_block, "read_document", target, ("max_chars", "max_pages"))
    read_document_chars = _optional_int(
        read_document_block, "max_chars", "tools.read_document", target,
        minimum=500, maximum=20000)
    read_document_pages = _optional_int(
        read_document_block, "max_pages", "tools.read_document", target,
        minimum=1, maximum=100)
    read_document = ReadDocumentSettings(
        max_chars=10000 if read_document_chars is None else read_document_chars,
        max_pages=20 if read_document_pages is None else read_document_pages,
    )
    smb_block = _settings_section(
        tools_block, "smb", target,
        ("enabled", "max_read_chars", "max_file_mb", "timeout_seconds",
         "allow_write", "allow_delete"))
    smb_chars = _optional_int(
        smb_block, "max_read_chars", "tools.smb", target,
        minimum=500, maximum=20000)
    smb_file_mb = _optional_int(
        smb_block, "max_file_mb", "tools.smb", target,
        minimum=1, maximum=100)
    smb_timeout = _optional_int(
        smb_block, "timeout_seconds", "tools.smb", target,
        minimum=5, maximum=300)
    smb = SmbSettings(
        enabled=_bool_setting(smb_block, "enabled", "tools.smb", target,
                              False),
        max_read_chars=10000 if smb_chars is None else smb_chars,
        max_file_mb=10 if smb_file_mb is None else smb_file_mb,
        timeout_seconds=30 if smb_timeout is None else smb_timeout,
        allow_write=_bool_setting(smb_block, "allow_write", "tools.smb",
                                  target, True),
        allow_delete=_bool_setting(smb_block, "allow_delete", "tools.smb",
                                   target, True),
    )
    _reject_unknown(
        raw, ("server", "provider", "google", "gmail", "knowledge",
              "reminders", "todo", "user_prompt", "pages", "skills",
              "poker", "tools"),
        target)

    # Every provider block stays in the file, credentials included; only
    # `provider.main` picks the one in use, so switching backends is a one-value
    # edit rather than commenting blocks in and out.
    providers: dict[str, ProviderSettings] = {}
    for name in KNOWN_PROVIDERS:
        if name not in provider_block:
            continue
        block = _settings_section(provider_block, name, target,
                                  ("base_url", "model", "api_key"))
        providers[name] = ProviderSettings(
            base_url=_optional_str(block, "base_url", f"provider.{name}",
                                   target),
            model=_optional_str(block, "model", f"provider.{name}", target),
            api_key=_optional_str(block, "api_key", f"provider.{name}",
                                  target),
        )

    main_provider = _optional_str(provider_block, "main", "provider", target)
    if main_provider is not None:
        if main_provider not in KNOWN_PROVIDERS:
            raise ConfigError(
                f"{target}: unknown provider.main {main_provider!r}. "
                f"Known: {', '.join(KNOWN_PROVIDERS)}")
        if main_provider not in providers:
            raise ConfigError(
                f"{target}: no provider.{main_provider} block to configure it")
    if extract.provider is not None:
        if extract.provider not in KNOWN_PROVIDERS:
            raise ConfigError(
                f"{target}: unknown knowledge.extract.provider "
                f"{extract.provider!r}. Known: {', '.join(KNOWN_PROVIDERS)}")
        if extract.provider not in providers:
            raise ConfigError(
                f"{target}: no provider.{extract.provider} block to configure "
                f"knowledge.extract")

    return ServerConfig(
        server=ServerSettings(
            host=_optional_str(server, "host", "server", target),
            port=_optional_int(server, "port", "server", target,
                               minimum=0, maximum=65535),
            allow_hosts=_str_list(server, "allow_hosts", "server", target),
            context_tokens=_optional_int(server, "context_tokens", "server",
                                         target, minimum=0),
            reasoning_effort=_optional_effort(server, "server", target),
            quiet_minutes=_int_setting(server, "quiet_minutes", "server",
                                       target, 15, minimum=0),
            welcome_delay=_number_setting(server, "welcome_delay", "server",
                                          target, 0.5, minimum=0),
        ),
        main_provider=main_provider,
        providers=providers,
        google=GoogleSettings(
            client_id=_optional_str(google, "client_id", "google", target),
            client_secret=_optional_str(google, "client_secret", "google",
                                        target),
            redirect=_optional_str(google, "redirect", "google", target),
        ),
        gmail=GmailSettings(
            user=_optional_str(gmail, "user", "gmail", target),
            poll=_optional_str(gmail, "poll", "gmail", target),
            triage=_optional_str(gmail, "triage", "gmail", target),
            redirect=_optional_str(gmail, "redirect", "gmail", target),
            search=gmail_search,
            attachment=gmail_attachment,
        ),
        knowledge=KnowledgeSettings(
            idle_minutes=_int_setting(knowledge_block, "idle_minutes",
                                      "knowledge", target, 5, minimum=0),
            startup_catchup=_bool_setting(
                knowledge_block, "startup_catchup", "knowledge", target, True),
            daily_at=_clock_setting(knowledge_block, "daily_at", "knowledge",
                                    target, "03:00"),
            verify_day=_weekday_setting(knowledge_block, "verify_day",
                                        "knowledge", target, "sunday"),
            cleanup_day=_weekday_setting(knowledge_block, "cleanup_day",
                                         "knowledge", target, "sunday"),
            cleanup_at=_clock_setting(knowledge_block, "cleanup_at",
                                      "knowledge", target, "03:00"),
            cleanup_dedupe=_bool_setting(knowledge_block, "cleanup_dedupe",
                                         "knowledge", target, True),
            verify_web=_bool_setting(knowledge_block, "verify_web",
                                     "knowledge", target, True),
            verify_checks=_bool_setting(knowledge_block, "verify_checks",
                                        "knowledge", target, True),
            verify_max_steps=(6 if verify_max_steps is None
                              else verify_max_steps),
            verify_max_entries=(100 if verify_max_entries is None
                                else verify_max_entries),
            worklog=_bool_setting(knowledge_block, "worklog", "knowledge",
                                  target, True),
            groups=groups,
            extract=extract,
            embed=embed,
        ),
        reminders=RemindersSettings(
            default_time=reminders_time,
            push=_bool_setting(reminders_block, "push", "reminders",
                               target, True),
        ),
        todo=todo,
        user_prompt=user_prompt,
        pages=pages,
        skills=skills,
        poker=poker,
        tools=ToolsSettings(
            websearch=_optional_object(tools_block, "websearch", "tools",
                                       target),
            browser=_optional_object(tools_block, "browser", "tools",
                                     target),
            read_document=read_document,
            smb=smb,
            trashcan=_bool_setting(tools_block, "trashcan", "tools",
                                   target, True),
        ),
    )


def _group_key(name: str) -> str:
    """Safe folder key from an arbitrary group name."""
    return re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-_")[:64]


def _parse_groups(block: Any, target: Path) -> tuple[GroupSettings, ...]:
    """Validate `knowledge.groups`: list of {name, type?, users} objects."""
    if block is None:
        return ()
    if not isinstance(block, list):
        raise ConfigError(f"{target}: knowledge.groups must be a list of groups")
    groups: list[GroupSettings] = []
    seen_keys: set[str] = set()
    seen_names: set[str] = set()
    for index, item in enumerate(block):
        where = f"knowledge.groups[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{target}: {where} must be an object")
        unknown = sorted(set(item) - {"name", "type", "users"})
        if unknown:
            raise ConfigError(f"{target}: unknown {where} setting(s): "
                              f"{', '.join(unknown)}")
        raw_name = item.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ConfigError(f"{target}: {where}.name must be a non-empty string")
        name = raw_name.strip()
        raw_type = item.get("type", "")
        if raw_type is None:
            raw_type = ""
        if not isinstance(raw_type, str):
            raise ConfigError(f"{target}: {where}.type must be a string")
        kind = raw_type.strip()
        members = item.get("users")
        if not isinstance(members, list) or not members:
            raise ConfigError(
                f"{target}: {where}.users must be a non-empty list of user ids")
        cleaned: list[str] = []
        for member in members:
            value = str(member).strip() if isinstance(member, str) else ""
            if not GROUP_ID.match(value):
                raise ConfigError(
                    f"{target}: {where}.users has invalid user id {member!r}")
            if value not in cleaned:
                cleaned.append(value)
        key = _group_key(name)
        if not GROUP_ID.match(key):
            raise ConfigError(
                f"{target}: {where}.name {name!r} needs at least one letter or "
                "digit")
        if key in seen_keys:
            raise ConfigError(
                f"{target}: {where}.name {name!r} has the same folder key "
                f"{key!r} as another group")
        if name.lower() in seen_names:
            raise ConfigError(
                f"{target}: duplicate group name {name!r}")
        seen_keys.add(key)
        seen_names.add(name.lower())
        groups.append(GroupSettings(name=name, type=kind,
                                    users=tuple(cleaned), key=key))
    return tuple(groups)


def _settings_section(raw: dict, key: str, target: Path,
                      allowed: tuple[str, ...]) -> dict:
    """One optional object from server.json, with unknown keys rejected."""

    value = raw.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{target}: {key!r} must be an object")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise ConfigError(f"{target}: unknown {key} setting(s): "
                          f"{', '.join(unknown)}")
    return value


def _reject_unknown(raw: dict, allowed: tuple[str, ...], target: Path) -> None:
    unknown = sorted(set(raw) - set(allowed))
    if unknown:
        raise ConfigError(f"{target}: unknown setting(s): {', '.join(unknown)}")


def _optional_object(section: dict, key: str, where: str,
                     target: Path) -> dict[str, Any] | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if not isinstance(value, dict):
        raise ConfigError(f"{target}: {where}.{key} must be an object")
    return value


def _optional_str(section: dict, key: str, where: str, target: Path) -> str | None:
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{target}: {where}.{key} must be a non-empty string")
    return value.strip()


def _optional_int(section: dict, key: str, where: str, target: Path,
                  minimum: int | None = None,
                  maximum: int | None = None) -> int | None:
    value = section.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{target}: {where}.{key} must be an integer")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{target}: {where}.{key} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{target}: {where}.{key} must be at most {maximum}")
    return value



# Qwen4's chat template accepts exactly these four levels. The same set the
# session and the page enforce; a typo in the config is a ConfigError like
# every other malformed value in this file, not a silent fallback.
EFFORT_LEVELS = ("off", "low", "high", "xhigh")


def _optional_effort(block: dict, section: str, target: Path) -> str | None:
    """One `server.reasoning_effort` value, validated against the template."""
    value = block.get("reasoning_effort")
    if value is None:
        return None
    if not isinstance(value, str) or value.strip().lower() not in EFFORT_LEVELS:
        raise ConfigError(
            f"{target}: \"{section}.reasoning_effort\" must be one of "
            f"{', '.join(EFFORT_LEVELS)}")
    return value.strip().lower()


def _optional_bool(section: dict, key: str, where: str,
                   target: Path) -> bool | None:
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ConfigError(f"{target}: {where}.{key} must be true or false")
    return value


def _bool_setting(section: dict, key: str, where: str, target: Path,
                  default: bool) -> bool:
    value = _optional_bool(section, key, where, target)
    return default if value is None else value


def _int_setting(section: dict, key: str, where: str, target: Path,
                 default: int, *, minimum: int | None = None) -> int:
    value = _optional_int(section, key, where, target, minimum=minimum)
    return default if value is None else value


def _number_setting(section: dict, key: str, where: str, target: Path,
                    default: float, *, minimum: float | None = None) -> float:
    """A numeric setting that may be a float (int values are accepted too)."""
    value = section.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{target}: {where}.{key} must be a number")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{target}: {where}.{key} must be at least {minimum}")
    return float(value)


SWIM_DISTANCE_UNITS = ("meters", "yards")


def _swim_distance_unit(section: dict, target: Path) -> str:
    """`skills.swim.distance_unit`: "meters" (default) or "yards"."""
    value = section.get("distance_unit")
    if value is None:
        return "meters"
    if not isinstance(value, str) or (
            value.strip().lower() not in SWIM_DISTANCE_UNITS):
        raise ConfigError(
            f"{target}: \"skills.swim.distance_unit\" must be one of "
            f"{', '.join(SWIM_DISTANCE_UNITS)}")
    return value.strip().lower()


def _clock_setting(section: dict, key: str, where: str, target: Path,
                   default: str) -> str:
    """A 24-hour ``HH:MM`` value, or an empty string to disable the clock."""
    if key not in section:
        return default
    value = section.get(key)
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ConfigError(f"{target}: {where}.{key} must be HH:MM or empty")
    text = value.strip()
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", text):
        raise ConfigError(f"{target}: {where}.{key} must be HH:MM or empty")
    return text


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday",
            "saturday", "sunday")


def _weekday_setting(section: dict, key: str, where: str, target: Path,
                     default: str) -> str:
    """A weekday name (full or three letters), or empty to disable."""
    if key not in section:
        return default
    value = section.get(key)
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ConfigError(f"{target}: {where}.{key} must be a weekday or empty")
    text = value.strip().lower()
    for name in WEEKDAYS:
        if text in (name, name[:3]):
            return name
    raise ConfigError(
        f"{target}: {where}.{key} must be a weekday name (for example "
        '"sunday") or empty')


def _str_list(section: dict, key: str, where: str,
              target: Path) -> tuple[str, ...]:
    value = section.get(key, [])
    if not isinstance(value, list):
        raise ConfigError(f"{target}: {where}.{key} must be a list of strings")
    entries: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{target}: {where}.{key} must be a list of "
                              "non-empty strings")
        entries.append(item.strip())
    return tuple(entries)


def load_text(path: str | Path) -> str:
    """Read a plain-text file (the system prompt) and refuse an empty one."""
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"prompt file not found: {target}") from None
    except OSError as exc:
        raise ConfigError(f"could not read {target}: {exc}") from exc
    if not text.strip():
        raise ConfigError(f"prompt file is empty: {target}")
    return text


def load_tool_schemas(path: str | Path) -> list[dict[str, Any]]:
    """Read tool schemas from `{"tools": [...]}` (or a bare list) and validate shape."""
    target = Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"tool schema file not found: {target}") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{target} is not valid JSON: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"could not read {target}: {exc}") from exc

    specs = data.get("tools") if isinstance(data, dict) else data
    if not isinstance(specs, list) or not specs:
        raise ConfigError(f'{target} must contain a non-empty "tools" list')

    seen: set[str] = set()
    for index, spec in enumerate(specs):
        where = f"{target}: tool #{index}"
        if not isinstance(spec, dict):
            raise ConfigError(f"{where} must be an object")
        for key in ("name", "description", "parameters"):
            if key not in spec:
                raise ConfigError(f"{where} is missing {key!r}")
        if not isinstance(spec["name"], str) or not spec["name"].strip():
            raise ConfigError(f"{where} has an invalid 'name'")
        if not isinstance(spec["description"], str) or not spec["description"].strip():
            # The description *is* the prompt; an empty one is a bug, not a default.
            raise ConfigError(f"{where} ({spec['name']}) needs a description")
        if not isinstance(spec["parameters"], dict):
            raise ConfigError(f"{where} ({spec['name']}) 'parameters' must be an object")
        if spec["name"] in seen:
            raise ConfigError(f"{where}: duplicate tool name {spec['name']!r}")
        seen.add(spec["name"])
    return specs
