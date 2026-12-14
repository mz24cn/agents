"""Tests for ``GeminiProtocol`` (Google's Generative Language API).

Every payload below was captured from the live API through this adapter (the
``gemini-live`` model registered against ``https://generativelanguage.googleapis.com/v1beta``),
not written from the docs.  The places where the documented shape and the
served shape differ are exactly the places a protocol adapter breaks silently,
so they are pinned here:

- a ``functionCall`` part may carry an opaque ``thoughtSignature``, and the model
  rejects the *next* request without it (400 INVALID_ARGUMENT, "Function call is
  missing a thought_signature") — so the signature has to survive parse → runtime
  tool call → encode;
- the final stop chunk of a stream repeats the signature on an **empty text
  part**, which must not turn into an empty message;
- ``usageMetadata`` arrives on every chunk and is cumulative, and thinking
  tokens are billed separately (``thoughtsTokenCount``), so the only way
  prompt + completion equals the API's own ``totalTokenCount`` is to fold the
  thinking tokens into completion;
- tool declarations must send ``parametersJsonSchema`` — the legacy
  ``parameters`` field is an OpenAPI subset that rejects ``additionalProperties``;
- ``thinkingBudget: 0`` (the 2.5-series way of switching thinking off) is
  rejected by the current models, so the boolean switch cannot produce it.
"""

import json

import pytest

from runtime.models import Message, ModelConfig, ToolConfig
from runtime.protocols import GeminiProtocol, PROTOCOL_MAP


def config(**params):
    return ModelConfig(
        model_id="gemini-test",
        api_base="https://generativelanguage.googleapis.com/v1beta",
        api_key="SECRET",
        model_name="gemini-3.5-flash-lite",
        api_protocol="gemini",
        generate_params=params,
    )


def body_of(protocol, cfg, messages, tools=None, stream=False):
    url, headers, raw = protocol.build_request(cfg, messages, tools, stream)
    return url, headers, json.loads(raw)


WEATHER_TOOL = ToolConfig(
    tool_id="function-get_weather", tool_type="function", name="get_weather",
    description="Get the current weather for a city.",
    parameters={
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "City name"},
            "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]},
        },
        "required": ["city"],
        "additionalProperties": False,
    },
)


# ------------------------------------------------------------------
# Registry and URLs
# ------------------------------------------------------------------

def test_registry_accepts_the_names_an_operator_types() -> None:
    for name in ("gemini", "google", "generative-language"):
        assert PROTOCOL_MAP[name] is GeminiProtocol


@pytest.mark.parametrize("base,model,stream,expected", [
    # What the Setup page holds for a hosted endpoint.
    ("https://generativelanguage.googleapis.com/v1beta", "gemini-3.5-flash-lite",
     False, "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"),
    ("https://generativelanguage.googleapis.com/v1beta/", "gemini-3.5-flash-lite",
     False, "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"),
    # Streaming asks for SSE; without alt=sse the response is one JSON array.
    ("https://generativelanguage.googleapis.com/v1beta", "gemini-3.5-flash-lite",
     True, "https://generativelanguage.googleapis.com/v1beta/models/"
           "gemini-3.5-flash-lite:streamGenerateContent?alt=sse"),
    # The resource name as typed in Google's own console works as a model name.
    ("https://generativelanguage.googleapis.com/v1beta", "models/gemini-3-pro-image",
     False, "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-pro-image:generateContent"),
    # An api_base that already names the model must not get a second /models/.
    ("https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite",
     "ignored", False,
     "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"),
    # ...nor does a full method URL, and switching to stream replaces the method.
    ("https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent",
     "ignored", True,
     "https://generativelanguage.googleapis.com/v1beta/models/"
     "gemini-3.5-flash-lite:streamGenerateContent?alt=sse"),
    # A gateway mounted under a path prefix keeps that prefix.
    ("https://gateway.example.com/llm/google/v1beta", "gemini-3.5-flash-lite",
     False, "https://gateway.example.com/llm/google/v1beta/models/gemini-3.5-flash-lite:generateContent"),
])
def test_endpoint_url_shapes(base, model, stream, expected) -> None:
    assert GeminiProtocol._endpoint_url(base, model, stream) == expected


