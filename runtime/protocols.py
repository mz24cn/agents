"""Protocol adapters for the Agent Service.

Provides BaseProtocol abstract base class and concrete protocol implementations
for constructing API requests and parsing responses from different LLM backends.
Only uses Python standard library modules.
"""

from __future__ import annotations

import json
import uuid
from abc import ABC, abstractmethod
from typing import Optional, Iterator
import datetime
import os
import urllib.parse

from runtime.models import Message, ModelConfig, TokenStat, ToolConfig


def _usage_int(value) -> int:
    """Return a non-negative integer for provider usage fields."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _openai_cached_tokens(raw_usage: dict) -> int:
    details = (
        raw_usage.get("prompt_tokens_details")
        or raw_usage.get("input_tokens_details")
        or {}
    )
    return _usage_int(details.get("cached_tokens")) if isinstance(details, dict) else 0


def _usage_payload(
    prompt_tokens: int,
    completion_tokens: int,
    *,
    cached_input_tokens: Optional[int],
    new_token_cache: Optional[int],
    usage_reported: bool,
) -> dict:
    """Build the runtime's provider-neutral per-round usage payload."""
    prompt = _usage_int(prompt_tokens)
    completion = _usage_int(completion_tokens)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "cached_input_tokens": cached_input_tokens,
        "new_token_cache": new_token_cache,
        "usage_reported": bool(usage_reported),
    }


def _merge_leading_system_messages(messages: list) -> list:
    """Collapse consecutive leading ``role="system"`` messages into one.

    Request-format specifications (and several strict OpenAI-compatible
    servers) require at most a single system message at the head of the
    payload.  This is a safety net for stateless requests where the caller
    (or upstream context assembly) may have emitted multiple system messages;
    session-based flows already merge them in ``ContextManager.assemble_context``.

    Returns a new list with the leading system messages joined by blank lines.
    Non-system messages and their relative order are preserved.
    """
    if not messages:
        return messages
    idx = 0
    parts: list[str] = []
    while idx < len(messages) and messages[idx].role == "system":
        content = (messages[idx].content or "").strip()
        if content:
            parts.append(content)
        idx += 1
    if idx <= 1:
        # Single leading system message: keep it when it has content,
        # otherwise drop the pointless empty entry.
        if idx == 1 and messages[0].role == "system" and not parts:
            return messages[1:]
        return messages
    merged = Message(role="system", content="\n\n".join(parts))
    return [merged] + messages[idx:]


class BaseProtocol(ABC):
    """Abstract base class for LLM API protocol adapters.

    Each protocol adapter knows how to construct requests and parse responses
    for a specific LLM API format (e.g. OpenAI, Ollama).
    """

    @abstractmethod
    def build_request(
        self,
        config: ModelConfig,
        messages: list,
        tools: Optional[list] = None,
        stream: bool = False,
    ) -> tuple:
        """Build an HTTP request for the LLM API.

        Args:
            config: Model configuration with endpoint details.
            messages: List of Message objects for the conversation.
            tools: Optional list of ToolConfig objects to include.
            stream: Whether to request streaming response.

        Returns:
            A tuple of (url, headers, body_bytes) ready to send.
        """

    def parse_response(self, response_data: bytes, stream: bool = False) -> tuple:
        """Parse an LLM API response into Message objects and token usage.

        Every adapter answers this call the same way: the ``stream`` flag picks one of
        two hooks, which each adapter implements for its own wire format. A provider
        whose non-streaming reply is not "one JSON body, one message" (see
        ``OpenAIResponsesProtocol``) overrides this method instead of the hooks.

        Args:
            response_data: Raw response bytes from the API.
            stream: Whether the response is in streaming (SSE) format.

        Returns:
            A tuple of (messages, usage) where messages is a list of Message
            objects and usage is a TokenStat instance (may have all zeros if
            the backend does not report usage).
        """
        if stream:
            return self._parse_stream_response(response_data)
        return self._parse_non_stream_response(response_data)

    @abstractmethod
    def parse_stream(self, http_resp: object) -> Iterator[Message]:
        """Parse a streaming HTTP response, yielding Message objects incrementally.

        Args:
            http_resp: The HTTP response object with a readable stream.

        Yields:
            Message objects with incremental content, thinking, or tool calls.
            At stream end, yields a role="usage" Message with token counts.
        """

    @staticmethod
    def _dump_request_if_debug(body: dict) -> None:
        """If DEBUG_INFER_REQUEST=true, pretty-print the request body to
        <chats_dir>/<session_path>/request_YYMMDD_HHmmss_SSS.json.

        The session path is derived from session_id by replacing '-' with '/'.
        For example, session_id "260501_143022-sub_260501_143025" maps to
        "<chats_dir>/260501_143022/sub_260501_143025/".

        Silently skips the dump when no session is active or chats_dir is
        unavailable.
        """
        if os.environ.get("DEBUG_INFER_REQUEST", "").lower() != "true":
            return
        try:
            from runtime.common import get_request_context
            context_manager = get_request_context("context_manager")
            session_id = get_request_context("session_id")
        except Exception:
            return
        if not context_manager:
            return
        chats_dir = context_manager._chats_dir
        if not chats_dir:
            return
        now = datetime.datetime.now()
        date_time = now.strftime("%y%m%d_%H%M%S")
        millisec = now.microsecond // 1000
        filename = f"request_{date_time}_{millisec:03d}.json"
        if not session_id:
            return
        # Replace '-' with os.sep to convert session hierarchy into a path
        out_dir = os.path.join(chats_dir, session_id.replace("-", os.sep))
        os.makedirs(out_dir, exist_ok=True)
        filepath = os.path.join(out_dir, filename)
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(body, f, ensure_ascii=False, indent=2)

    @staticmethod
    def _convert_image_to_base64(img_data: str) -> str:
        """Convert an image source (URL, local path, or data URI) to a raw base64 string."""
        from runtime.common import convert_image_to_base64
        return convert_image_to_base64(img_data)


