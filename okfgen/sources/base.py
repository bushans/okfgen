"""Base class and shared helpers for source adapters."""

from __future__ import annotations

import re
from typing import Optional, Tuple

from ..model import Bundle


class SourceError(Exception):
    """Raised when a source cannot be ingested (bad input, missing deps, auth)."""


# --- credentials in source URLs ----------------------------------------------
# Tokens must never reach a bundle, a log line, or an MCP tool result.

_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://")
# `socrata:` also accepts a scheme-less `domain/id`, so `socrata:u:p@domain/id`
# carries userinfo with no `://` in sight.
# Adapters match their prefixes case-insensitively, so this must too.
_SCHEMELESS_PREFIX_RE = re.compile(r"^\s*(?:ckan|socrata):(?![A-Za-z][A-Za-z0-9+.\-]*://)",
                                   re.IGNORECASE)
# A bare `user:secret@host...` with no scheme (e.g. passed with a forced
# --type). Excludes `C:\\path` (backslash), `git@host:o/r` (no colon before
# "@") and `schema:./x@y.json` ("/" before "@").
_BARE_USERINFO_RE = re.compile(
    r"^\s*(?!(?:schema|bq|bigquery|firebase|fb|firestore|ckan|socrata):)"  # okfgen prefixes
    r"[^\s/@:\\]+:[^\s/@\\]+@(?=[^\s/@])", re.IGNORECASE)
# Query parameters whose values are credentials; masked wherever shown/stored.
_SECRET_PARAMS = ("token", "access_token", "refresh_token", "id_token", "api_key", "apikey",
                  "password", "passwd", "pwd", "secret", "client_secret", "private_token",
                  "signature", "app_token", "$$app_token", "x-amz-signature",
                  "x-amz-security-token", "x-goog-signature")
# Common in public URLs too (`?key=installation`), so only masked when the value
# looks like a credential: long and mixing letters and digits.
_AMBIGUOUS_PARAMS = ("key", "auth", "sig")
_SECRET_QUERY_RE = re.compile(
    r"([?&](" + "|".join(map(re.escape, _SECRET_PARAMS + _AMBIGUOUS_PARAMS)) + r")=)([^&#\s]*)",
    re.IGNORECASE)
_SECRET_LOOKING_LEN = 16
_MIN_SECRET_LEN = 4  # don't scrub trivial values like a "git" user from output


def _userinfo_span(text: str) -> Optional[Tuple[int, int]]:
    """(start, end) of the `userinfo@` part of the URL in `text`, if any."""
    m = _SCHEME_RE.search(text)
    if m:
        start = m.end()
    else:
        prefix = _SCHEMELESS_PREFIX_RE.match(text)
        if not prefix:
            bare = _BARE_USERINFO_RE.match(text)
            if bare:
                return len(text) - len(text.lstrip()), bare.end()
            return None
        start = prefix.end()
    rest = text[start:]
    cut = next((i for i, ch in enumerate(rest) if ch in "/?#"), len(rest))
    authority = rest[:cut]
    if "@" in authority:
        return start, start + authority.rfind("@") + 1
    # A password holding "/", "?" or "#" ends the apparent host early
    # ("user:pa/ss@host"). Count it as userinfo only when it reads as
    # user:secret (not host:port) and an "@" follows; otherwise an "@" in a
    # path (`https://unpkg.com/pkg@1.0`) is left alone.
    if authority.startswith("["):  # IPv6 literal: its colons are not user:secret
        return None
    user, sep, after = authority.partition(":")
    if sep and user and not after.isdigit() and "@" in rest[cut:]:
        return start, start + rest.rfind("@") + 1
    return None


def has_credentials(text: str) -> bool:
    return _userinfo_span(text) is not None


def url_userinfo(text: str) -> str:
    """The `user:secret` part of the URL in `text` (empty if none)."""
    span = _userinfo_span(text)
    return text[span[0]:span[1] - 1] if span else ""


def redact_url(text: str) -> str:
    """`text` with any `user:secret@` removed from its URL and credential-like
    query values (`?token=...`) masked; otherwise unchanged."""
    span = _userinfo_span(text)
    if span:
        text = text[:span[0]] + text[span[1]:]
    return _SECRET_QUERY_RE.sub(lambda m: m.group(1) + "***" if _is_secret_param(m) else m.group(0),
                                text)


def _is_secret_param(m: "re.Match") -> bool:
    name, value = m.group(2).lower(), m.group(3)
    if name not in _AMBIGUOUS_PARAMS:
        return True
    return (len(value) >= _SECRET_LOOKING_LEN and any(c.isdigit() for c in value)
            and any(c.isalpha() for c in value))


def scrub_secrets(text: str, source: str) -> str:
    """Remove `source`'s credentials (userinfo, secret query values) from
    arbitrary text such as an error message that embeds it in a path."""
    if not source:
        return text
    text = text.replace(source, redact_url(source))
    info = url_userinfo(source)
    if info:
        text = text.replace(info + "@", "")
    secrets = ([info.split(":", 1)[-1]] if info else [])
    secrets += [m.group(3) for m in _SECRET_QUERY_RE.finditer(source) if _is_secret_param(m)]
    for secret in secrets:
        if len(secret) >= _MIN_SECRET_LEN:
            text = text.replace(secret, "***")
    return text


def reject_credentials(value: str) -> None:
    """For HTTP sources that only read public data: fail before any request,
    with a message that never echoes the URL (urllib's own errors would)."""
    if has_credentials(value):
        raise SourceError(
            "URLs with embedded credentials (user:password@) are not supported for "
            "this source: okfgen only reads public pages and APIs. Remove the "
            "credentials and try again. For a private git repository, use --type git."
        )


class Source:
    """A source adapter converts one input string into an OKF Bundle.

    Subclasses set `kind` and implement `matches()` (for auto-detection) and
    `build()` (deterministic extraction — no LLMs, no network beyond what the
    kind inherently requires).
    """

    kind: str = "base"

    def __init__(self, input_value: str, options: Optional[dict] = None):
        self.input_value = input_value
        self.options = options or {}

    @classmethod
    def matches(cls, input_value: str) -> bool:  # pragma: no cover - overridden
        return False

    def build(self) -> Bundle:  # pragma: no cover - overridden
        raise NotImplementedError