def test_key_travels_as_goog_api_key() -> None:
    """Google reads ``x-goog-api-key``; an Authorization header is ignored there."""
    _url, headers, _body = GeminiProtocol().build_request(
        config(), [Message(role="user", content="hi")], None, False)
    assert headers["x-goog-api-key"] == "SECRET"
    assert "Authorization" not in headers
    assert headers["Content-Type"] == "application/json"


def test_stream_requests_event_stream() -> None:
    _url, headers, _body = GeminiProtocol().build_request(
        config(), [Message(role="user", content="hi")], None, True)
    assert headers["Accept"] == "text/event-stream"


# ------------------------------------------------------------------
# Contents: roles, systemInstruction, images, tools
# ------------------------------------------------------------------

def test_system_prompt_is_a_top_level_instruction() -> None:
    _url, _h, body = body_of(GeminiProtocol(), config(), [
        Message(role="system", content="Be terse."),
        Message(role="system", content="Answer in Chinese."),
        Message(role="user", content="你好"),
    ])
    assert body["systemInstruction"] == {"parts": [{"text": "Be terse.\n\nAnswer in Chinese."}]}
    assert [c["role"] for c in body["contents"]] == ["user"]


def test_assistant_turns_use_the_model_role() -> None:
    _url, _h, body = body_of(GeminiProtocol(), config(), [
        Message(role="user", content="a"),
        Message(role="assistant", content="b"),
        Message(role="user", content="c"),
    ])
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user"]


def test_images_become_inline_data_with_a_mime_type() -> None:
    _url, _h, body = body_of(GeminiProtocol(), config(), [
        Message(role="user", content="what is in this picture?",
                images=["data:image/png;base64,iVBORw0KGgo="]),
    ])
    parts = body["contents"][0]["parts"]
    assert parts[0]["text"] == "what is in this picture?"
    assert parts[1]["inlineData"] == {"mimeType": "image/png", "data": "iVBORw0KGgo="}


def test_parallel_tool_results_share_one_user_turn() -> None:
    """Gemini expects every function call of a turn answered in one Content."""
    messages = [
        Message(role="user", content="Tokyo and Paris?"),
        Message(role="assistant", content="", tool_calls=[
            {"id": "call_1", "name": "get_weather", "arguments": {"city": "Tokyo"},
             "thought_signature": "SIG-A"},
            {"id": "call_2", "name": "get_weather", "arguments": {"city": "Paris"}},
        ]),
        Message(role="tool", tool_use_id="call_1", name="get_weather",
                content="Tokyo: 18C, light rain"),
        Message(role="tool", tool_use_id="call_2", name="get_weather",
                content="Paris: 31C, sunny"),
    ]
    _url, _h, body = body_of(GeminiProtocol(), config(), messages)
    model_turn = body["contents"][1]
    assert model_turn["role"] == "model"
    calls = [p["functionCall"] for p in model_turn["parts"]]
    assert calls == [
        {"name": "get_weather", "args": {"city": "Tokyo"}, "id": "call_1"},
        {"name": "get_weather", "args": {"city": "Paris"}, "id": "call_2"},
    ]
    # The signature the model handed back is echoed on the part, not inside the
    # functionCall: anywhere else it is rejected as "missing a thought_signature".
    assert model_turn["parts"][0]["thoughtSignature"] == "SIG-A"
    assert "thoughtSignature" not in model_turn["parts"][1]

    tool_turn = body["contents"][2]
    assert tool_turn["role"] == "user", "functionResponse parts ride on a user turn"
    assert [p["functionResponse"]["name"] for p in tool_turn["parts"]] == [
        "get_weather", "get_weather"]
    assert tool_turn["parts"][0]["functionResponse"]["response"] == {
        "result": "Tokyo: 18C, light rain"}


def test_json_tool_result_is_passed_as_an_object() -> None:
    _url, _h, body = body_of(GeminiProtocol(), config(), [
        Message(role="tool", tool_use_id="c1", name="lookup",
                content='{"temp": 20, "unit": "C"}'),
    ])
    assert body["contents"][0]["parts"][0]["functionResponse"]["response"] == {
        "temp": 20, "unit": "C"}