class OpenAIProtocol(BaseProtocol):
    """OpenAI Chat Completions API protocol adapter.

    Constructs requests in the OpenAI Chat Completions format:
    - URL: {api_base}/chat/completions
    - Multimodal: images encoded as image_url objects in content array
    - Tools: standard OpenAI tools format with type "function"
    - Supports both streaming and non-streaming responses
    """

    def __init__(self):
        pass

    def parse_stream(self, http_resp: object) -> Iterator[Message]:
        """Parse an OpenAI SSE stream, yielding Message objects for each delta.

        Supports ``reasoning_content`` (thinking) alongside regular ``content``.
        Thinking chunks yield Message(thinking=..., content=""); content
        chunks yield Message(content=...).
        At stream end, yields a role="usage" Message with token counts in content as JSON.
        """
        prompt_tokens = 0
        completion_tokens = 0
        cached_input_tokens = 0
        usage_reported = False

        for raw_line in http_resp:
            if isinstance(raw_line, bytes):
                line = raw_line.decode("utf-8", errors="replace")
            else:
                line = raw_line
            line = line.rstrip("\r\n")

            if not line.startswith("data:"):
                continue

            data_str = line[len("data:"):].strip()
            if data_str == "[DONE]":
                break

            try:
                chunk = json.loads(data_str)
            except (json.JSONDecodeError, ValueError):
                continue

            # Usage may appear in the final chunk (when stream_options.include_usage is set)
            raw_usage = chunk.get("usage")
            if isinstance(raw_usage, dict):
                usage_reported = True
                prompt_tokens = _usage_int(raw_usage.get("prompt_tokens"))
                completion_tokens = _usage_int(raw_usage.get("completion_tokens"))
                cached_input_tokens = _openai_cached_tokens(raw_usage)

            choices = chunk.get("choices", [])
            if not choices:
                continue

            delta = choices[0].get("delta", {})

            # Thinking / reasoning content
            # OpenAI uses "reasoning_content"; Ollama's OpenAI-compat endpoint uses "thinking"
            reasoning = delta.get("reasoning_content") or delta.get("thinking")
            if reasoning:
                yield Message(role="assistant", content="", thinking=reasoning)

            # Regular content
            content = delta.get("content")
            if content:
                yield Message(role="assistant", content=content)

            # Handle streamed tool_calls (yield as tool_calls message)
            tool_calls = delta.get("tool_calls")
            if tool_calls:
                for tc in tool_calls:
                    idx = tc.get("index", 0)
                    fn = tc.get("function", {})
                    fn_name = fn.get("name", "")
                    fn_args = fn.get("arguments", "")
                    if fn_name or fn_args:
                        tc_dict: dict = {"_index": idx}
                        if tc.get("id"):
                            tc_dict["id"] = tc["id"]
                        if fn_name:
                            tc_dict["name"] = fn_name
                        if fn_args:
                            tc_dict["arguments"] = fn_args
                        yield Message(
                            role="assistant",
                            content="",
                            tool_calls=[tc_dict],
                        )

        # Yield usage summary for this round
        yield Message(
            role="usage",
            content=json.dumps(_usage_payload(
                prompt_tokens,
                completion_tokens,
                cached_input_tokens=cached_input_tokens,
                new_token_cache=None,
                usage_reported=usage_reported,
            )),
        )

    def build_request(
        self,
        config: ModelConfig,
        messages: list,
        tools: Optional[list] = None,
        stream: bool = False,
    ) -> tuple:
        """Build an OpenAI Chat Completions API request.

        Args:
            config: Model configuration with endpoint details.
            messages: List of Message objects for the conversation.
            tools: Optional list of ToolConfig objects to include.
            stream: Whether to request streaming response.

        Returns:
            A tuple of (url, headers, body_bytes).
        """
        url = config.api_base.rstrip("/") + "/chat/completions"

        headers = {"Content-Type": "application/json"}
        if config.api_key:
            headers["Authorization"] = "Bearer " + config.api_key

        # Strict OpenAI-compatible servers reject multiple leading system
        # messages — collapse them into a single one.
        messages = _merge_leading_system_messages(messages)

        body = {
            "model": config.model_name,
            "messages": [self._encode_message(msg) for msg in messages],
            "stream": stream,
        }
        # Merge generate_params (temperature, top_p, etc.)
        if config.generate_params:
            for key, value in config.generate_params.items():
                body[key] = value

        # OpenAI-compatible streaming endpoints only include authoritative token
        # usage in the terminal SSE chunk when this option is requested. Apply it
        # after generate_params so a stale user setting cannot disable usage;
        # preserve any unrelated stream options supplied by the model config.
        if stream:
            stream_options = body.get("stream_options")
            if not isinstance(stream_options, dict):
                stream_options = {}
            else:
                stream_options = dict(stream_options)
            stream_options["include_usage"] = True
            body["stream_options"] = stream_options

        # Encode tools if provided
        if tools:
            body["tools"] = [self._encode_tool(tool) for tool in tools]

        body_bytes = json.dumps(body).encode("utf-8")
        self._dump_request_if_debug(body)
        return (url, headers, body_bytes)

    def _encode_message(self, msg: Message) -> dict:
        """Encode a Message into OpenAI API message format.

        For messages with images, content becomes an array of content parts
        with text and image_url objects.
        """
        # Handle tool result messages:
        # OpenAI API requires role="tool" with a tool_call_id
        if msg.role == "tool":
            tool_use_id = msg.tool_use_id or "call_" + uuid.uuid4().hex[:8]
            return {
                "role": "tool",
                # OpenAI wire format requires this external field name.
                "tool_call_id": tool_use_id,
                "content": msg.content or "",
            }

        result = {"role": msg.role}

        # Handle assistant messages with tool_calls
        if msg.tool_calls is not None:
            # Only include content if non-empty to avoid content: null (some providers reject it)
            if msg.content:
                result["content"] = msg.content
            result["tool_calls"] = []
            for tc in msg.tool_calls:
                call_id = tc.get("id") or tc.get("tool_use_id") or "call_" + uuid.uuid4().hex[:8]
                fn_name = tc.get("name", "unknown")
                arguments = tc.get("arguments", "{}")
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                result["tool_calls"].append({
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": fn_name,
                        "arguments": arguments,
                    },
                })
            # Pass back reasoning_content for thinking-mode models (required by API)
            if msg.thinking is not None:
                result["reasoning_content"] = msg.thinking
            return result

        # Handle tool role messages (legacy, shouldn't reach here)
        if msg.name is not None:
            result["name"] = msg.name

        # Handle multimodal messages with images
        if msg.images:
            content_parts = []
            if msg.content:
                content_parts.append({"type": "text", "text": msg.content})
            for img_data in msg.images:
                raw_base64 = self._convert_image_to_base64(img_data)
                content_parts.append(
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + raw_base64}}
                )
            result["content"] = content_parts
        else:
            result["content"] = msg.content

        # Pass back reasoning_content for thinking-mode models (required by API)
        if msg.thinking is not None:
            result["reasoning_content"] = msg.thinking

        return result

    def _encode_tool(self, tool: ToolConfig) -> dict:
        """Encode a ToolConfig into OpenAI tools format."""
        return {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            },
        }

    def _parse_non_stream_response(self, response_data: bytes) -> tuple:
        """Parse a non-streaming OpenAI response."""
        data = json.loads(response_data.decode("utf-8"))
        messages = []

        choices = data.get("choices", [])
        if not choices:
            return messages, TokenStat()

        choice = choices[0]
        msg_data = choice.get("message", {})

        content = msg_data.get("content") or ""
        # OpenAI uses "reasoning_content"; Ollama's OpenAI-compat endpoint uses "thinking"
        thinking = msg_data.get("reasoning_content") or msg_data.get("thinking") or None

        # Handle tool_calls in response
        tool_calls = msg_data.get("tool_calls")
        all_tool_calls = None
        if tool_calls and len(tool_calls) > 0:
            all_tool_calls = []
            for tc in tool_calls:
                fn = tc.get("function", {})
                all_tool_calls.append({
                    "id": tc.get("id", ""),
                    "name": fn.get("name", ""),
                    "arguments": fn.get("arguments", "{}"),
                })

        messages.append(
            Message(
                role=msg_data.get("role", "assistant"),
                content=content,
                tool_calls=all_tool_calls,
                thinking=thinking,
            )
        )

        # Extract token usage
        raw_usage = data.get("usage", {})
        prompt_tokens = _usage_int(raw_usage.get("prompt_tokens"))
        completion_tokens = _usage_int(raw_usage.get("completion_tokens"))
        usage = TokenStat(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=_usage_int(raw_usage.get("total_tokens")) or prompt_tokens + completion_tokens,
            cached_input_tokens=_openai_cached_tokens(raw_usage),
            new_token_cache=None,
        )

        return messages, usage

    def _parse_stream_response(self, response_data: bytes) -> tuple:
        """Parse a streaming (SSE) OpenAI response.

        Accumulates delta content, reasoning_content, and tool_calls from SSE data lines.
        Usage is reported in the final chunk when stream_options.include_usage is set;
        falls back to zeros if not present.
        """
        text = response_data.decode("utf-8")
        accumulated_content = ""
        accumulated_thinking = ""
        # Dict keyed by tool call index: {index: {\"name\": str, \"arguments\": str}}
        accumulated_tool_calls: dict[int, dict] = {}
        role = "assistant"
        usage = TokenStat()

        for line in text.split("\n"):
            line = line.strip()
            if not line.startswith("data:"):
                continue

            data_str = line[len("data:"):].strip()
            if data_str == "[DONE]":
                break

            try:
                chunk = json.loads(data_str)
            except (json.JSONDecodeError, ValueError):
                continue

            # Some providers send usage in the final chunk
            raw_usage = chunk.get("usage")
            if raw_usage:
                prompt_tokens = _usage_int(raw_usage.get("prompt_tokens"))
                completion_tokens = _usage_int(raw_usage.get("completion_tokens"))
                usage = TokenStat(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=_usage_int(raw_usage.get("total_tokens")) or prompt_tokens + completion_tokens,
                    cached_input_tokens=_openai_cached_tokens(raw_usage),
                    new_token_cache=None,
                )

            choices = chunk.get("choices", [])
            if not choices:
                continue

            delta = choices[0].get("delta", {})

            if "role" in delta:
                role = delta["role"]

            if "content" in delta and delta["content"] is not None:
                accumulated_content += delta["content"]

            # Accumulate reasoning_content / thinking
            # OpenAI uses "reasoning_content"; Ollama's OpenAI-compat endpoint uses "thinking"
            reasoning = delta.get("reasoning_content") or delta.get("thinking")
            if reasoning is not None:
                accumulated_thinking += reasoning

            # Handle streamed tool_calls
            tool_calls = delta.get("tool_calls")
            if tool_calls:
                for tc in tool_calls:
                    idx = tc.get("index", 0)
                    if idx not in accumulated_tool_calls:
                        accumulated_tool_calls[idx] = {"id": "", "name": "", "arguments": ""}
                    if tc.get("id"):
                        accumulated_tool_calls[idx]["id"] = tc["id"]
                    fn = tc.get("function", {})
                    if "name" in fn:
                        accumulated_tool_calls[idx]["name"] += fn["name"]
                    if "arguments" in fn:
                        accumulated_tool_calls[idx]["arguments"] += fn["arguments"]

        all_tool_calls = None
        if accumulated_tool_calls:
            all_tool_calls = []
            for idx in sorted(accumulated_tool_calls.keys()):
                tc = accumulated_tool_calls[idx]
                all_tool_calls.append({
                    "id": tc.get("id", ""),
                    "name": tc["name"],
                    "arguments": tc["arguments"] or "{}",
                })

        return [
            Message(
                role=role,
                content=accumulated_content,
                tool_calls=all_tool_calls,
                thinking=accumulated_thinking or None,
            )
        ], usage


