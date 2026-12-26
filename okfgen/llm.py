"""Optional LLM hooks.

okfgen is deterministic by default. These helpers are only used when the user
opts in with `--llm`. They require the `anthropic` package and an
ANTHROPIC_API_KEY; when either is missing they return None so callers fall back
to deterministic behavior. Nothing here runs during normal (default) operation.
"""

from __future__ import annotations

import os
import warnings
from typing import List, Optional

# Latest capable model per the current Anthropic lineup.
_DEFAULT_MODEL = os.environ.get("OKFGEN_LLM_MODEL", "claude-opus-5-5")


def _warn(reason: str) -> None:
    """Make a skipped --llm step visible on stderr; output stays deterministic."""
    warnings.warn(f"okfgen --llm: {reason}; continuing without the LLM.",
                  UserWarning, stacklevel=3)


def _client():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic  # type: ignore
    except ImportError:
        _warn("ANTHROPIC_API_KEY is set but the `anthropic` package is not installed "
              "(pip install anthropic)")
        return None
    try:
        return anthropic.Anthropic()
    except Exception as exc:  # SDK construction errors are not a stable type set
        _warn(f"could not create the Anthropic client ({type(exc).__name__}: {exc})")
        return None


def _complete(system: str, user: str, max_tokens: int = 1024) -> Optional[str]:
    client = _client()
    if client is None:
        return None
    try:
        msg = client.messages.create(
            model=_DEFAULT_MODEL,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        text = "".join(getattr(b, "text", "") for b in msg.content).strip()
    except Exception as exc:  # network, auth, rate-limit, bad model, ...
        _warn(f"LLM request failed ({type(exc).__name__}: {exc})")
        return None
    if not text:
        _warn(f"the model returned an empty reply (stop_reason={getattr(msg, 'stop_reason', '?')})")
        return None
    return text


def available() -> bool:
    return _client() is not None


def synthesize_answer(question: str, context: str) -> Optional[str]:
    """Phrase a grounded answer from retrieved OKF context (reasoning agent)."""
    system = (
        "You answer questions strictly from the provided Open Knowledge Format "
        "concept excerpts. Cite concept titles inline. If the context is "
        "insufficient, say so. Be concise."
    )
    user = f"Question: {question}\n\nContext:\n{context}"
    return _complete(system, user, max_tokens=2000)


def write_skill_description(title: str, summary: str, keywords: List[str]) -> Optional[str]:
    """Write a triggering `description` for an Agent Skill (enables good routing)."""
    system = (
        "You write the `description` field for an Agent Skill. It must state what "
        "knowledge the skill provides AND when to use it (trigger conditions and "
        "keywords), in 1-2 sentences, under 500 characters. No markdown, no preamble."
    )
    user = (f"Skill subject: {title}\nSummary: {summary}\n"
            f"Key terms: {', '.join(keywords)}")
    result = _complete(system, user, max_tokens=1000)
    return result[:900] if result else None


def enrich_description(title: str, ctype: str, body: str, doc_context: str = "") -> Optional[str]:
    """Write a richer one-sentence description for a concept (enrichment agent)."""
    system = (
        "You write a single, precise sentence describing a data/knowledge "
        "concept for a catalog. No preamble, no markdown, one sentence."
    )
    user = f"Concept type: {ctype}\nTitle: {title}\nBody:\n{body[:2000]}"
    if doc_context:
        user += f"\n\nAuthoritative documentation:\n{doc_context[:2000]}"
    return _complete(system, user, max_tokens=1000)