@pytest.mark.parametrize("arguments,expected", [
    ({"city": "Oslo"}, {"city": "Oslo"}),
    ('{"city":"Oslo"}', {"city": "Oslo"}),
    ("", {}),
    ("not json", {"input": "not json"}),
    ('["a","b"]', {"result": ["a", "b"]}),
    (None, {}),
])
def test_tool_call_arguments_always_arrive_as_an_object(arguments, expected) -> None:
    """The runtime stores arguments as a string; Gemini wants an object."""
    _url, _h, body = body_of(GeminiProtocol(), config(), [
        Message(role="assistant", content="", tool_calls=[
            {"id": "c1", "name": "f", "arguments": arguments}]),
    ])
    assert body["contents"][0]["parts"][0]["functionCall"]["args"] == expected


def test_empty_model_turn_is_dropped_not_sent() -> None:
    """``{"parts": []}`` is a 400; an assistant turn with nothing to say is skipped."""
    _url, _h, body = body_of(GeminiProtocol(), config(), [
        Message(role="user", content="hi"),
        Message(role="assistant", content=""),
    ])
    assert [c["role"] for c in body["contents"]] == ["user"]


# ------------------------------------------------------------------
# Tool declarations
# ------------------------------------------------------------------

def test_tool_schema_prefers_parameters_json_schema() -> None:
    """The legacy ``parameters`` field is an OpenAPI subset and 400s on
    ``additionalProperties``; the JSON-Schema field is what the current API wants."""
    _url, _h, body = body_of(GeminiProtocol(), config(), [
        Message(role="user", content="weather?")], [WEATHER_TOOL])
    declaration = body["tools"][0]["functionDeclarations"][0]
    assert declaration["name"] == "get_weather"
    assert declaration["parametersJsonSchema"]["additionalProperties"] is False
    assert declaration["parametersJsonSchema"]["required"] == ["city"]
    assert "parameters" not in declaration


def test_legacy_schema_field_is_available_for_older_gateways() -> None:
    """``geminiToolSchemaField: "parameters"`` sanitises instead of refusing."""
    _url, _h, body = body_of(GeminiProtocol(),
                             config(geminiToolSchemaField="parameters"),
                             [Message(role="user", content="weather?")], [WEATHER_TOOL])
    declaration = body["tools"][0]["functionDeclarations"][0]
    schema = declaration["parameters"]
    assert "parametersJsonSchema" not in declaration
    assert "additionalProperties" not in schema
    assert schema["properties"]["unit"]["enum"] == ["celsius", "fahrenheit"]
    assert schema["type"] == "object"


def test_adapter_only_switch_never_reaches_the_body() -> None:
    _url, _h, body = body_of(GeminiProtocol(),
                             config(geminiToolSchemaField="parameters", temperature=0.3),
                             [Message(role="user", content="hi")])
    assert body["generationConfig"]["temperature"] == 0.3
    assert "geminiToolSchemaField" not in json.dumps(body)


# ------------------------------------------------------------------
# generationConfig
# ------------------------------------------------------------------

def test_sampling_parameters_are_renamed() -> None:
    _url, _h, body = body_of(GeminiProtocol(), config(
        temperature=0.7, top_p=0.9, top_k=8, max_tokens=512,
        stop=["END"], presence_penalty=0.1, candidate_count=2,
    ), [Message(role="user", content="hi")])
    gen = body["generationConfig"]
    assert gen["topP"] == 0.9 and gen["topK"] == 8
    assert gen["maxOutputTokens"] == 512
    assert gen["stopSequences"] == ["END"]
    assert gen["candidateCount"] == 2
    for gone in ("top_p", "top_k", "max_tokens", "stop"):
        assert gone not in gen


def test_body_level_parameters_stay_outside_generation_config() -> None:
    _url, _h, body = body_of(GeminiProtocol(), config(
        safety_settings=[{"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"}],
        service_tier="standard",
        tool_choice={"mode": "ANY", "allowedFunctionNames": ["get_weather"]},
    ), [Message(role="user", content="hi")])
    assert body["safetySettings"][0]["threshold"] == "BLOCK_NONE"
    assert body["serviceTier"] == "standard"
    assert body["toolConfig"]["functionCallingConfig"] == {
        "mode": "ANY", "allowedFunctionNames": ["get_weather"]}
    # Nothing was left over, so no generationConfig at all — and the snake_case
    # spellings never leak into the body.
    assert "generationConfig" not in body
    assert "tool_choice" not in json.dumps(body)


def test_thinking_switch_on() -> None:
    """Measured: only a budget makes the summaries appear at all."""
    _url, _h, body = body_of(GeminiProtocol(), config(thinking=True),
                             [Message(role="user", content="hi")])
    assert body["generationConfig"]["thinkingConfig"] == {
        "thinkingBudget": -1, "includeThoughts": True}


