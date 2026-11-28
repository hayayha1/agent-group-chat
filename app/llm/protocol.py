"""Compatibility for providers returning DeepSeek tool markup in assistant content.

Only complete, top-level protocol blocks are decoded. Calls still pass through ToolGateway.
Fenced examples remain ordinary text; truncated/invalid protocol is never treated as a final answer.
"""

import json
import re
from uuid import uuid4

from app.llm.types import LLMResponse, ToolCall


MARKER = r"[|｜]{1,2}\s*DSML\s*[|｜]{1,2}\s*"
TAG = re.compile(
    r"<\s*(/?)\s*" + MARKER + r"(tool_calls|function_calls|calls|invoke|parameter)\b([^<>]*)>", re.I
)
ATTR = re.compile(r"""\s*([a-z_]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
FENCE = re.compile(r"```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)")


class ToolProtocolError(ValueError):
    pass


def code_mask(text):
    masked = text
    for match in FENCE.finditer(text):
        depth = 0
        for tag in TAG.finditer(masked[: match.start()]):
            if tag[2].lower() in {"calls", "function_calls", "tool_calls"}:
                depth += -1 if tag[1] else 1
        if depth <= 0:
            masked = masked[: match.start()] + " " * len(match.group()) + masked[match.end() :]
    return masked


def attributes(value):
    attrs, cursor = {}, 0
    while value[cursor:].strip():
        match = ATTR.match(value, cursor)
        if not match or match[1].lower() in attrs:
            raise ToolProtocolError("工具协议属性无效")
        attrs[match[1].lower()] = match[2] if match[2] is not None else match[3]
        cursor = match.end()
    return attrs


def json_value(text):
    def invalid_constant(_):
        raise ToolProtocolError("工具参数包含无效 JSON 数值")

    try:
        return json.loads(text, parse_constant=invalid_constant)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ToolProtocolError("工具参数不是完整 JSON") from exc


def normalize_response(response):
    text = response.content or ""
    masked = code_mask(text)
    tags = list(TAG.finditer(masked))
    # A partial DSML marker is not a completed plain-text response either.
    suspect = re.search(r"<\s*/?\s*[|｜]{1,2}\s*DSML\b", masked, re.I)
    if not tags:
        if suspect:
            raise ToolProtocolError("工具协议不完整")
        return response
    if len(text) > 1_000_000:
        raise ToolProtocolError("工具协议超过长度限制")
    calls, removals, position = [], [], 0
    while position < len(tags):
        start = tags[position]
        if start[1] or start[2].lower() not in {"calls", "function_calls", "tool_calls"} or start[3].strip():
            raise ToolProtocolError("工具调用缺少完整外层标记")
        outer = start[2].lower()
        position += 1
        cursor = start.end()
        count = 0
        while position < len(tags):
            tag = tags[position]
            if tag[1] and tag[2].lower() == outer:
                if text[cursor : tag.start()].strip() or not count:
                    raise ToolProtocolError("工具调用块结构无效")
                removals.append((start.start(), tag.end()))
                position += 1
                break
            if tag[1] or tag[2].lower() != "invoke" or text[cursor : tag.start()].strip():
                raise ToolProtocolError("工具调用结构无效")
            attrs = attributes(tag[3])
            if set(attrs) != {"name"} or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", attrs["name"]):
                raise ToolProtocolError("工具名称无效")
            name = attrs["name"]
            cursor = tag.end()
            position += 1
            arguments = {}
            while position < len(tags) and tags[position][2].lower() == "parameter" and not tags[position][1]:
                parameter = tags[position]
                if text[cursor : parameter.start()].strip():
                    raise ToolProtocolError("参数之间存在无效内容")
                attrs = attributes(parameter[3])
                if (
                    set(attrs) != {"name", "string"}
                    or attrs["string"] not in {"true", "false"}
                    or attrs["name"] in arguments
                ):
                    raise ToolProtocolError("工具参数属性无效")
                position += 1
                if position >= len(tags) or not tags[position][1] or tags[position][2].lower() != "parameter":
                    raise ToolProtocolError("工具参数未完整结束")
                closing = tags[position]
                value = text[parameter.end() : closing.start()]
                arguments[attrs["name"]] = value if attrs["string"] == "true" else json_value(value)
                cursor = closing.end()
                position += 1
            if position >= len(tags) or not tags[position][1] or tags[position][2].lower() != "invoke":
                raise ToolProtocolError("工具调用未完整结束")
            closing = tags[position]
            remainder = text[cursor : closing.start()].strip()
            if remainder:
                if arguments:
                    raise ToolProtocolError("工具参数格式混杂")
                arguments = json_value(remainder)
                if not isinstance(arguments, dict):
                    raise ToolProtocolError("工具参数必须为对象")
            calls.append(ToolCall("dsml_" + uuid4().hex, name, json.dumps(arguments, ensure_ascii=False)))
            count += 1
            if len(calls) > 20:
                raise ToolProtocolError("单次工具调用数量过多")
            cursor = closing.end()
            position += 1
        else:
            raise ToolProtocolError("工具调用块未完整结束")
    clean, cursor = "", 0
    for start, end in removals:
        clean += text[cursor:start]
        cursor = end
    clean += text[cursor:]
    clean = re.sub(r"<｜(?:end▁of▁sentence|tool▁calls▁end)｜>\s*$", "", clean)
    return LLMResponse(clean, response.tool_calls or calls, response.usage)


class ProtocolStreamFilter:
    """Hold possible marker prefixes across chunk boundaries; never emit raw DSML control text."""

    prefixes = ("<|dsml|", "<||dsml||", "</|dsml|", "</||dsml||")

    def __init__(self):
        self.buffer, self.emitted, self.hidden = "", "", False

    def feed(self, delta):
        if self.hidden:
            return ""
        self.buffer += delta
        output = ""
        while self.buffer:
            start = self.buffer.find("<")
            if start < 0:
                output += self.buffer
                self.buffer = ""
                break
            output += self.buffer[:start]
            self.buffer = self.buffer[start:]
            compact = re.sub(r"\s", "", self.buffer.replace("｜", "|")).lower()
            if any(compact.startswith(prefix) for prefix in self.prefixes):
                # The full response decoder will preserve fenced examples when it finishes.
                self.hidden = True
                break
            if any(prefix.startswith(compact) for prefix in self.prefixes):
                break
            output += self.buffer[0]
            self.buffer = self.buffer[1:]
        self.emitted += output
        return output

    def finish(self, clean):
        return clean[len(self.emitted) :] if clean.startswith(self.emitted) else ""