class OpenAIResponsesProtocol(BaseProtocol):
    """OpenAI Responses API (``POST /v1/responses``) adapter.

    The public protocol name is ``responses``.  It deliberately keeps the
    complete conversation in ``input`` instead of relying on
    ``previous_response_id`` so persisted/stateless conversations behave the
    same way as the other adapters.
    """

    def build_request(self, config: ModelConfig, messages: list,
                      tools: Optional[list] = None, stream: bool = False) -> tuple:
        url = config.api_base.rstrip("/") + "/responses"
        headers = {"Content-Type": "application/json"}
        if config.api_key:
            headers["Authorization"] = "Bearer " + config.api_key

        messages = _merge_leading_system_messages(messages)
        body = {
            "model": config.model_name,
            "input": [item for msg in messages for item in self._encode_message(msg)],
            "stream": stream,
        }
        if config.generate_params:
            params = dict(config.generate_params)
            # Chat Completions' spelling is not accepted by Responses.
            if "max_completion_tokens" in params:
                params["max_output_tokens"] = params.pop("max_completion_tokens")
            for key, value in params.items():
                body[key] = value
        if tools:
            body["tools"] = [self._encode_tool(tool) for tool in tools]

        self._dump_request_if_debug(body)
        return url, headers, json.dumps(body).encode("utf-8")

    def _encode_message(self, msg: Message) -> list[dict]:
        if msg.role == "tool":
            return [{
                "type": "function_call_output",
                "call_id": msg.tool_use_id or "call_" + uuid.uuid4().hex[:8],
                "output": msg.content or "",
            }]

        items: list[dict] = []
        if msg.role == "assistant" and msg.tool_calls:
            # Preserve assistant text as a message before its function calls.
            if msg.content:
                items.append({"role": "assistant", "content": msg.content})
            for tc in msg.tool_calls:
                arguments = tc.get("arguments", "{}")
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                items.append({
                    "type": "function_call",
                    "call_id": tc.get("id") or tc.get("tool_use_id") or
                               "call_" + uuid.uuid4().hex[:8],
                    "name": tc.get("name", "unknown"),
                    "arguments": arguments,
                })
            return items

        if msg.images:
            content = []
            if msg.content:
                content.append({
                    "type": "input_text" if msg.role != "assistant" else "output_text",
                    "text": msg.content,
                })
            for image in msg.images:
                raw = self._convert_image_to_base64(image)
                content.append({
                    "type": "input_image",
                    "image_url": "data:image/jpeg;base64," + raw,
                })
            return [{"role": msg.role, "content": content}]
        return [{"role": msg.role, "content": msg.content or ""}]

    @staticmethod
    def _encode_tool(tool: ToolConfig) -> dict:
        # Responses tools are flattened (there is no nested ``function``).
        return {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        }

    @staticmethod
    def _usage(data: dict) -> TokenStat:
        raw = data.get("usage") or {}
        prompt = raw.get("input_tokens", raw.get("prompt_tokens", 0))
        completion = raw.get("output_tokens", raw.get("completion_tokens", 0))
        return TokenStat(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=raw.get("total_tokens", prompt + completion),
            cached_input_tokens=_openai_cached_tokens(raw),
            new_token_cache=None,
        )

    @staticmethod
    def _output_message(data: dict) -> Message:
        content = ""
        thinking = ""
        tool_calls = []
        for item in data.get("output") or []:
            item_type = item.get("type")
            if item_type == "message":
                for part in item.get("content") or []:
                    if part.get("type") in ("output_text", "text"):
                        content += part.get("text", "")
            elif item_type == "function_call":
                tool_calls.append({
                    "id": item.get("call_id") or item.get("id", ""),
                    "name": item.get("name", ""),
                    "arguments": item.get("arguments", "{}"),
                })
            elif item_type in ("reasoning", "reasoning_content"):
                summary = item.get("summary") or []
                for part in summary:
                    if isinstance(part, dict):
                        thinking += part.get("text", "")
                if isinstance(item.get("content"), str):
                    thinking += item["content"]
        return Message(role="assistant", content=content,
                       tool_calls=tool_calls or None, thinking=thinking or None)

    def parse_response(self, response_data: bytes, stream: bool = False) -> tuple:
        if stream:
            return self._parse_stream_response(response_data)
        data = json.loads(response_data.decode("utf-8"))
        return [self._output_message(data)], self._usage(data)

    @staticmethod
    def _events(lines) -> Iterator[dict]:
        for raw_line in lines:
            line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line
            line = line.rstrip("\r\n")
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if payload == "[DONE]":
                break
            try:
                yield json.loads(payload)
            except (json.JSONDecodeError, ValueError):
                continue

    def parse_stream(self, http_resp: object) -> Iterator[Message]:
        usage = TokenStat()
        usage_reported = False
        for event in self._events(http_resp):
            event_type = event.get("type", "")
            if event_type == "response.output_text.delta":
                delta = event.get("delta", "")
                if delta:
                    yield Message(role="assistant", content=delta)
            elif event_type in ("response.reasoning_summary_text.delta",
                                "response.reasoning_text.delta"):
                delta = event.get("delta", "")
                if delta:
                    yield Message(role="assistant", content="", thinking=delta)
            elif event_type == "response.output_item.done":
                item = event.get("item") or {}
                if item.get("type") == "function_call":
                    yield Message(role="assistant", content="", tool_calls=[{
                        "id": item.get("call_id") or item.get("id", ""),
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", "{}"),
                    }])
            elif event_type in ("response.completed", "response.incomplete"):
                response = event.get("response") or {}
                usage_reported = isinstance(response.get("usage"), dict)
                usage = self._usage(response)
        yield Message(role="usage", content=json.dumps(_usage_payload(
            usage.prompt_tokens,
            usage.completion_tokens,
            cached_input_tokens=usage.cached_input_tokens or 0,
            new_token_cache=None,
            usage_reported=usage_reported,
        )))

    def _parse_stream_response(self, response_data: bytes) -> tuple:
        content = ""
        thinking = ""
        tool_calls = []
        usage = TokenStat()
        for event in self._events(response_data.decode("utf-8").splitlines()):
            event_type = event.get("type", "")
            if event_type == "response.output_text.delta":
                content += event.get("delta", "")
            elif event_type in ("response.reasoning_summary_text.delta",
                                "response.reasoning_text.delta"):
                thinking += event.get("delta", "")
            elif event_type == "response.output_item.done":
                item = event.get("item") or {}
                if item.get("type") == "function_call":
                    tool_calls.append({
                        "id": item.get("call_id") or item.get("id", ""),
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", "{}"),
                    })
            elif event_type in ("response.completed", "response.incomplete"):
                response = event.get("response") or {}
                usage = self._usage(response)
                # Some compatible providers only put output in the terminal event.
                if not content and not tool_calls and response.get("output"):
                    terminal = self._output_message(response)
                    content = terminal.content or ""
                    thinking = terminal.thinking or thinking
                    tool_calls = terminal.tool_calls or []
        return [Message(role="assistant", content=content,
                        tool_calls=tool_calls or None,
                        thinking=thinking or None)], usage


class OllamaProtocol(BaseProtocol):
    """Ollama native /api/chat protocol adapter.

    Constructs requests in the Ollama native format:
    - URL: {api_base}/api/chat
    - Multimodal: images field at same level as content (raw base64, no data URI prefix)
    - Tools: Ollama native tool_calls format (if supported)
    - Supports both streaming and non-streaming responses
    """

    def parse_stream(self, http_resp: object) -> Iterator[Message]:
        """Parse an Ollama newline-delimited JSON stream, yielding Messages.

        Ollama thinking-capable models emit a ``thinking`` field in each chunk
        before the final ``content``. Thinking chunks yield a Message with
        ``thinking`` set and ``content`` empty; content chunks yield a Message
        with ``content`` set.

        Tool calls may arrive across multiple chunks (one per chunk) or all
        in a single final chunk. We accumulate them and yield once at the end.
        At stream end, yields a role="usage" Message with token counts in content as JSON.

        Args:
            http_resp: The HTTP response object with a readable stream.

        Yields:
            Message objects with incremental content or thinking.
        """
        # Accumulate tool calls across chunks — they may arrive one per chunk
        accumulated_tool_calls: dict[int, dict] = {}
        prompt_tokens = 0
        completion_tokens = 0
        usage_reported = False

        for raw_line in http_resp:
            if isinstance(raw_line, bytes):
                line = raw_line.decode("utf-8", errors="replace")
            else:
                line = raw_line
            line = line.strip()

            if not line:
                continue

            try:
                chunk = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue

            msg_data = chunk.get("message", {})
            if not msg_data:
                continue

            # Thinking content (reasoning trace)
            thinking = msg_data.get("thinking", "")
            if thinking:
                yield Message(role="assistant", content="", thinking=thinking)

            # Regular content
            content = msg_data.get("content", "")
            if content:
                yield Message(role="assistant", content=content)

            # Accumulate tool_calls across chunks
            tool_calls = msg_data.get("tool_calls")
            if tool_calls and len(tool_calls) > 0:
                for tc in tool_calls:
                    fn = tc.get("function", {})
                    # Use explicit index if present, otherwise append
                    idx = fn.get("index", len(accumulated_tool_calls))
                    arguments = fn.get("arguments", {})
                    if isinstance(arguments, dict):
                        arguments = json.dumps(arguments)
                    accumulated_tool_calls[idx] = {
                        "id": tc.get("id", ""),
                        "name": fn.get("name", ""),
                        "arguments": arguments,
                    }

            # Stop if done — also grab usage from the final chunk
            if chunk.get("done", False):
                usage_reported = (
                    "prompt_eval_count" in chunk or "eval_count" in chunk
                )
                prompt_tokens = _usage_int(chunk.get("prompt_eval_count"))
                completion_tokens = _usage_int(chunk.get("eval_count"))
                break

        # Yield accumulated tool calls as a single message at the end
        if accumulated_tool_calls:
            all_tool_calls = [
                accumulated_tool_calls[idx]
                for idx in sorted(accumulated_tool_calls.keys())
            ]
            yield Message(
                role="assistant",
                content="",
                tool_calls=all_tool_calls,
            )

        # Yield usage summary for this round
        yield Message(
            role="usage",
            content=json.dumps(_usage_payload(
                prompt_tokens,
                completion_tokens,
                cached_input_tokens=None,
                new_token_cache=None,
                usage_reported=usage_reported,
            )),
        )

    def build_request(
        self,
        config: ModelConfig,
        messages: list,
        tools: Optional[list] = None,
        stream: bool = False,
    ) -> tuple:
        """Build an Ollama /api/chat request.

        Args:
            config: Model configuration with endpoint details.
            messages: List of Message objects for the conversation.
            tools: Optional list of ToolConfig objects to include.
            stream: Whether to request streaming response.

        Returns:
            A tuple of (url, headers, body_bytes).
        """
        url = config.api_base.rstrip("/") + "/api/chat"

        headers = {"Content-Type": "application/json"}
        if config.api_key:
            headers["Authorization"] = "Bearer " + config.api_key

        # Ollama's /api/chat expects a single leading system message.
        messages = _merge_leading_system_messages(messages)

        body = {
            "model": config.model_name,
            "messages": [self._encode_message(msg) for msg in messages],
            "stream": stream,
        }

        # Merge generate_params into options
        if config.generate_params:
            params = dict(config.generate_params)
            # Extract think param (Ollama top-level, not inside options)
            think = params.pop("think", None)
            if think is not None:
                body["think"] = think
            if params:
                body["options"] = params

        # Encode tools if provided (Ollama native tools format)
        if tools:
            body["tools"] = [self._encode_tool(tool) for tool in tools]

        body_bytes = json.dumps(body).encode("utf-8")
        self._dump_request_if_debug(body)
        return (url, headers, body_bytes)

    def _encode_message(self, msg: Message) -> dict:
        """Encode a Message into Ollama API message format.

        For messages with images, the images field is placed at the same level
        as content. Images are raw base64 strings without data URI prefix.
        """
        # Ollama uses "tool" role for tool results
        role = msg.role
        result = {"role": role, "content": msg.content or ""}

        # Handle tool role messages
        if msg.name is not None:
            result["name"] = msg.name

        # Handle assistant messages with tool_calls
        if msg.tool_calls is not None:
            encoded_tool_calls = []
            for tc in msg.tool_calls:
                arguments = tc.get("arguments", "{}")
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except (json.JSONDecodeError, ValueError):
                        arguments = {}
                encoded_tool_calls.append({
                    "function": {
                        "name": tc.get("name", ""),
                        "arguments": arguments,
                    },
                })
            result["tool_calls"] = encoded_tool_calls

        # Handle multimodal messages with images
        # Images are placed at the same level as content, as raw base64 strings
        if msg.images:
            result["images"] = [self._convert_image_to_base64(img) for img in msg.images]

        return result

    def _encode_tool(self, tool: ToolConfig) -> dict:
        """Encode a ToolConfig into Ollama tools format."""
        return {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            },
        }

    def _parse_non_stream_response(self, response_data: bytes) -> tuple:
        """Parse a non-streaming Ollama response."""
        data = json.loads(response_data.decode("utf-8"))
        messages = []

        msg_data = data.get("message", {})
        if not msg_data:
            return messages, TokenStat()

        content = msg_data.get("content", "")
        thinking = msg_data.get("thinking") or None
        all_tool_calls = None

        # Handle tool_calls in response
        tool_calls = msg_data.get("tool_calls")
        if tool_calls and len(tool_calls) > 0:
            all_tool_calls = []
            for tc in tool_calls:
                fn = tc.get("function", {})
                arguments = fn.get("arguments", {})
                if isinstance(arguments, dict):
                    arguments = json.dumps(arguments)
                all_tool_calls.append({
                    "id": tc.get("id", ""),
                    "name": fn.get("name", ""),
                    "arguments": arguments,
                })

        messages.append(
            Message(
                role=msg_data.get("role", "assistant"),
                content=content,
                tool_calls=all_tool_calls,
                thinking=thinking,
            )
        )

        # Ollama reports usage at the top level of the response
        prompt_tokens = data.get("prompt_eval_count", 0)
        completion_tokens = data.get("eval_count", 0)
        usage = TokenStat(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            cached_input_tokens=None,
            new_token_cache=None,
        )

        return messages, usage

    def _parse_stream_response(self, response_data: bytes) -> tuple:
        """Parse a streaming Ollama response.

        Ollama streaming returns newline-delimited JSON objects:
        {"model":"...","message":{"role":"assistant","content":"Hi "},"done":false}
        {"model":"...","message":{"role":"assistant","content":"there"},"done":false}
        {"model":"...","message":{"role":"assistant","content":""},"done":true,"prompt_eval_count":10,"eval_count":5}
        """
        text = response_data.decode("utf-8")
        accumulated_content = ""
        role = "assistant"
        all_tool_calls = None
        usage = TokenStat()

        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue

            try:
                chunk = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue

            msg_data = chunk.get("message", {})
            if msg_data:
                if "role" in msg_data:
                    role = msg_data["role"]

                content = msg_data.get("content", "")
                if content:
                    accumulated_content += content

                # Handle tool_calls in streaming (usually in the final chunk)
                tool_calls = msg_data.get("tool_calls")
                if tool_calls and len(tool_calls) > 0:
                    all_tool_calls = []
                    for tc in tool_calls:
                        fn = tc.get("function", {})
                        arguments = fn.get("arguments", {})
                        if isinstance(arguments, dict):
                            arguments = json.dumps(arguments)
                        all_tool_calls.append({
                            "id": tc.get("id", ""),
                            "name": fn.get("name", ""),
                            "arguments": arguments,
                        })

            # Usage is in the final "done" chunk
            if chunk.get("done"):
                prompt_tokens = chunk.get("prompt_eval_count", 0)
                completion_tokens = chunk.get("eval_count", 0)
                usage = TokenStat(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=prompt_tokens + completion_tokens,
                )

        return [
            Message(
                role=role,
                content=accumulated_content,
                tool_calls=all_tool_calls,
            )
        ], usage