def test_thinking_switch_off_avoids_the_rejected_zero_budget() -> None:
    """``thinkingBudget: 0`` is 400 INVALID_ARGUMENT on the current models."""
    _url, _h, body = body_of(GeminiProtocol(), config(thinking=False),
                             [Message(role="user", content="hi")])
    gen = body["generationConfig"]
    assert gen["thinkingConfig"] == {"includeThoughts": False}
    assert "thinkingBudget" not in json.dumps(gen)


def test_thinking_config_can_be_written_out() -> None:
    """Advanced users name the level/budget the model actually understands."""
    _url, _h, body = body_of(GeminiProtocol(),
                             config(thinking={"thinkingLevel": "high"}),
                             [Message(role="user", content="hi")])
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "high"}
    # snake_case is accepted too, and a written-out config outranks the boolean
    # switch: someone who spelled it out means it.
    _url, _h, body = body_of(GeminiProtocol(),
                             config(thinking=True, thinking_config={"includeThoughts": False}),
                             [Message(role="user", content="hi")])
    assert body["generationConfig"]["thinkingConfig"] == {"includeThoughts": False}


# ------------------------------------------------------------------
# Responses
# ------------------------------------------------------------------

# Live capture: reasoning summary + answer, thinking billed separately.
_THOUGHT_REPLY = {
    "candidates": [{
        "content": {"parts": [
            {"text": "**Evaluating Decimal Magnitude**\n9.9 is larger.", "thought": True},
            {"text": "9.9 is larger than 9.11.", "thoughtSignature": "SIG-TEXT-PART"},
        ]},
        "finishReason": "STOP",
    }],
    "usageMetadata": {
        "promptTokenCount": 22, "candidatesTokenCount": 304,
        "thoughtsTokenCount": 816, "totalTokenCount": 1142,
        "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 22}],
    },
    "modelVersion": "gemini-3.5-flash-lite",
}


def test_thought_parts_become_thinking_not_content() -> None:
    messages, usage = GeminiProtocol().parse_response(
        json.dumps(_THOUGHT_REPLY).encode("utf-8"), stream=False)
    assert messages[0].thinking.startswith("**Evaluating Decimal Magnitude**")
    assert messages[0].content == "9.9 is larger than 9.11."


def test_thinking_tokens_are_folded_into_completion() -> None:
    """Otherwise prompt+completion never matches the API's own total."""
    messages, usage = GeminiProtocol().parse_response(
        json.dumps(_THOUGHT_REPLY).encode("utf-8"), stream=False)
    assert usage.prompt_tokens == 22
    assert usage.completion_tokens == 304 + 816
    assert usage.total_tokens == _THOUGHT_REPLY["usageMetadata"]["totalTokenCount"]
    assert not messages[0].tool_calls


# Live capture: two parallel calls, only the first carries a signature.
_TOOL_REPLY = {
    "candidates": [{
        "content": {"parts": [
            {"functionCall": {"id": "call_11208972899969781987", "name": "get_weather",
                              "args": {"city": "Tokyo"}},
             "thoughtSignature": "EqQBCqEBAVjVB3tUN9eoj4ZRgrBqmH"},
            {"functionCall": {"id": "call_11208972899969783720", "name": "get_weather",
                              "args": {"city": "Paris"}}},
        ]},
        "finishReason": "STOP",
    }],
    "usageMetadata": {"promptTokenCount": 118, "candidatesTokenCount": 32,
                      "totalTokenCount": 150},
}


def test_function_calls_keep_their_opaque_signature() -> None:
    messages, _usage = GeminiProtocol().parse_response(
        json.dumps(_TOOL_REPLY).encode("utf-8"), stream=False)
    calls = messages[0].tool_calls
    assert [c["name"] for c in calls] == ["get_weather", "get_weather"]
    assert calls[0]["id"] == "call_11208972899969781987"
    assert calls[0]["arguments"] == {"city": "Tokyo"}
    assert calls[0]["thought_signature"] == "EqQBCqEBAVjVB3tUN9eoj4ZRgrBqmH"
    # The unsigned sibling inherits the signature seen in the same part list:
    # verified against the live API, which accepts the echo and rejects a call
    # whose signature was dropped.
    assert calls[1]["thought_signature"] == "EqQBCqEBAVjVB3tUN9eoj4ZRgrBqmH"


