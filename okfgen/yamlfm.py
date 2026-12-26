"""Minimal, dependency-free YAML frontmatter emit/parse.

The generator only ever emits a small, well-defined subset of YAML (scalars,
lists, one-level mappings, and lists of mappings), so we hand-roll a
deterministic emitter instead of pulling in a dependency. For *parsing* (used
by consumers and the validator, which must tolerate arbitrary producer
frontmatter) we prefer PyYAML when installed and fall back to a small parser
that covers the YAML subset OKF bundles use, including okfgen's own output.
"""

from __future__ import annotations

import datetime as _dt
import re as _re
from typing import Any, Dict, List, Optional, Tuple

_NUMBERISH = _re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")

try:  # PyYAML is an optional extra; use it for robust parsing when present.
    import yaml as _pyyaml  # type: ignore
except Exception:  # pragma: no cover - exercised only when PyYAML is absent
    _pyyaml = None

FRONTMATTER_DELIM = "---"

# Ordering used when emitting concept frontmatter so bundles diff cleanly.
_PREFERRED_ORDER = [
    "name",  # Agent Skill frontmatter leads with name
    "type",
    "title",
    "description",
    "resource",
    "tags",
    "sources",
    "usage_window",
    "generated",
    "timestamp",
]


# Plain scalars YAML 1.1 readers (incl. PyYAML) would turn into bool/null.
_YAML11_SPECIAL = {"true", "false", "null", "yes", "no", "on", "off", "y", "n", "~"}
_DATEISH = _re.compile(r"^\d{4}-\d{2}-\d{2}")
# YAML 1.1 reads many digit-led forms as numbers (0x1A, 0b10, 1_000, 1e3) and
# .inf/.nan as floats; quoting anything number-led is cheap and always safe.
_NUMBER_START = _re.compile(r"^[-+]?(\.?\d|\.(?:inf|nan)\b)", _re.IGNORECASE)
_INDICATOR_ONLY = {"=", "<<"}  # value / merge-key indicators in PyYAML
# Characters a YAML reader rejects or treats as line breaks when written raw:
# C0/C1 controls (incl. NEL), LS/PS, lone surrogates and the U+FFFE/FFFF
# non-characters. They are written as escapes inside double quotes instead.
_UNSAFE_CHARS = _re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff\ufffe\uffff]")
_SIMPLE_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _needs_quoting(s: str) -> bool:
    if s == "" or s != s.strip():
        return True
    # Characters/prefixes that would confuse a YAML reader.
    if s[0] in "!&*?|>%@`\"'#,[]{}-":
        return True
    if ":" in s or " #" in s or _UNSAFE_CHARS.search(s):
        return True
    if s.lower() in _YAML11_SPECIAL:
        return True
    # Quote number- and date-looking strings so a stored string (e.g. version
    # "0.1" or "2024-01-01") is not coerced to a number or date on parse.
    if s in _INDICATOR_ONLY or _NUMBER_START.match(s):
        return True
    return bool(_NUMBERISH.match(s) or _DATEISH.match(s))