class AnthropicProtocol(BaseProtocol):
    """Anthropic Messages API protocol adapter.

    Constructs requests in the Anthropic Messages API format:
    - URL: {api_base}/messages
    - Headers: x-api-key, anthropic-version, Content-Type
    - System prompt at top level
    - Messages with role/content format
    - Anthropic-specific tool format with input_schema
    - Supports both streaming and non-streaming responses
    """

    ANTHROPIC_VERSION = "2023-06-01"

    def __init__(self):
        pass

    @staticmethod
    def _extract_usage(chunk: dict) -> dict:
        usage_data = {}
        if isinstance(chunk.get("message"), dict):
            usage_data = chunk["message"].get("usage") or usage_data
        usage_data = chunk.get("usage") or usage_data
        if isinstance(chunk.get("delta"), dict):
            usage_data = chunk["delta"].get("usage") or usage_data
        if not usage_data and any(key in chunk for key in ("input_tokens", "output_tokens")):
            usage_data = chunk
        return usage_data if isinstance(usage_data, dict) else {}

    @staticmethod
    def _input_tokens_from_usage(usage_data: dict) -> int:
        # Anthropic's ``input_tokens`` is the uncached portion. Cached reads and
        # newly created cache entries are separate billable/context components.
        return (
            _usage_int(usage_data.get("input_tokens"))
            + _usage_int(usage_data.get("cache_creation_input_tokens"))
            + _usage_int(usage_data.get("cache_read_input_tokens"))
        )

    def parse_stream(self, http_resp: object) -> Iterator[Message]:
        """Parse an Anthropic Messages API SSE stream, yielding Messages.

        Anthropic streaming uses named events:
        - message_start: usage info
        - content_block_start: new content block (text, tool_use, thinking)
        - content_block_delta: delta within a content block (text_delta, thinking_delta, input_json_delta)
        - content_block_stop: end of a content block
        - message_delta: delta for the message (stop_reason, usage)
        - message_stop: end of message
        - ping: keepalive

        Yields:
            Message objects with incremental content, thinking, or tool calls.
        """
        accumulated_content = ""
        accumulated_thinking = ""
        accumulated_tool_calls: dict[int, dict] = {}
        current_tool_use_idx: Optional[int] = None
        prompt_tokens = 0
        completion_tokens = 0
        cached_input_tokens = 0
        new_token_cache = 0
        usage_reported = False

        for raw_line in http_resp:
            if isinstance(raw_line, bytes):
                line = raw_line.decode("utf-8", errors="replace")
            else:
                line = raw_line
            line = line.rstrip("\r\n")

            if not line.startswith("data:"):
                continue

            data_str = line[len("data:"):].strip()
            if data_str == "[DONE]":
                break

            try:
                chunk = json.loads(data_str)
            except (json.JSONDecodeError, ValueError):
                continue

            event_type = chunk.get("type")
            raw_usage_data = self._extract_usage(chunk)
            if raw_usage_data:
                usage_reported = True
                cached_input_tokens = max(
                    cached_input_tokens,
                    _usage_int(raw_usage_data.get("cache_read_input_tokens")),
                )
                new_token_cache = max(
                    new_token_cache,
                    _usage_int(raw_usage_data.get("cache_creation_input_tokens")),
                )
            if not event_type and raw_usage_data:
                prompt_tokens = max(prompt_tokens, self._input_tokens_from_usage(raw_usage_data))
                completion_tokens = max(completion_tokens, _usage_int(raw_usage_data.get("output_tokens")))
                continue

            if event_type == "message_start":
                usage_data = self._extract_usage(chunk)
                prompt_tokens = self._input_tokens_from_usage(usage_data)

            elif event_type == "content_block_start":
                block = chunk.get("content_block", {})
                block_type = block.get("type")
                if block_type == "text":
                    accumulated_content = ""
                elif block_type == "thinking":
                    accumulated_thinking = ""
                elif block_type == "tool_use":
                    idx = len(accumulated_tool_calls)
                    accumulated_tool_calls[idx] = {
                        "id": block.get("id", ""),
                        "name": block.get("name", ""),
                        "arguments": "",
                    }
                    current_tool_use_idx = idx

            elif event_type == "content_block_delta":
                delta = chunk.get("delta", {})
                delta_type = delta.get("type")
                if delta_type == "text_delta":
                    text = delta.get("text", "")
                    if text:
                        accumulated_content += text
                        yield Message(role="assistant", content=text)
                elif delta_type == "thinking_delta":
                    thinking = delta.get("thinking", "")
                    if thinking:
                        accumulated_thinking += thinking
                        yield Message(role="assistant", content="", thinking=thinking)
                elif delta_type == "input_json_delta":
                    partial_json = delta.get("partial_json", "")
                    if partial_json and current_tool_use_idx is not None:
                        # Only accumulate into the currently active tool call
                        accumulated_tool_calls[current_tool_use_idx]["arguments"] += partial_json

            elif event_type == "content_block_stop":
                # End of a content block - if it was a tool_use, yield it
                if current_tool_use_idx is not None and current_tool_use_idx in accumulated_tool_calls:
                    tc = accumulated_tool_calls[current_tool_use_idx]
                    if tc["arguments"]:
                        try:
                            tc["arguments"] = json.loads(tc["arguments"])
                        except (json.JSONDecodeError, ValueError):
                            pass
                        yield Message(
                            role="assistant",
                            content="",
                            tool_calls=[tc],
                        )
                current_tool_use_idx = None

            elif event_type == "message_delta":
                usage_data = self._extract_usage(chunk)
                if usage_data:
                    prompt_tokens = max(prompt_tokens, self._input_tokens_from_usage(usage_data))
                    completion_tokens = max(completion_tokens, _usage_int(usage_data.get("output_tokens")))


            elif event_type == "message_stop":
                pass

        # Yield usage summary for this round
        yield Message(
            role="usage",
            content=json.dumps(_usage_payload(
                prompt_tokens,
                completion_tokens,
                cached_input_tokens=cached_input_tokens,
                new_token_cache=new_token_cache,
                usage_reported=usage_reported,
            )),
        )

    def build_request(
        self,
        config: ModelConfig,
        messages: list,
        tools: Optional[list] = None,
        stream: bool = False,
    ) -> tuple:
        """Build an Anthropic Messages API request.

        Args:
            config: Model configuration with endpoint details.
            messages: List of Message objects for the conversation.
            tools: Optional list of ToolConfig objects to include.
            stream: Whether to request streaming response.

        Returns:
            A tuple of (url, headers, body_bytes).
        """
        url = config.api_base.rstrip("/") + "/messages"

        headers = {
            "Content-Type": "application/json",
            "x-api-key": config.api_key or "",
            "anthropic-version": self.ANTHROPIC_VERSION,
        }

        # Anthropic accepts one top-level system field; preserve system order.
        system_parts = []
        filtered_messages = []
        for msg in messages:
            if msg.role == "system":
                if msg.content:
                    system_parts.append(msg.content)
            else:
                filtered_messages.append(msg)

        system = "\n\n".join(system_parts)

        body = {
            "model": config.model_name,
            "messages": [self._encode_message(msg) for msg in filtered_messages],
            "stream": stream,
        }

        if system:
            body["system"] = system

        # Merge generate_params (temperature, top_p, max_tokens, etc.)
        if config.generate_params:
            params = dict(config.generate_params)
            # Anthropic uses max_tokens (not max_completion_tokens)
            if "max_completion_tokens" in params:
                params["max_tokens"] = params.pop("max_completion_tokens")
            for key, value in params.items():
                body[key] = value

        # Encode tools if provided
        if tools:
            body["tools"] = [self._encode_tool(tool) for tool in tools]

        body_bytes = json.dumps(body).encode("utf-8")
        self._dump_request_if_debug(body)
        return (url, headers, body_bytes)

    def _encode_message(self, msg: Message) -> dict:
        """Encode a Message into Anthropic API message format."""
        # Handle system role (shouldn't reach here, but safety net)
        if msg.role == "system":
            return {"role": "user", "content": msg.content or ""}

        # Handle tool result messages
        if msg.role == "tool":
            tool_use_id = msg.tool_use_id or msg.name or "unknown"
            return {
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": msg.content or "",
                }],
            }

        # Handle assistant messages with tool_calls
        if msg.tool_calls is not None:
            content_blocks = []
            for tc in msg.tool_calls:
                call_id = tc.get("id") or tc.get("tool_use_id") or "call_" + uuid.uuid4().hex[:8]
                fn_name = tc.get("name", "unknown")
                arguments = tc.get("arguments", "{}")
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except (json.JSONDecodeError, ValueError):
                        arguments = {}
                content_blocks.append({
                    "type": "tool_use",
                    "id": call_id,
                    "name": fn_name,
                    "input": arguments,
                })
            return {"role": "assistant", "content": content_blocks}

        # Handle multimodal messages with images
        if msg.images:
            content_parts = []
            if msg.content:
                content_parts.append({"type": "text", "text": msg.content})
            for img_data in msg.images:
                raw_base64 = self._convert_image_to_base64(img_data)
                media_type = "image/jpeg"
                if img_data.startswith("data:"):
                    meta = img_data.split(",", 1)[0]
                    if "image/png" in meta:
                        media_type = "image/png"
                    elif "image/gif" in meta:
                        media_type = "image/gif"
                    elif "image/webp" in meta:
                        media_type = "image/webp"
                content_parts.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": raw_base64,
                    },
                })
            return {"role": msg.role, "content": content_parts}

        return {"role": msg.role, "content": msg.content or ""}

    def _encode_tool(self, tool: ToolConfig) -> dict:
        """Encode a ToolConfig into Anthropic tools format."""
        return {
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.parameters,
        }

    def _parse_non_stream_response(self, response_data: bytes) -> tuple:
        """Parse a non-streaming Anthropic response."""
        data = json.loads(response_data.decode("utf-8"))
        messages = []

        content_blocks = data.get("content", [])
        accumulated_content = ""
        accumulated_thinking = ""
        all_tool_calls = None

        for block in content_blocks:
            block_type = block.get("type")
            if block_type == "text":
                accumulated_content += block.get("text", "")
            elif block_type == "thinking":
                accumulated_thinking += block.get("thinking", "")
            elif block_type == "tool_use":
                if all_tool_calls is None:
                    all_tool_calls = []
                all_tool_calls.append({
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "arguments": block.get("input", {}),
                })

        messages.append(Message(
            role="assistant",
            content=accumulated_content,
            tool_calls=all_tool_calls,
            thinking=accumulated_thinking or None,
        ))

        # Token usage
        usage_data = data.get("usage", {})
        prompt_tokens = self._input_tokens_from_usage(usage_data)
        completion_tokens = _usage_int(usage_data.get("output_tokens"))
        usage = TokenStat(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            cached_input_tokens=_usage_int(usage_data.get("cache_read_input_tokens")),
            new_token_cache=_usage_int(usage_data.get("cache_creation_input_tokens")),
        )

        return messages, usage

    def _parse_stream_response(self, response_data: bytes) -> tuple:
        """Parse a streaming (SSE) Anthropic response.

        Anthropic streaming uses named events:
        - content_block_start / content_block_delta / content_block_stop
        - message_start / message_delta / message_stop
        - ping
        """
        text = response_data.decode("utf-8")
        accumulated_content = ""
        accumulated_thinking = ""
        role = "assistant"
        all_tool_calls: list = []
        current_tool_use_idx: Optional[int] = None
        usage = TokenStat()

        lines = text.split("\n")
        i = 0
        while i < len(lines):
            line = lines[i].strip()
            i += 1

            if not line:
                continue

            if line.startswith("event:"):
                # Peek at next line for data
                if i < len(lines):
                    data_line = lines[i].strip()
                    if data_line.startswith("data:"):
                        data_str = data_line[len("data:"):].strip()
                        (
                            accumulated_content, accumulated_thinking,
                            role, current_tool_use_idx, usage,
                        ) = self._process_anthropic_event(
                            data_str,
                            accumulated_content, accumulated_thinking,
                            role, all_tool_calls, current_tool_use_idx, usage,
                        )
                        i += 1
            elif line.startswith("data:"):
                data_str = line[len("data:"):].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except (json.JSONDecodeError, ValueError):
                    continue
                event_type = chunk.get("type")
                raw_usage_data = self._extract_usage(chunk)
                if not event_type and raw_usage_data:
                    prompt_tokens = max(usage.prompt_tokens, self._input_tokens_from_usage(raw_usage_data))
                    completion_tokens = max(usage.completion_tokens, _usage_int(raw_usage_data.get("output_tokens")))
                    usage = TokenStat(
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        total_tokens=prompt_tokens + completion_tokens,
                        cached_input_tokens=max(
                            usage.cached_input_tokens or 0,
                            _usage_int(raw_usage_data.get("cache_read_input_tokens")),
                        ),
                        new_token_cache=max(
                            usage.new_token_cache or 0,
                            _usage_int(raw_usage_data.get("cache_creation_input_tokens")),
                        ),
                    )
                    continue
                if event_type in ("content_block_start", "content_block_delta",
                                  "content_block_stop", "message_start",
                                  "message_delta", "message_stop"):
                    (
                        accumulated_content, accumulated_thinking,
                        role, current_tool_use_idx, usage,
                    ) = self._process_anthropic_event(
                        data_str,
                        accumulated_content, accumulated_thinking,
                        role, all_tool_calls, current_tool_use_idx, usage,
                    )

        # Clean up tool call arguments (ensure valid JSON)
        for tc in all_tool_calls:
            if isinstance(tc["arguments"], str) and tc["arguments"]:
                try:
                    tc["arguments"] = json.loads(tc["arguments"])
                except (json.JSONDecodeError, ValueError):
                    pass

        return [Message(
            role=role,
            content=accumulated_content,
            tool_calls=all_tool_calls if all_tool_calls else None,
            thinking=accumulated_thinking or None,
        )], usage

    def _process_anthropic_event(
        self,
        data_str: str,
        accumulated_content: str,
        accumulated_thinking: str,
        role: str,
        all_tool_calls: list,
        current_tool_use_idx: Optional[int],
        usage: TokenStat,
    ) -> tuple:
        """Process a single Anthropic streaming SSE event.

        Returns updated (accumulated_content, accumulated_thinking, role,
        current_tool_use_idx, usage).
        """
        try:
            chunk = json.loads(data_str)
        except (json.JSONDecodeError, ValueError):
            return accumulated_content, accumulated_thinking, role, current_tool_use_idx, usage

        event_type = chunk.get("type")
        raw_usage_data = self._extract_usage(chunk)
        if not event_type and raw_usage_data:
            prompt_tokens = max(usage.prompt_tokens, self._input_tokens_from_usage(raw_usage_data))
            completion_tokens = max(usage.completion_tokens, _usage_int(raw_usage_data.get("output_tokens")))
            return (
                accumulated_content,
                accumulated_thinking,
                role,
                current_tool_use_idx,
                TokenStat(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=prompt_tokens + completion_tokens,
                    cached_input_tokens=max(
                        usage.cached_input_tokens or 0,
                        _usage_int(raw_usage_data.get("cache_read_input_tokens")),
                    ),
                    new_token_cache=max(
                        usage.new_token_cache or 0,
                        _usage_int(raw_usage_data.get("cache_creation_input_tokens")),
                    ),
                ),
            )
        if not event_type:
            return accumulated_content, accumulated_thinking, role, current_tool_use_idx, usage

        if event_type == "message_start":
            usage_data = self._extract_usage(chunk)
            input_tokens = self._input_tokens_from_usage(usage_data)
            usage = TokenStat(
                prompt_tokens=input_tokens,
                completion_tokens=0,
                total_tokens=input_tokens,
                cached_input_tokens=_usage_int(usage_data.get("cache_read_input_tokens")),
                new_token_cache=_usage_int(usage_data.get("cache_creation_input_tokens")),
            )

        elif event_type == "content_block_start":
            block = chunk.get("content_block", {})
            block_type = block.get("type")
            if block_type == "text":
                accumulated_content = ""
            elif block_type == "thinking":
                accumulated_thinking = ""
            elif block_type == "tool_use":
                idx = len(all_tool_calls)
                all_tool_calls.append({
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "arguments": "",
                })
                current_tool_use_idx = idx

        elif event_type == "content_block_delta":
            delta = chunk.get("delta", {})
            delta_type = delta.get("type")
            if delta_type == "text_delta":
                accumulated_content += delta.get("text", "")
            elif delta_type == "thinking_delta":
                accumulated_thinking += delta.get("thinking", "")
            elif delta_type == "input_json_delta":
                partial = delta.get("partial_json", "")
                if partial and current_tool_use_idx is not None and current_tool_use_idx < len(all_tool_calls):
                    all_tool_calls[current_tool_use_idx]["arguments"] += partial

        elif event_type == "content_block_stop":
            current_tool_use_idx = None

        elif event_type == "message_delta":
            delta = chunk.get("delta", {})
            stop_reason = delta.get("stop_reason")
            if stop_reason:
                role = "assistant"
            usage_data = self._extract_usage(chunk)
            if usage_data:
                prompt_tokens = max(usage.prompt_tokens, self._input_tokens_from_usage(usage_data))
                completion_tokens = max(usage.completion_tokens, _usage_int(usage_data.get("output_tokens")))
                usage = TokenStat(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=prompt_tokens + completion_tokens,
                    cached_input_tokens=max(
                        usage.cached_input_tokens or 0,
                        _usage_int(usage_data.get("cache_read_input_tokens")),
                    ),
                    new_token_cache=max(
                        usage.new_token_cache or 0,
                        _usage_int(usage_data.get("cache_creation_input_tokens")),
                    ),
                )

        return accumulated_content, accumulated_thinking, role, current_tool_use_idx, usage


