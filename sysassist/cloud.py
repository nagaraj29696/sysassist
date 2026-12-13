"""Gemini and Claude. Both are turned into the same message shape Ollama uses."""
import http.client
import json
import re
import urllib.parse

from . import keys, net

CLAUDE_URL = "https://api.anthropic.com"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
NAMES = {"claude": "Claude", "gemini": "Gemini"}

SECRETS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|sk-ant-[\w-]{10,}|sk-[A-Za-z0-9_-]{20,}|AIza[\w-]{30,}|gh[pousr]_\w{30,}|AKIA[0-9A-Z]{16}"
    r"|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}|(?<=://)[^/\s:@]+:[^/\s@]+(?=@)", re.S)
NAMED_SECRETS = re.compile(
    r"""(?i)\b([\w-]*(?:password|passwd|secret|token|api[_-]?key)[\w-]*["']?\s*[=:]\s*)("[^"]*"|'[^']*'|\S+)"""
    r"""|(\bauthorization:\s*(?:bearer|basic)\s+)(\S+)""")


def redact(text):
    """Best effort: hide things that look like credentials before they leave."""
    text = SECRETS.sub("[hidden]", text)
    return NAMED_SECRETS.sub(lambda m: (m[1] or m[3]) + "[hidden]", text)


def split(model):
    """('claude', id), ('gemini', id) or (None, local name)."""
    provider, sep, name = model.partition("::")
    return (provider, name) if sep and provider in NAMES else (None, model)


def is_cloud(model):
    return split(model)[0] is not None


def _headers(provider):
    key = keys.get(provider)
    if not key:
        raise RuntimeError(f"No {NAMES[provider]} API key saved. Add it with the key button at the top.")
    if provider == "claude":
        return {"x-api-key": key, "anthropic-version": "2023-06-01"}
    return {"x-goog-api-key": key}


def _error(provider):
    def build(status, text):
        try:
            text = json.loads(text)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            pass
        hint = {401: "Check the API key.", 403: "Check the API key and its permissions.",
                429: "Rate limit or credit used up.", 529: "The service is busy."}.get(status, "")
        return RuntimeError(f"{NAMES[provider]} error {status}. {hint} {redact(str(text))[:250]}")
    return build


def _get(provider, url):
    conn = net.connect(url, 20)
    u = urllib.parse.urlsplit(url)
    try:
        conn.request("GET", u.path + (f"?{u.query}" if u.query else ""), headers=_headers(provider))
        r = conn.getresponse()
        body = r.read().decode(errors="replace")
        if r.status != 200:
            raise _error(provider)(r.status, body)
        return json.loads(body)
    except (OSError, http.client.HTTPException) as e:
        raise RuntimeError(f"Cannot reach {NAMES[provider]} ({e}).")
    finally:
        conn.close()


def list_models(provider):
    if provider == "claude":
        data = _get(provider, f"{CLAUDE_URL}/v1/models?limit=100").get("data", [])
        names = [m["id"] for m in data if m.get("lifecycle") != "retired"]
    else:
        data = _get(provider, f"{GEMINI_URL}/models?pageSize=1000").get("models", [])
        skip = re.compile(r"image|tts|audio|live|embedding|computer-use|robotics")
        names = sorted((m["name"].removeprefix("models/") for m in data
                        if "generateContent" in m.get("supportedGenerationMethods", [])
                        and m["name"].startswith("models/gemini") and not skip.search(m["name"])),
                       reverse=True)
    return [{"name": f"{provider}::{n}", "size": 0, "tools": True} for n in names]


# ---------- converting our history

def _turns(messages, model):
    """(role, kind, data) items. Tool exchanges stay native only for the model
    that produced them; anything else is retold as plain text, which every
    model accepts."""
    native = []  # calls still waiting for their results
    for m in messages[1:]:
        if m["role"] == "user":
            yield "user", "text", redact(m["content"])
        elif m["role"] == "assistant":
            raw = m.get("raw")
            calls = m.get("tool_calls") or []
            if raw and raw.get("model") == model:
                native = list(raw["calls"])
                yield "assistant", "raw", raw["blocks"]
            else:
                native = []
                if m.get("content"):
                    yield "assistant", "text", redact(m["content"])
                for c in calls:
                    fn = c.get("function", {})
                    yield "assistant", "text", redact(f"(I called {fn.get('name')} "
                                                      f"{json.dumps(fn.get('arguments', {}))})")
        elif m["role"] == "tool":
            if native:
                yield "user", "result", (native.pop(0), redact(m["content"]))
            else:
                yield "user", "text", redact(f"Result of {m.get('tool_name')}:\n{m['content']}")


def _merge(items, to_part):
    """Join neighbouring items of one role, as both services require."""
    out = []
    for role, kind, data in items:
        parts = data if kind == "raw" else [to_part(kind, data)]
        if out and out[-1][0] == role:
            out[-1][1].extend(parts)
        else:
            out.append((role, list(parts)))
    return out


# ---------- Claude

