"""Franky — a helpful family assistant agent designed for family operation and
coordination. A dependency-free agent harness underneath.

The layers, from the loop outward:

* `harness` / `providers` / `tools` — the loop, the model, and its hands.
* `conversation` / `events` / `lease` — what a session is made of: a transcript
  and where it lives, an event bus, and ownership. Split apart so persistence,
  several chats, or several accounts can slot in without touching the loop.
* `attachments` — what a turn may carry. One module per format under
  `attachments/formats/`; `capabilities()` is what the browser reads.
* `app` — one place that turns flags into a runnable agent.
* `session` / `server` / `agentctl` — the long-lived form of all of it.
"""

from .app import BuiltAgent, build_agent
from .compaction import Compaction, Compactor, DEFAULT_CONTEXT_TOKENS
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
    LOCAL_CONFIG_PATH,
    ConfigError,
    LocalConfig,
    load_local_config,
    load_text,
    load_tool_schemas,
)
from .conversation import (
    Conversation,
    FileTranscriptStore,
    NullTranscriptStore,
    TranscriptStore,
)
from .events import EventBus, Subscriber
from .harness import (
    Agent,
    AgentResult,
    ContextReport,
    ContextSection,
    estimate_tokens,
)
from .lease import LEASE_TTL, Lease
from .providers import (
    AssistantMessage,
    OpenAICompatibleProvider,
    Provider,
    ProviderError,
    ToolCall,
)
from .tools import Tool, Toolbox, ToolError, build_toolbox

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
    "LOCAL_CONFIG_PATH",
    "Lease",
    "LocalConfig",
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
    "load_local_config",
    "load_text",
    "load_tool_schemas",
]