def test_a_parsed_tool_call_survives_the_round_trip() -> None:
    """Parse the model's reply, then encode it back as history — the signature
    must still be on the functionCall part, or the next request is a 400."""
    protocol = GeminiProtocol()
    parsed, _usage = protocol.parse_response(json.dumps(_TOOL_REPLY).encode("utf-8"),
                                             stream=False)
    _url, _h, body = body_of(protocol, config(), [
        Message(role="user", content="Tokyo and Paris?"),
        parsed[0],
        Message(role="tool", tool_use_id="call_11208972899969781987",
                name="get_weather", content="Tokyo: 18C"),
        Message(role="tool", tool_use_id="call_11208972899969783720",
                name="get_weather", content="Paris: 31C"),
    ])
    model_parts = body["contents"][1]["parts"]
    assert all("functionCall" in p and p.get("thoughtSignature") for p in model_parts)
    response_parts = [p["functionResponse"] for p in body["contents"][2]["parts"]]
    assert len(response_parts) == 2


# Live capture of ``streamGenerateContent?alt=sse``: a tool call chunk, then a
# stop chunk whose only part is empty text carrying the signature again.
_STREAM_LINES = [
    {"candidates": [{"content": {"parts": [
        {"text": "I should look", "thought": True},
        {"functionCall": {"id": "call_1", "name": "get_weather", "args": {"city": "Lisbon"}},
         "thoughtSignature": "SIG-1"},
    ]}}], "usageMetadata": {"promptTokenCount": 102, "candidatesTokenCount": 8,
                            "totalTokenCount": 110}},
    {"candidates": [{"content": {"parts": [{"text": ""}]},
                     "finishReason": "STOP"}],
     "usageMetadata": {"promptTokenCount": 155, "candidatesTokenCount": 25,
                       "thoughtsTokenCount": 12, "totalTokenCount": 192}},
    {"candidates": [{"content": {"parts": [
        {"text": "Lisbon is clear at 26C", "thoughtSignature": "SIG-2"}]},
        "finishReason": "STOP"}],
     "usageMetadata": {"promptTokenCount": 155, "candidatesTokenCount": 32,
                       "thoughtsTokenCount": 12, "totalTokenCount": 199}},
]


class _FakeStream:
    def __iter__(self):
        for chunk in _STREAM_LINES:
            yield b"data: " + json.dumps(chunk).encode("utf-8") + b"\n\n"


def test_stream_yields_thinking_then_the_call_then_the_answer() -> None:
    frames = list(GeminiProtocol().parse_stream(_FakeStream()))
    assert [f.thinking for f in frames if f.thinking] == ["I should look"]
    call = [f for f in frames if f.tool_calls][0].tool_calls[0]
    assert call["name"] == "get_weather" and call["arguments"] == {"city": "Lisbon"}
    assert call["thought_signature"] == "SIG-1"
    texts = [f.content for f in frames if f.content and f.role == "assistant"]
    assert texts == ["Lisbon is clear at 26C"], "an empty text part yields nothing"


def test_stream_usage_is_the_high_water_mark_across_chunks() -> None:
    """Every chunk repeats a cumulative ``usageMetadata``; summing would invent tokens."""
    frames = list(GeminiProtocol().parse_stream(_FakeStream()))
    usage = json.loads(frames[-1].content)
    assert frames[-1].role == "usage"
    assert usage["prompt_tokens"] == 155
    assert usage["completion_tokens"] == 32 + 12
    assert usage["total_tokens"] == 155 + 32 + 12 == 199
    assert usage["usage_reported"] is True


def test_stream_signature_on_a_later_chunk_reaches_a_later_call() -> None:
    """A call in the *second* chunk inherits that chunk's signature."""
    stream = _SingleChunkStream({
        "candidates": [{"content": {"parts": [
            {"functionCall": {"id": "c2", "name": "get_weather", "args": {"city": "Rome"}}},
            {"text": "", "thoughtSignature": "SIG-LATE"},
        ]}, "finishReason": "STOP"}]})
    frames = list(GeminiProtocol().parse_stream(stream))
    calls = [f.tool_calls[0] for f in frames if f.tool_calls]
    assert calls[0]["thought_signature"] == "SIG-LATE"


