"""Transports: Dream's loop speaks chat completions; each transport speaks one vendor's API underneath (base.py).

ChatCompletionsTransport is today's passthrough (local servers, OpenAI-compatible HTTP, API keys);
CodexResponsesTransport is ChatGPT (the Codex models) with the owner's sign-in; OpenAIResponsesTransport is the plain
Responses API (Grok subscription or explicit legacy API keys). Claude uses AnthropicMessagesTransport. Tests set `base.TRANSPORT` to a loopback-only transport.
"""

from .base import PROVIDER_KEY, Posted, PostResponse, SignedOut, StreamResponse, Transport
from .chat import ChatCompletionsTransport
from .codex import CodexResponsesTransport
from .responses import OpenAIResponsesTransport
from .anthropic import AnthropicMessagesTransport

__all__ = ["PROVIDER_KEY", "Posted", "PostResponse", "SignedOut", "StreamResponse", "Transport",
           "ChatCompletionsTransport", "CodexResponsesTransport", "OpenAIResponsesTransport", "AnthropicMessagesTransport"]