class GeminiProtocol(BaseProtocol):
    """Google Gemini (Generative Language API) protocol adapter.

    Requests use the ``generateContent`` wire format::

        POST {api_base}/models/{model}:generateContent
        POST {api_base}/models/{model}:streamGenerateContent?alt=sse

    What makes this format different from the other adapters:

    - Auth is Google's ``x-goog-api-key`` header, not a bearer token.
    - A Content only ever has role ``user`` or ``model``.  A tool result is a
      ``functionResponse`` part carried by a *user* Content; a tool call is a
      ``functionCall`` part carried by a *model* Content.
    - The system prompt is a top-level ``systemInstruction``, not a message.
    - Tools are one ``tools`` entry holding ``functionDeclarations``; their
      schema travels in ``parametersJsonSchema`` (full JSON Schema), because
      the legacy ``parameters`` field is an OpenAPI subset that rejects
      ``additionalProperties`` and friends.  Set
      ``generate_params["geminiToolSchemaField"] = "parameters"`` to send the
      sanitized legacy field instead (some third-party Gemini-compatible
      gateways only understand that one).
    - Sampling knobs live inside ``generationConfig`` (temperature, topP,
      topK, maxOutputTokens, stopSequences, responseMimeType, responseSchema,
      thinkingConfig, …); the Chat Completions spellings
      (``top_p`` / ``max_tokens`` / ``stop`` …) are folded onto Gemini's names.
    - ``usageMetadata`` rides on **every** stream chunk and is cumulative, and
      it reports thinking tokens separately (``thoughtsTokenCount``), so
      prompt + completion would otherwise come out short of
      ``totalTokenCount``.
    - Reasoning is a text part flagged ``thought: true``.  A ``functionCall``
      part can also carry an opaque ``thoughtSignature``; Gemini 3 rejects a
      follow-up request whose function calls dropped it ("Function call is
      missing a thought_signature"), so the signature is kept on the tool call
      (key ``thought_signature``) and echoed back on the next round.
    - There is no ``[DONE]`` sentinel: the SSE body simply ends.

    ``api_base`` is the API root, usually
    ``https://generativelanguage.googleapis.com/v1beta``.  A base that already
    names the model (``…/v1beta/models/gemini-2.5-pro``) or already carries a
    method suffix is accepted as well.
    """

    GENERATE_METHOD = "generateContent"
    STREAM_METHOD = "streamGenerateContent"

    #: ``generate_params`` keys that belong at the top level of the request
    #: body instead of inside ``generationConfig``.
    TOP_LEVEL_PARAMS = frozenset({
        "safetySettings", "safety_settings",
        "toolConfig", "tool_config",
        "tool_choice",           # folded into toolConfig.functionCallingConfig
        "cachedContent", "cached_content",
        "labels", "serviceTier", "service_tier", "modelStage",
    })

    #: Chat Completions / generic spellings → Gemini's camelCase names.
    PARAM_RENAMES = {
        "top_p": "topP",
        "top_k": "topK",
        "max_tokens": "maxOutputTokens",
        "max_completion_tokens": "maxOutputTokens",
        "max_output_tokens": "maxOutputTokens",
        "stop": "stopSequences",
        "stop_sequences": "stopSequences",
        "presence_penalty": "presencePenalty",
        "frequency_penalty": "frequencyPenalty",
        "candidate_count": "candidateCount",
        "response_mime_type": "responseMimeType",
        "response_schema": "responseSchema",
        "response_logprobs": "responseLogprobs",
        "thinking_config": "thinkingConfig",
        "thinking_level": "thinkingLevel",
        "safety_settings": "safetySettings",
        "tool_config": "toolConfig",
        "cached_content": "cachedContent",
        "service_tier": "serviceTier",
        "model_stage": "modelStage",
        "seed": "seed",
    }

    #: ``thinkingConfig`` sub-fields ``_apply_thinking_switch`` understands when
    #  a model config carries a plain boolean ``thinking`` switch.
    #
    #  Measured against the live API: ``thinkingBudget: -1`` (dynamic) is the one
    #  spelling that both generations accept and that actually returns thought
    #  summaries; ``includeThoughts`` alone changes nothing, because the model
    #  then thinks as little as it likes.  ``thinkingBudget: 0`` — the way the 2.5
    #  series switched thinking off — is rejected outright by the current models
    #  (400 INVALID_ARGUMENT), so "off" only hides the summary and leaves the
    #  budget to the model.  Anyone who needs an exact budget or level writes it
    #  out (``"thinking": {"thinkingLevel": "minimal"}``).
    THINKING_ON = {"thinkingBudget": -1, "includeThoughts": True}
    THINKING_OFF = {"includeThoughts": False}

    #: Keys the legacy (OpenAPI subset) ``parameters`` schema tolerates.  Used
    #  only when the model config asks for that field explicitly.
    _OPENAPI_SCHEMA_KEYS = frozenset({
        "type", "properties", "required", "items", "enum", "format",
        "description", "nullable", "default", "anyOf", "minItems", "maxItems",
        "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
        "propertyOrdering",
    })

    # ------------------------------------------------------------------
    # Request side
    # ------------------------------------------------------------------

    @classmethod
    def _endpoint_url(cls, api_base: str, model_name: str, stream: bool) -> str:
        """Build the ``generateContent`` / ``streamGenerateContent`` URL.

        Accepts the three shapes an operator actually pastes into the Setup
        page: an API root (``…/v1beta``), a root that already names the model
        (``…/v1beta/models/gemini-2.5-pro``), or a full method URL.
        """
        base = (api_base or "").strip().rstrip("/")
        method = cls.STREAM_METHOD if stream else cls.GENERATE_METHOD
        other = cls.GENERATE_METHOD if stream else cls.STREAM_METHOD
        names_model = cls._base_names_model(base)
        if base.endswith(":" + other):
            # A full method URL for the *other* mode: swap the method, and
            # remember that the base already carries the model's own name.
            base = base[: -(len(other) + 1)]
            names_model = True
        last = base.rsplit("/", 1)[-1]
        if ":" in last:
            # ``…/models/gemini-2.5-pro:generateContent``
            url = base.rsplit(":", 1)[0] + ":" + method
        elif names_model:
            url = base + ":" + method
        else:
            name = (model_name or "").strip()
            if name and not name.startswith(("models/", "tunedModels/")):
                name = "models/" + name
            url = "%s/%s" % (base.rstrip("/"), urllib.parse.quote(name, safe="/"))
            url += ":" + method
        if stream and "alt=" not in url:
            url += "?alt=sse"
        return url

    @staticmethod
    def _base_names_model(base: str) -> bool:
        """Whether *base* already ends in the model's resource name.

        Google's console prints each model as ``models/<name>``, so people paste
        ``…/v1beta/models/gemini-3.5-flash-lite`` as the API address.  Appending
        ``/models/<model_name>`` to that asks for a model called
        ``models/…/models/…`` and the upstream answers 404.
        """
        segments = [segment for segment in base.rstrip("/").split("/") if segment]
        if len(segments) < 2:
            return False
        return segments[-2] in ("models", "tunedModels")

    def build_request(
        self,
        config: ModelConfig,
        messages: list,
        tools: Optional[list] = None,
        stream: bool = False,
    ) -> tuple:
        """Build a Gemini ``generateContent`` request.

        Args:
            config: Model configuration with endpoint details.
            messages: List of Message objects for the conversation.
            tools: Optional list of ToolConfig objects to include.
            stream: Whether to request streaming response.

        Returns:
            A tuple of (url, headers, body_bytes).
        """
        url = self._endpoint_url(config.api_base, config.model_name, stream)

        headers = {"Content-Type": "application/json"}
        if config.api_key:
            headers["x-goog-api-key"] = config.api_key
        if stream:
            headers["Accept"] = "text/event-stream"

        contents, system_parts = self._encode_contents(messages)

        body: dict = {"contents": contents}
        if system_parts:
            body["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(system_parts)}],
            }

        generation_config: dict = {}
        tool_config: dict = {}
        for key, value in dict(config.generate_params or {}).items():
            if key in ("geminiToolSchemaField", "thinking"):
                # Adapter-level switches, never forwarded as-is.
                continue
            if key in ("tool_choice", "toolConfig", "tool_config"):
                self._merge_tool_config(value, tool_config)
                continue
            if key in self.TOP_LEVEL_PARAMS:
                body[self.PARAM_RENAMES.get(key, key)] = value
                continue
            generation_config[self.PARAM_RENAMES.get(key, key)] = value

        self._apply_thinking_switch(config, generation_config)
        if generation_config:
            body["generationConfig"] = generation_config
        if tool_config:
            body["toolConfig"] = tool_config

        if tools:
            schema_field = str(
                (config.generate_params or {}).get("geminiToolSchemaField", "")
            ).strip()
            declarations = [
                self._encode_tool(tool, legacy=schema_field == "parameters")
                for tool in tools
            ]
            if declarations:
                body["tools"] = [{"functionDeclarations": declarations}]

        body_bytes = json.dumps(body).encode("utf-8")
        self._dump_request_if_debug(body)
        return (url, headers, body_bytes)

    @staticmethod
    def _merge_tool_config(value, tool_config: dict) -> None:
        """Fold a tool-choice setting into ``toolConfig.functionCallingConfig``.

        Accepts both Gemini's own object form and the Chat Completions string
        form (``"auto"`` / ``"none"`` / ``"required"``), so a config written
        against another protocol still means the same thing here.
        """
        if isinstance(value, str) and value:
            mode = {"required": "ANY", "any": "ANY", "none": "NONE"}.get(
                value.lower(), value.upper()
            )
            tool_config.setdefault("functionCallingConfig", {})["mode"] = mode
            return
        if not isinstance(value, dict):
            return
        if "functionCallingConfig" in value or "streamFunctionCallArguments" in value:
            tool_config.update(value)
            return
        # Bare {"mode": "ANY", "allowedFunctionNames": [...]}
        tool_config["functionCallingConfig"] = value

    @staticmethod
    def _apply_thinking_switch(config: ModelConfig, generation_config: dict) -> None:
        """Map a plain boolean ``thinking`` switch onto ``thinkingConfig``.

        ``generate_params`` may already carry a full ``thinkingConfig``; that
        wins.  The boolean form exists because the model form's other protocols
        spell the same opt-in that way (Ollama's ``think``).
        """
        params = dict(config.generate_params or {})
        thinking = params.get("thinking")
        if thinking is None:
            return
        if isinstance(thinking, dict):
            generation_config.setdefault("thinkingConfig", {}).update(thinking)
            return
        if thinking is False:
            generation_config["thinkingConfig"] = dict(GeminiProtocol.THINKING_OFF)
        else:
            generation_config.setdefault(
                "thinkingConfig", dict(GeminiProtocol.THINKING_ON)
            )

    def _encode_contents(self, messages: list) -> tuple:
        """Encode messages into Gemini Contents.

        Returns ``(contents, system_parts)``: system prompts are lifted out to
        the top-level ``systemInstruction``, and consecutive tool results share
        one ``user`` Content — Gemini expects every function call to be answered
        in a single turn.
        """
        contents: list = []
        system_parts: list = []
        pending_tool_content: Optional[dict] = None

        for msg in messages:
            if msg.role == "system":
                content = (msg.content or "").strip()
                if content:
                    system_parts.append(content)
                continue

            if msg.role == "tool":
                content = self._encode_function_response(msg)
                if content is None:
                    continue
                if pending_tool_content is not None:
                    pending_tool_content["parts"].extend(content["parts"])
                else:
                    pending_tool_content = content
                    contents.append(content)
                continue

            pending_tool_content = None
            encoded = self._encode_message(msg)
            if encoded is not None:
                contents.append(encoded)

        return contents, system_parts

    def _encode_message(self, msg: Message) -> Optional[dict]:
        """Encode one Message into a Gemini Content (``None`` if empty)."""
        # Gemini only knows two roles; anything else arrives as a user turn.
        role = "model" if msg.role == "assistant" else "user"
        parts: list = []

        if msg.content:
            parts.append({"text": msg.content})

        if msg.images:
            for img_data in msg.images:
                raw_base64 = self._convert_image_to_base64(img_data)
                parts.append({
                    "inlineData": {
                        "mimeType": self._guess_mime(img_data, "image/jpeg"),
                        "data": raw_base64,
                    },
                })

        if msg.audio:
            parts.append({
                "inlineData": {
                    "mimeType": self._guess_mime(msg.audio, "audio/wav"),
                    "data": msg.audio.split(",", 1)[1]
                    if msg.audio.startswith("data:") else msg.audio,
                },
            })

        if msg.tool_calls:
            for call_id, name, arguments, signature in self._iter_tool_calls(msg):
                call: dict = {"name": name, "args": arguments}
                if call_id:
                    call["id"] = call_id
                part: dict = {"functionCall": call}
                if signature:
                    # Gemini 3 requires it back on the functionCall part; a
                    # signature attached anywhere else in the Content is
                    # rejected with "Function call is missing a
                    # thought_signature".
                    part["thoughtSignature"] = signature
                parts.append(part)

        if not parts:
            # An empty Content is a 400 ("parts should not be empty").  Keep a
            # placeholder so the turn's position in the dialogue survives.
            parts = [{"text": " "}] if role == "user" else []
            if not parts:
                return None
        return {"role": role, "parts": parts}

    @staticmethod
    def _iter_tool_calls(msg: Message):
        """Yield ``(call_id, name, arguments, thought_signature)`` per call.

        ``arguments`` is always an object: that is what Gemini's
        ``functionCall.args`` takes, and it is what came out of the model in
        the first place (a JSON string is parsed back, with the raw text kept
        under ``{"input": …}`` rather than dropped if it is not JSON).
        """
        for tc in msg.tool_calls or []:
            if not isinstance(tc, dict):
                continue
            call_id = tc.get("id") or tc.get("tool_use_id") or ""
            name = tc.get("name") or "unknown"
            arguments = tc.get("arguments", {})
            if isinstance(arguments, str):
                if not arguments.strip():
                    arguments = {}
                else:
                    try:
                        parsed = json.loads(arguments)
                    except (json.JSONDecodeError, ValueError):
                        parsed = None
                    if parsed is None:
                        arguments = {"input": arguments}
                    elif not isinstance(parsed, dict):
                        # A call whose arguments are a bare list or scalar:
                        # args must be an object, so name the value instead.
                        arguments = {"result": parsed}
                    else:
                        arguments = parsed
            elif not isinstance(arguments, dict):
                arguments = {} if arguments is None else {"result": arguments}
            yield call_id, name, arguments, tc.get("thought_signature") or ""

    def _encode_function_response(self, msg: Message) -> Optional[dict]:
        """Encode a tool result as a ``functionResponse`` part on a user turn."""
        payload = msg.content if msg.content is not None else ""
        parsed = None
        if isinstance(payload, str) and payload.strip():
            try:
                parsed = json.loads(payload)
            except (json.JSONDecodeError, ValueError):
                parsed = None
        if isinstance(parsed, dict):
            response = parsed
        else:
            # ``response`` must be an object; anything else (plain text, a JSON
            # array, a number, an empty result) is wrapped so the model can
            # still tell what it is looking at.
            response = {"result": payload if payload != "" else None}
        part = {
            "functionResponse": {
                "name": msg.name or msg.tool_use_id or "tool_result",
                "response": response,
            },
        }
        images = []
        for img_data in msg.images or []:
            images.append({
                "inlineData": {
                    "mimeType": self._guess_mime(img_data, "image/jpeg"),
                    "data": self._convert_image_to_base64(img_data),
                },
            })
        return {"role": "user", "parts": [part] + images}

    def _encode_tool(self, tool: ToolConfig, legacy: bool = False) -> dict:
        """Encode a ToolConfig into a Gemini functionDeclaration."""
        parameters = tool.parameters or {"type": "object", "properties": {}}
        declaration: dict = {"name": tool.name, "description": tool.description or ""}
        if legacy:
            declaration["parameters"] = self._to_openapi_schema(parameters)
        else:
            declaration["parametersJsonSchema"] = self._clean_json_schema(parameters)
        return declaration

    @classmethod
    def _to_openapi_schema(cls, schema):
        """Strip everything the legacy ``parameters`` field rejects.

        Google validates that field against an OpenAPI subset: an
        ``additionalProperties`` key anywhere in it is a 400.  Dropping the
        extras loses no information the model can act on.
        """
        if isinstance(schema, dict):
            cleaned = {
                key: cls._to_openapi_schema(value)
                for key, value in schema.items()
                if key in cls._OPENAPI_SCHEMA_KEYS
            }
            if "properties" in cleaned:
                cleaned["properties"] = {
                    name: cls._to_openapi_schema(sub)
                    for name, sub in (schema.get("properties") or {}).items()
                }
            if "items" in cleaned and isinstance(schema.get("items"), dict):
                cleaned["items"] = cls._to_openapi_schema(schema["items"])
            if "type" not in cleaned:
                cleaned["type"] = "object" if "properties" in cleaned else "string"
            return cleaned
        if isinstance(schema, list):
            return [cls._to_openapi_schema(item) for item in schema]
        return schema

    @staticmethod
    def _clean_json_schema(schema):
        """Drop the JSON-Schema keys that name the document itself.

        ``parametersJsonSchema`` takes a full JSON Schema, so the only things
        worth removing are the identity keys, which a gateway has no use for.
        """
        if isinstance(schema, dict):
            return {
                key: GeminiProtocol._clean_json_schema(value)
                for key, value in schema.items()
                if key not in ("$schema", "$id", "$comment")
            }
        if isinstance(schema, list):
            return [GeminiProtocol._clean_json_schema(item) for item in schema]
        return schema

    @staticmethod
    def _guess_mime(source: str, default: str) -> str:
        """MIME type of a data URI, or *default* for a path/URL/raw base64."""
        if isinstance(source, str) and source.startswith("data:"):
            meta = source.split(",", 1)[0]
            if ";" in meta:
                meta = meta.split(";", 1)[0]
            mime = meta[len("data:"):].strip()
            if mime and "/" in mime:
                return mime
        return default

    # ------------------------------------------------------------------
    # Response side
    # ------------------------------------------------------------------

    @staticmethod
    def _iter_candidate_parts(chunk: dict) -> list:
        """Parts of the first candidate of one response / stream chunk."""
        candidates = chunk.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            return []
        first = candidates[0] if isinstance(candidates[0], dict) else {}
        content = first.get("content") if isinstance(first, dict) else None
        parts = content.get("parts") if isinstance(content, dict) else None
        return [part for part in (parts or []) if isinstance(part, dict)]

    #: ``finishReason`` values that mean "the upstream refused to answer", as
    #  opposed to running out of tokens or hitting a stop sequence.
    _BLOCKED_FINISH_REASONS = frozenset({
        "SAFETY", "RECITATION", "PROHIBITED_CONTENT", "SPII", "BLOCKLIST",
        "IMAGE_SAFETY",
    })

    @classmethod
    def _block_reason(cls, chunk: dict) -> str:
        """Why the upstream answered with nothing to show.

        A refused prompt is **HTTP 200**: the block is reported in
        ``promptFeedback.blockReason`` when the whole prompt is rejected, and in
        the candidate's ``finishReason`` when generation was stopped mid-way.
        Nothing else in this runtime looks at finish reasons, so without this a
        refusal is an empty assistant turn and the operator cannot tell a safety
        block from a model that had nothing to say.
        """
        feedback = chunk.get("promptFeedback")
        if isinstance(feedback, dict) and feedback.get("blockReason"):
            return str(feedback["blockReason"])
        candidates = chunk.get("candidates")
        if isinstance(candidates, list) and candidates:
            first = candidates[0] if isinstance(candidates[0], dict) else {}
            reason = str(first.get("finishReason") or "")
            if reason in cls._BLOCKED_FINISH_REASONS and not cls._iter_candidate_parts(chunk):
                return reason
        return ""

    @staticmethod
    def _usage_fields(chunk: dict) -> dict:
        """usageMetadata of a chunk, with the fields this adapter reads."""
        raw = chunk.get("usageMetadata")
        if not isinstance(raw, dict):
            return {}
        return {
            "prompt": _usage_int(raw.get("promptTokenCount")),
            "completion": _usage_int(raw.get("candidatesTokenCount")),
            "thoughts": _usage_int(raw.get("thoughtsTokenCount")),
            "cached": _usage_int(raw.get("cachedContentTokenCount")),
        }

    @staticmethod
    def _parts_to_message(part: dict, pending_signature: str) -> Optional[Message]:
        """One Gemini part → the Message frame this runtime streams for it.

        ``pending_signature`` is the most recent ``thoughtSignature`` seen in
        the same part list: a functionCall part that carries no signature of
        its own inherits it.  Returns ``None`` for parts that carry nothing to
        show (a signature-only part, an empty text delta).
        """
        text = part.get("text")
        if text is not None:
            signature = part.get("thoughtSignature") or ""
            if not text:
                return None
            if part.get("thought"):
                return Message(role="assistant", content="", thinking=text)
            return Message(role="assistant", content=text)

        call = part.get("functionCall")
        if isinstance(call, dict):
            arguments = call.get("args", call.get("arguments", {}))
            entry: dict = {
                "id": call.get("id") or "",
                "name": call.get("name") or "",
                # Kept as an object: the runtime accepts a dict here and it is
                # what Gemini wants back on the next round.
                "arguments": arguments if isinstance(arguments, dict) else {},
            }
            signature = part.get("thoughtSignature") or pending_signature
            if signature:
                entry["thought_signature"] = signature
            return Message(role="assistant", content="", tool_calls=[entry])

        inline = part.get("inlineData")
        if isinstance(inline, dict) and inline.get("data"):
            return Message(role="assistant", content="", images=[inline["data"]])

        return None

    @staticmethod
    def _leading_signature(parts: list) -> str:
        """The signature that this part list's unsigned calls belong to.

        Seen both ways against the live API: riding on the ``functionCall`` part
        itself, and — on a streamed turn — on a *separate*, empty text part that
        trails the calls it summarised.  Either way it is the reasoning token the
        next round has to hand back for those calls, so the part list is scanned
        for it before its parts become messages.
        """
        for part in parts:
            signature = part.get("thoughtSignature")
            if signature:
                return str(signature)
        return ""

    def parse_stream(self, http_resp: object) -> Iterator[Message]:
        """Parse a Gemini ``streamGenerateContent?alt=sse`` stream.

        Every chunk carries the parts produced so far in that chunk (a
        functionCall arrives complete, not in argument deltas) plus a
        cumulative ``usageMetadata``, and the stream ends without a ``[DONE]``
        sentinel.  A text part with ``thought: true`` is the reasoning trace
        and streams as thinking; the same part list's ``thoughtSignature`` is
        attached to the tool calls it belongs to so a tool round can be echoed
        back.
        """
        seen_usage = False
        usage = {"prompt": 0, "completion": 0, "thoughts": 0, "cached": 0}
        produced = False
        blocked = ""

        for raw_line in http_resp:
            if isinstance(raw_line, bytes):
                line = raw_line.decode("utf-8", errors="replace")
            else:
                line = raw_line
            line = line.strip()
            if not line.startswith("data:"):
                continue

            data_str = line[len("data:"):].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except (json.JSONDecodeError, ValueError):
                continue

            if not blocked:
                blocked = self._block_reason(chunk)

            fields = self._usage_fields(chunk)
            if fields:
                seen_usage = True
                # Cumulative per chunk: keep the high-water mark.
                for key, value in fields.items():
                    if value > usage[key]:
                        usage[key] = value

            # A signature can trail the functionCall it belongs to inside one
            # part list, so the chunk starts with the first one it contains and
            # then follows the parts as they arrive.
            parts = self._iter_candidate_parts(chunk)
            pending_signature = self._leading_signature(parts)
            for part in parts:
                if part.get("thoughtSignature"):
                    pending_signature = part["thoughtSignature"]
                message = self._parts_to_message(part, pending_signature)
                if message is not None:
                    produced = True
                    yield message

        if blocked and not produced:
            # Same as in _collect: a refused prompt is an HTTP 200 with nothing
            # to show, and an empty stream reads as a working endpoint.
            yield Message(
                role="assistant", content="",
                thinking="The request was refused before any content was "
                         "generated ({}).".format(blocked),
            )

        prompt_tokens = usage["prompt"]
        # Gemini bills thinking tokens separately from the candidate text, but
        # this runtime's completion count is "everything the model produced".
        completion_tokens = usage["completion"] + usage["thoughts"]
        yield Message(
            role="usage",
            content=json.dumps(_usage_payload(
                prompt_tokens,
                completion_tokens,
                cached_input_tokens=usage["cached"],
                new_token_cache=None,
                usage_reported=seen_usage,
            )),
        )

    def _collect(self, chunks) -> tuple:
        """Fold a sequence of response chunks into one assistant turn.

        Shared by the non-streaming and buffered-streaming parsers, because
        Gemini's chunk shape is the same either way.
        """
        content_parts: list = []
        thinking_parts: list = []
        images: list = []
        tool_calls: list = []
        usage = {"prompt": 0, "completion": 0, "thoughts": 0, "cached": 0}
        blocked = ""

        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            if not blocked:
                blocked = self._block_reason(chunk)
            fields = self._usage_fields(chunk)
            for key, value in fields.items():
                if value > usage[key]:
                    usage[key] = value

            parts = self._iter_candidate_parts(chunk)
            pending_signature = self._leading_signature(parts)
            for part in parts:
                if part.get("thoughtSignature"):
                    pending_signature = part["thoughtSignature"]
                message = self._parts_to_message(part, pending_signature)
                if message is None:
                    continue
                if message.tool_calls:
                    tool_calls.extend(message.tool_calls)
                elif message.images:
                    images.extend(message.images)
                elif message.thinking:
                    thinking_parts.append(message.thinking)
                elif message.content:
                    content_parts.append(message.content)

        prompt_tokens = usage["prompt"]
        # Thinking tokens are billed apart from the visible answer, but "what
        # the model produced" is the sum of the two -- that is the only way
        # prompt + completion adds up to Gemini's own totalTokenCount.
        completion_tokens = usage["completion"] + usage["thoughts"]
        thinking = "".join(thinking_parts) or None
        if blocked and not (content_parts or tool_calls or images or thinking_parts):
            # An empty turn tells nobody anything; a refusal told in the model's
            # own words (its finish reason) does.
            thinking = "The request was refused before any content was generated ({}).".format(
                blocked)
        return (
            Message(
                role="assistant",
                content="".join(content_parts),
                tool_calls=tool_calls or None,
                thinking=thinking,
                images=images or None,
            ),
            prompt_tokens,
            completion_tokens,
            usage["cached"],
        )

    def _parse_non_stream_response(self, response_data: bytes) -> tuple:
        """Parse a non-streaming ``generateContent`` response."""
        data = json.loads(response_data.decode("utf-8"))
        message, prompt, completion, cached = self._collect([data])
        usage = TokenStat(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            cached_input_tokens=cached,
            new_token_cache=None,
        )
        return [message], usage

    def _parse_stream_response(self, response_data: bytes) -> tuple:
        """Parse a buffered ``streamGenerateContent?alt=sse`` body."""
        chunks = []
        for line in response_data.decode("utf-8").splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if payload == "[DONE]":
                break
            try:
                chunks.append(json.loads(payload))
            except (json.JSONDecodeError, ValueError):
                continue
        message, prompt, completion, cached = self._collect(chunks)
        usage = TokenStat(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            cached_input_tokens=cached,
            new_token_cache=None,
        )
        return [message], usage


# Protocol name to adapter class mapping
PROTOCOL_MAP = {
    "openai": OpenAIProtocol,
    "responses": OpenAIResponsesProtocol,
    "openai-responses": OpenAIResponsesProtocol,
    "ollama": OllamaProtocol,
    "anthropic": AnthropicProtocol,
    # Google's Generative Language API. "google" / "gemini" are the spellings a
    # person reaches for; "generative-language" is the API's own name.
    "gemini": GeminiProtocol,
    "google": GeminiProtocol,
    "generative-language": GeminiProtocol,
}