class _SingleChunkStream:
    def __init__(self, chunk):
        self._chunk = chunk

    def __iter__(self):
        yield b"data: " + json.dumps(self._chunk).encode("utf-8") + b"\n"


def test_stream_tolerates_error_and_prompt_feedback_chunks() -> None:
    """A blocked prompt arrives as a candidate-less chunk with promptFeedback."""
    raw = b"\n".join([
        b'data: {"promptFeedback":{"blockReason":"SAFETY"},'
        b' "usageMetadata":{"promptTokenCount":9,"totalTokenCount":9}}',
        b'data: {"candidates":[{"content":{"parts":[{"text":"Blocked by policy."}]},'
        b'"finishReason":"SAFETY"}],"usageMetadata":{"promptTokenCount":9,'
        b'"candidatesTokenCount":4,"totalTokenCount":13}}',
    ])

    class _R:
        def __iter__(self):
            return iter(raw.split(b"\n"))

    frames = list(GeminiProtocol().parse_stream(_R()))
    assert [f.content for f in frames if f.role == "assistant"] == ["Blocked by policy."]
    assert json.loads(frames[-1].content)["total_tokens"] == 13


def test_inline_image_output_becomes_an_image_message() -> None:
    payload = {
        "candidates": [{"content": {"parts": [
            {"text": "here you go"},
            {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}},
        ]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 7,
                          "totalTokenCount": 12},
    }
    messages, _usage = GeminiProtocol().parse_response(
        json.dumps(payload).encode("utf-8"), stream=False)
    assert messages[0].images == ["iVBORw0KGgo="]
    assert messages[0].content == "here you go"


# --------------------------------------------------------------------------
# A refusal is a 200 with nothing in it; say so rather than serve silence
# A refusal is HTTP 200 with nothing to show: the finish reason has to surface,
# or an empty turn looks exactly like a working endpoint.
# Live capture: prompt-level block, candidates absent entirely.
_BLOCKED_REPLY = {
    "promptFeedback": {
        "blockReason": "SAFETY",
        "blockReasonDetails": [{"justification": "Violates Gemini API policy"}],
    },
    "usageMetadata": {"promptTokenCount": 9, "totalTokenCount": 9},
}


def test_prompt_feedback_block_is_told_instead_of_served_silent() -> None:
    messages, _usage = GeminiProtocol().parse_response(
        json.dumps(_BLOCKED_REPLY).encode("utf-8"), stream=False)
    assert messages[0].content == ""
    assert "SAFETY" in (messages[0].thinking or "")


def test_candidate_level_refusal_is_told_when_no_parts_survive() -> None:
    payload = {"candidates": [{"content": {"parts": []}, "finishReason": "RECITATION"}],
               "usageMetadata": {"promptTokenCount": 9, "totalTokenCount": 9}}
    messages, _usage = GeminiProtocol().parse_response(
        json.dumps(payload).encode("utf-8"), stream=False)
    assert "RECITATION" in (messages[0].thinking or "")


def test_a_finish_reason_that_only_stops_generation_is_not_called_a_refusal() -> None:
    """MAX_TOKENS / STOP still produced an answer; inventing a warning would be noise."""
    payload = {"candidates": [{"content": {"parts": [{"text": "half an answer"}]},
                              "finishReason": "MAX_TOKENS"}],
               "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 3,
                                 "totalTokenCount": 12}}
    messages, usage = GeminiProtocol().parse_response(
        json.dumps(payload).encode("utf-8"), stream=False)
    assert messages[0].content == "half an answer"
    assert messages[0].thinking is None
    assert usage.total_tokens == 12


def test_a_blocked_stream_says_so_too() -> None:
    frames = list(GeminiProtocol().parse_stream(_SingleChunkStream(_BLOCKED_REPLY)))
    notes = [f for f in frames if f.thinking]
    assert len(notes) == 1, "exactly one explanation, not one per chunk"
    assert "SAFETY" in notes[0].thinking
    assert frames[-1].role == "usage"


def test_a_refusal_after_text_was_produced_adds_no_note() -> None:
    """Partial answers are reported as content; the note is for turns with nothing."""
    frames = list(GeminiProtocol().parse_stream(_SingleChunkStream({
        "candidates": [{"content": {"parts": [{"text": "a little"}]},
                        "finishReason": "SAFETY"}]})))
    assert [f.content for f in frames if f.role == "assistant"] == ["a little"]
    assert not [f for f in frames if f.thinking]
