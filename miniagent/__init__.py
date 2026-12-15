"""Franky — a helpful family assistant agent designed for family operation and
coordination. A dependency-free agent harness underneath.

The layers, from the loop outward:

* `agent/` — the runtime: `agents` profiles, `harness` / `providers` / `tools`
  (the loop, the model, its hands), `context`, `compaction` and `worklog`.
* `server/` — the chat service: `conversation` / `events` / `lease` (what a
  session is made of), `session`, `cron`, `users`, `oauth` and the HTTP server.
* `attachments` — what a turn may carry. One module per format under
  `attachments/formats/`; `capabilities()` is what the browser reads.
* `config` / `log` — shared by both layers, so they stay at this level.
* `agentctl` and `main.py` — the two entry points.
"""

from .agent.app import BuiltAgent, build_agent
from .agent.compaction import Compaction, Compactor, DEFAULT_CONTEXT_TOKENS
from .attachments import (
    AttachmentError,
    DOC_MODES,
    MAX_DOC_BYTES,
    MAX_IMAGE_BYTES,
    MAX_TURN_FILES,
    MAX_TURN_IMAGES,
    UploadStore,
    capabilities,
)
from .config import (
    DEFAULT_PROMPT_PATH,
    DEFAULT_TOOLS_PATH,
    SERVER_CONFIG_PATH,
    ConfigError,
    ServerConfig,
    load_server_config,
    load_text,
    load_tool_schemas,
)
from .server.conversation import (
    Conversation,
    FileTranscriptStore,
    NullTranscriptStore,
    TranscriptStore,
)
from .server.events import EventBus, Subscriber
from .agent.harness import (
    Agent,
    AgentResult,
    ContextReport,
    ContextSection,
    estimate_tokens,
)
from .server.lease import LEASE_TTL, Lease
from .agent.providers import (
    AssistantMessage,
    OpenAICompatibleProvider,
    Provider,
    ProviderError,
    ToolCall,
)
from .agent.tools import Tool, Toolbox, ToolError, build_toolbox

__all__ = [
    "Agent",
    "AgentResult",
    "AttachmentError",
    "AssistantMessage",
    "BuiltAgent",
    "Compaction",
    "Compactor",
    "ConfigError",
    "ContextReport",
    "ContextSection",
    "Conversation",
    "DOC_MODES",
    "DEFAULT_CONTEXT_TOKENS",
    "DEFAULT_PROMPT_PATH",
    "DEFAULT_TOOLS_PATH",
    "EventBus",
    "FileTranscriptStore",
    "LEASE_TTL",
    "SERVER_CONFIG_PATH",
    "Lease",
    "ServerConfig",
    "MAX_DOC_BYTES",
    "MAX_IMAGE_BYTES",
    "MAX_TURN_FILES",
    "MAX_TURN_IMAGES",
    "NullTranscriptStore",
    "OpenAICompatibleProvider",
    "Provider",
    "ProviderError",
    "Subscriber",
    "Tool",
    "ToolCall",
    "Toolbox",
    "ToolError",
    "TranscriptStore",
    "UploadStore",
    "build_agent",
    "build_toolbox",
    "capabilities",
    "estimate_tokens",
    "load_server_config",
    "load_text",
    "load_tool_schemas",
]