def _quote(s: str) -> str:
    """Double-quoted YAML scalar: always a single line, every control escaped."""
    out = []
    for ch in s:
        if ch in _SIMPLE_ESCAPES:
            out.append(_SIMPLE_ESCAPES[ch])
        elif _UNSAFE_CHARS.match(ch):
            code = ord(ch)
            out.append(f"\\x{code:02x}" if code <= 0xFF else f"\\u{code:04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _emit_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, _dt.datetime):
        return value.isoformat()
    s = str(value)
    return _quote(s) if _needs_quoting(s) else s


def dump(data: Dict[str, Any]) -> str:
    """Serialize a flat-ish dict to a deterministic YAML frontmatter body."""
    keys = [k for k in _PREFERRED_ORDER if k in data]
    keys += [k for k in data if k not in _PREFERRED_ORDER]

    lines: List[str] = []
    for key in keys:
        value = data[key]
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            items = [v for v in value if v is not None]
            if not items:
                continue
            lines.append(f"{key}:")
            for item in items:
                if isinstance(item, dict):
                    # Block sequence of mappings (e.g. `sources`).
                    first = True
                    for sub_k, sub_v in item.items():
                        if sub_v is None:
                            continue
                        prefix = "  - " if first else "    "
                        lines.append(f"{prefix}{sub_k}: {_emit_scalar(sub_v)}")
                        first = False
                    if first:  # all sub-values were None -> emit an empty item
                        lines.append("  - {}")
                else:
                    lines.append(f"  - {_emit_scalar(item)}")
        elif isinstance(value, dict):
            lines.append(f"{key}:")
            for sub_k, sub_v in value.items():
                lines.append(f"  {sub_k}: {_emit_scalar(sub_v)}")
        else:
            lines.append(f"{key}: {_emit_scalar(value)}")
    return "\n".join(lines)


def dump_document(frontmatter: Dict[str, Any], body: str) -> str:
    """Return a full markdown document with a frontmatter block + body."""
    fm = dump(frontmatter)
    body = body.rstrip("\n")
    parts = [FRONTMATTER_DELIM, fm, FRONTMATTER_DELIM, "", body, ""]
    return "\n".join(parts)


def split_frontmatter(text: str) -> Tuple[Optional[str], str]:
    """Split a document into (raw_frontmatter, body).

    Returns (None, text) when there is no leading frontmatter block.
    """
    # Tolerate a leading BOM / blank lines before the opening delimiter.
    stripped = text.lstrip("﻿")
    if not stripped.startswith(FRONTMATTER_DELIM):
        return None, text
    lines = stripped.splitlines()
    if not lines or lines[0].strip() != FRONTMATTER_DELIM:
        return None, text
    for i in range(1, len(lines)):
        if lines[i].strip() == FRONTMATTER_DELIM:
            fm = "\n".join(lines[1:i])
            body = "\n".join(lines[i + 1 :])
            return fm, body
    # Opening delimiter but never closed.
    return None, text


class FrontmatterError(ValueError):
    """Raised when a frontmatter block is not parseable YAML."""


# Non-syntax failures a parser can hit on hostile or malformed input.
_VALUE_ERRORS = (ValueError, OverflowError, RecursionError, TypeError, IndexError,
                 KeyError, AttributeError)  # e.g. `!!bool abc`, `!!timestamp x`


# --- fallback parser (used only when PyYAML is absent) ----------------------
# Covers the YAML subset OKF bundles use: block mappings, block sequences
# (including sequences of mappings like `sources`), flow `[...]`/`{...}`,
# quoted scalars with escapes, comments, bools, null, ints and floats.

_KEY_RE = _re.compile(
    r'^(?:"((?:[^"\\]|\\.)*)"|\'((?:[^\']|\'\')*)\''  # "double" or 'single' quoted key
    r"|([^\s\"'#\[\]{},&*!|>%@`\-][^:#]*?))"  # or a plain key (spaces/non-ASCII ok)
    r"\s*:(?:\s+(.*))?$")
_INT_RE = _re.compile(r"^[+-]?\d+$")
_FLOAT_RE = _re.compile(r"^[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?$")
_DQ_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "a": "\x07", "b": "\b",
               "e": "\x1b", "f": "\f", "v": "\x0b", '"': '"', "\\": "\\", "/": "/", " ": " "}
_HEX_WIDTH = {"x": 2, "u": 4, "U": 8}


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _fallback_parse(fm: str) -> Dict[str, Any]:
    lines = [l.rstrip() for l in fm.splitlines()
             if l.strip() and not l.strip().startswith("#")]
    if not lines:
        return {}
    base = min(_indent(l) for l in lines)
    lines = [l[base:] for l in lines]
    # Frontmatter is a mapping; stray non-key lines are skipped, not fatal.
    return {} if lines[0].startswith("-") else _parse_mapping(lines)


def _parse_block(lines: List[str]) -> Any:
    """Parse the indented block under a key or sequence item."""
    if not lines:
        return ""
    base = min(_indent(l) for l in lines)
    lines = [l[base:] for l in lines]
    if lines[0].startswith("-"):
        return _parse_sequence(lines)
    if _split_key(lines[0]):
        return _parse_mapping(lines)
    # A plain scalar continued onto indented lines: YAML folds them with spaces.
    return _parse_inline(" ".join(l.strip() for l in lines))


def _split_key(line: str) -> Optional[Tuple[str, str]]:
    """(key, raw value) for a `key: value` line, or None if it isn't one."""
    m = _KEY_RE.match(line)
    if not m:
        return None
    if m.group(1) is not None:
        key = _unquote_double('"' + m.group(1) + '"')
    elif m.group(2) is not None:
        key = m.group(2).replace("''", "'")
    else:
        key = m.group(3).rstrip()
    return key, m.group(4) or ""


def _children(lines: List[str], start: int, allow_dash: bool) -> Tuple[List[str], int]:
    """Lines belonging to the entry before `start`: more-indented lines, or
    (for a key with no inline value) a sequence written at the same indent."""
    j = start
    while j < len(lines) and (_indent(lines[j]) > 0
                              or (allow_dash and lines[j].startswith("-"))):
        j += 1
    return lines[start:j], j


