"""Emit and parse the YAML subset the slot registry uses.

The repository stays stdlib-only, so this is not a general YAML library.
Strings are JSON scalars, blocks are indentation of two spaces, and the
parser rejects tabs, duplicate keys, and trailing junk.
"""
from __future__ import annotations

import json
import re


class YamlError(ValueError):
    pass


def emit_scalar(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=True)
    if isinstance(value, list) and not value:
        return "[]"
    if isinstance(value, dict) and not value:
        return "{}"
    raise TypeError(f"cannot emit {type(value).__name__} as a scalar")


def emit_lines(value, indent=0):
    pad = "  " * indent
    if isinstance(value, dict):
        lines = []
        for key, item in value.items():
            if not isinstance(key, str) or not key or " " in key or ":" in key:
                raise TypeError(f"bad mapping key {key!r}")
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}{key}:")
                lines.extend(emit_lines(item, indent + 1))
            else:
                lines.append(f"{pad}{key}: {emit_scalar(item)}")
        return lines
    if isinstance(value, list):
        lines = []
        item_pad = "  " * (indent + 1)
        for item in value:
            if isinstance(item, dict):
                rendered = emit_lines(item, indent + 1)
                if not rendered or not rendered[0].startswith(item_pad):
                    raise TypeError("empty mapping cannot be a list item")
                lines.append(f"{pad}- {rendered[0][len(item_pad):]}")
                lines.extend(rendered[1:])
            else:
                lines.append(f"{pad}- {emit_scalar(item)}")
        return lines
    raise TypeError(f"cannot emit {type(value).__name__} as a block")


def emit(document) -> str:
    if not isinstance(document, dict):
        raise TypeError("registry document must be a mapping")
    return "\n".join(emit_lines(document, 0)) + "\n"


def parse_scalar(text, lineno):
    if text == "null":
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    if text == "[]":
        return []
    if text == "{}":
        return {}
    if text.startswith('"'):
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise YamlError(f"bad string at line {lineno}: {exc}") from exc
        if not isinstance(value, str):
            raise YamlError(f"string scalar is not a string at line {lineno}")
        return value
    if re.fullmatch(r"-?(0|[1-9][0-9]*)", text):
        return int(text)
    raise YamlError(f"bad scalar at line {lineno}: {text!r}")


def split_line(text, lineno):
    if ": " in text:
        key, val = text.split(": ", 1)
        nested = False
    elif text.endswith(":"):
        key, val = text[:-1], None
        nested = True
    else:
        raise YamlError(f"expected key at line {lineno}: {text!r}")
    if not key or " " in key or ":" in key:
        raise YamlError(f"bad key at line {lineno}: {key!r}")
    return key, val, nested


def _lines(text):
    rows = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if "\t" in raw:
            raise YamlError(f"tab at line {lineno}")
        if raw.startswith(" "):
            indent = len(raw) - len(raw.lstrip(" "))
        else:
            indent = 0
        rows.append((indent, raw.strip(), lineno))
    if not rows:
        raise YamlError("empty document")
    return rows


def parse_yaml(text: str):
    rows = _lines(text)
    document, index = _parse_block(rows, 0)
    if index != len(rows):
        raise YamlError(f"trailing content at line {rows[index][2]}")
    if not isinstance(document, dict):
        raise YamlError("document must be a mapping")
    return document


def _parse_block(rows, index):
    indent, text, _lineno = rows[index]
    if text.startswith("- "):
        return _parse_list(rows, index, indent)
    return _parse_map(rows, index, indent)


def _parse_map(rows, index, indent):
    mapping = {}
    while index < len(rows) and rows[index][0] == indent:
        _indent, text, lineno = rows[index]
        if text.startswith("- "):
            break
        key, val, nested = split_line(text, lineno)
        if key in mapping:
            raise YamlError(f"duplicate key {key!r} at line {lineno}")
        index += 1
        if nested:
            if index < len(rows) and rows[index][0] > indent:
                child, index = _parse_block(rows, index)
                mapping[key] = child
            else:
                mapping[key] = None
        else:
            mapping[key] = parse_scalar(val, lineno)
    return mapping, index


def _parse_list(rows, index, indent):
    items = []
    while index < len(rows) and rows[index][0] == indent and rows[index][1].startswith("- "):
        _indent, text, lineno = rows[index]
        content = text[2:]
        if not content:
            raise YamlError(f"empty list item at line {lineno}")
        index += 1
        if ": " in content or content.endswith(":"):
            key, val, nested = split_line(content, lineno)
            node = {}
            if nested:
                if index < len(rows) and rows[index][0] > indent:
                    child, index = _parse_block(rows, index)
                    node[key] = child
                else:
                    node[key] = None
            else:
                node[key] = parse_scalar(val, lineno)
            child_indent = indent + 2
            if index < len(rows) and rows[index][0] == child_indent:
                rest, index = _parse_map(rows, index, child_indent)
                overlap = set(node) & set(rest)
                if overlap:
                    raise YamlError(f"duplicate key {sorted(overlap)} at line {lineno}")
                node.update(rest)
            elif index < len(rows) and indent < rows[index][0] < child_indent:
                raise YamlError(f"bad indent at line {rows[index][2]}")
            items.append(node)
        else:
            items.append(parse_scalar(content, lineno))
    if not items:
        raise YamlError("empty list block")
    return items, index