def _claude_part(kind, data):
    if kind == "text":
        return {"type": "text", "text": data or "(empty)"}
    call, content = data
    return {"type": "tool_result", "tool_use_id": call["id"], "content": content or "(no output)"}


def _claude(model, messages, tools, cancel, usage):
    body = {"model": model, "max_tokens": 8192, "stream": True,
            "system": messages[0]["content"],
            "messages": [{"role": r, "content": p}
                         for r, p in _merge(_turns(messages, model), _claude_part)]}
    if tools:
        body["tools"] = [{"name": f["name"], "description": f["description"],
                          "input_schema": f["parameters"]} for f in (t["function"] for t in tools)]
    blocks, partial, calls = {}, {}, []
    for line in net.stream_lines(f"{CLAUDE_URL}/v1/messages", body, _headers("claude"), cancel,
                                 _error("claude")):
        if not line.startswith(b"data:"):
            continue
        event = json.loads(line[5:])
        kind = event.get("type")
        if kind == "error":
            raise RuntimeError(f"Claude: {event.get('error', {}).get('message')}")
        if kind == "message_start":
            usage["in"] = event["message"].get("usage", {}).get("input_tokens", 0)
        elif kind == "content_block_start":
            blocks[event["index"]] = dict(event["content_block"])
        elif kind == "content_block_delta":
            block, delta = blocks[event["index"]], event["delta"]
            if delta["type"] == "text_delta":
                block["text"] = block.get("text", "") + delta["text"]
                yield {"content": delta["text"]}
            elif delta["type"] == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta["thinking"]
                if delta["thinking"]:
                    yield {"thinking": delta["thinking"]}
            elif delta["type"] == "signature_delta":
                block["signature"] = delta["signature"]
            elif delta["type"] == "input_json_delta":
                partial[event["index"]] = partial.get(event["index"], "") + delta["partial_json"]
        elif kind == "content_block_stop":
            block = blocks[event["index"]]
            if block["type"] == "tool_use":
                block["input"] = json.loads(partial.get(event["index"]) or "{}")
                calls.append({"id": block["id"], "function": {"name": block["name"],
                                                              "arguments": block["input"]}})
        elif kind == "message_delta":
            usage["out"] = event.get("usage", {}).get("output_tokens", 0)
            usage["finish"] = event.get("delta", {}).get("stop_reason")
    if calls:
        ordered = [blocks[i] for i in sorted(blocks)
                   if not (blocks[i]["type"] == "text" and not blocks[i].get("text"))]
        yield {"tool_calls": calls, "raw": {"model": model, "blocks": ordered, "calls": calls}}


# ---------- Gemini

def _gemini_part(kind, data):
    if kind == "text":
        return {"text": data or "(empty)"}
    call, content = data
    response = {"name": call["function"]["name"], "response": {"result": content}}
    if call.get("id"):
        response["id"] = call["id"]
    return {"functionResponse": response}


def _declaration(f):
    d = {"name": f["name"], "description": f["description"]}
    if f["parameters"].get("properties"):  # an empty object schema is rejected
        d["parameters"] = f["parameters"]
    return d


def _gemini(model, messages, tools, cancel, usage):
    body = {"systemInstruction": {"parts": [{"text": messages[0]["content"]}]},
            "contents": [{"role": "model" if r == "assistant" else "user", "parts": p}
                         for r, p in _merge(_turns(messages, model), _gemini_part)]}
    if tools:
        body["tools"] = [{"functionDeclarations": [_declaration(t["function"]) for t in tools]}]
    url = f"{GEMINI_URL}/models/{urllib.parse.quote(model)}:streamGenerateContent?alt=sse"
    parts, calls = [], []
    for line in net.stream_lines(url, body, _headers("gemini"), cancel, _error("gemini")):
        if not line.startswith(b"data:"):
            continue
        event = json.loads(line[5:])
        if "error" in event:
            raise RuntimeError(f"Gemini: {event['error'].get('message')}")
        if meta := event.get("usageMetadata"):
            usage["in"] = meta.get("promptTokenCount", 0)
            usage["out"] = meta.get("candidatesTokenCount", 0)
        for candidate in event.get("candidates", [])[:1]:
            if candidate.get("finishReason"):
                usage["finish"] = candidate["finishReason"]
            for part in candidate.get("content", {}).get("parts", []):
                parts.append(part)  # kept exactly: thought signatures must go back
                if fn := part.get("functionCall"):
                    calls.append({"id": fn.get("id"), "function": {
                        "name": fn.get("name"), "arguments": fn.get("args") or {}}})
                elif part.get("text"):
                    yield {"thinking" if part.get("thought") else "content": part["text"]}
    if calls:
        yield {"tool_calls": calls, "raw": {"model": model, "blocks": parts, "calls": calls}}


def stream(model, messages, tools, cancel, usage):
    provider, name = split(model)
    try:
        yield from (_claude if provider == "claude" else _gemini)(name, messages, tools, cancel, usage)
    except (OSError, http.client.HTTPException, ValueError, KeyError) as e:
        cancel.check()
        raise RuntimeError(f"Problem talking to {NAMES[provider]} ({type(e).__name__}: {e}).")