def _parse_mapping(lines: List[str]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    i = 0
    while i < len(lines):
        kv = _split_key(lines[i])
        # A trailing comment (`tags:  # note`) must not hide the block below.
        rest = _strip_comment(kv[1]) if kv else ""
        child, nxt = _children(lines, i + 1, allow_dash=bool(kv) and not rest.strip())
        if kv:
            result[kv[0]] = _parse_inline(rest) if rest.strip() else _parse_block(child)
        i = nxt
    return result


def _parse_sequence(lines: List[str]) -> List[Any]:
    items: List[Any] = []
    i = 0
    while i < len(lines):
        head = lines[i][1:].lstrip()
        column = len(lines[i]) - len(head)
        child, nxt = _children(lines, i + 1, allow_dash=False)
        items.append(_parse_item(head, child, column))
        i = nxt
    return items


def _parse_item(head: str, child: List[str], column: int) -> Any:
    if not head:
        return _parse_block(child)
    if head[0] not in "[{" and _split_key(head):
        # A mapping item: its first key sits on the dash line.
        return _parse_block([" " * column + head] + child)
    return _parse_inline(head)


def _strip_comment(s: str) -> str:
    quote, i = None, 0
    while i < len(s):
        ch = s[i]
        if quote:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'" and (i == 0 or s[i - 1] in " \t,[{"):
            quote = ch
        elif ch == "#" and (i == 0 or s[i - 1] in " \t"):
            return s[:i]
        i += 1
    return s


def _parse_inline(token: str) -> Any:
    t = _strip_comment(token).strip()
    if t == "":
        return ""
    if t[0] == '"':
        return _unquote_double(t)
    if t[0] == "'":
        return t[1:-1 if len(t) > 1 and t.endswith("'") else len(t)].replace("''", "'")
    if t[0] == "[" and t.endswith("]"):
        return [_parse_inline(p) for p in _split_flow(t[1:-1])]
    if t[0] == "{" and t.endswith("}"):
        return _parse_flow_map(t[1:-1])
    return _plain_scalar(t)


def _unquote_double(t: str) -> str:
    out, i = [], 1
    while i < len(t) and t[i] != '"':
        ch = t[i]
        if ch == "\\" and i + 1 < len(t):
            code = t[i + 1]
            width = _HEX_WIDTH.get(code)
            if width:
                out.append(chr(int(t[i + 2:i + 2 + width], 16)))
                i += 2 + width
                continue
            out.append(_DQ_ESCAPES.get(code, code))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_flow(inner: str) -> List[str]:
    """Split a flow collection's body on top-level commas (outside quotes)."""
    parts, buf, depth, quote, i = [], [], 0, None, 0
    while i < len(inner):
        ch = inner[i]
        buf.append(ch)
        if quote:
            if quote == '"' and ch == "\\" and i + 1 < len(inner):
                buf.append(inner[i + 1])
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'" and (not "".join(buf[:-1]).strip()
                               or "".join(buf[:-1]).rstrip()[-1] in ":[{"):
            quote = ch  # a quote opens a string at an item/value start, not mid-word
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            buf.pop()
            parts.append("".join(buf))
            buf = []
        i += 1
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def _parse_flow_map(inner: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for part in _split_flow(inner):
        key, sep, val = part.partition(": ")
        if not sep:
            key, _, val = part.partition(":")
        out[key.strip().strip("\"'")] = _parse_inline(val)
    return out


def _plain_scalar(t: str) -> Any:
    low = t.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "~"):
        return None
    if _INT_RE.match(t):
        return int(t)
    if _FLOAT_RE.match(t):
        return float(t)
    return t


def parse(fm: Optional[str]) -> Dict[str, Any]:
    """Parse a raw frontmatter string into a dict (best effort).

    Raises FrontmatterError when PyYAML reports the block is not valid YAML.
    """
    if not fm or not fm.strip():
        return {}
    if _pyyaml is not None:
        try:
            loaded = _pyyaml.safe_load(fm)
        # Beyond YAMLError, PyYAML raises ValueError for impossible dates or bad
        # `!!int` tags and RecursionError for pathologically deep nesting.
        except (_pyyaml.YAMLError,) + _VALUE_ERRORS as exc:
            raise FrontmatterError(f"invalid YAML frontmatter: {exc}") from exc
        return loaded if isinstance(loaded, dict) else {}
    try:
        return _fallback_parse(fm)
    except _VALUE_ERRORS as exc:  # e.g. a malformed "\xZZ" escape
        raise FrontmatterError(f"invalid YAML frontmatter: {exc}") from exc
