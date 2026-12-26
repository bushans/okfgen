"""Round-trip tests for the hand-rolled YAML emitter and the fallback parser.

Every case runs twice: once with PyYAML (when installed) and once with the
zero-dependency fallback parser, which is what users without PyYAML get.
"""

from __future__ import annotations

import pytest

from okfgen import yamlfm
from okfgen.model import Concept, make_source


@pytest.fixture(params=["pyyaml", "fallback"])
def parser_mode(request, monkeypatch):
    if request.param == "pyyaml":
        if yamlfm._pyyaml is None:
            pytest.skip("PyYAML not installed")
    else:
        monkeypatch.setattr(yamlfm, "_pyyaml", None)
    return request.param


def _roundtrip(frontmatter):
    raw, _ = yamlfm.split_frontmatter(yamlfm.dump_document(frontmatter, "body"))
    return yamlfm.parse(raw)


TRICKY_STRINGS = [
    "plain",
    "Sales # 2024",
    "on", "Off", "y", "N", "yes", "No", "~", "null",
    "2024-01-01",
    "2024-01-01T10:00:00Z",
    "line1\nline2",
    "a\n---\nb",
    "cr\rhere",
    "form\x0cfeed",
    "esc\x1bseq",
    'quote "inside"',
    "back\\slash",
    "tab\there",
    "colon: here",
    "  lead",
    "trail  ",
    "#hash",
    "- dash",
    "0.1",
    "12",
    "",
    "émoji ✓",
]


@pytest.mark.parametrize("value", TRICKY_STRINGS)
def test_string_values_roundtrip_unchanged(parser_mode, value):
    parsed = _roundtrip({"type": "T", "description": value})
    assert parsed["description"] == value
    assert parsed["type"] == "T"


def test_emitted_scalars_stay_on_one_line():
    # A newline inside a value must never produce a bare `---` line that would
    # terminate the frontmatter block early.
    doc = yamlfm.dump_document({"type": "T", "description": "a\n---\nb"}, "body")
    assert doc.count("\n---\n") == 1  # only the real closing delimiter


def test_concept_frontmatter_roundtrips(parser_mode):
    concept = Concept(
        path="tables/orders.md", type="Table", title="Orders: daily # snapshot",
        description="One row per order.", resource="https://example.com/orders",
        tags=["sales", "on"], timestamp="2026-04-15T00:00:00Z",
        sources=[
            make_source("https://example.com/orders", id="tbl", title="SRC TITLE",
                        author="team:sales", usage_count=5000,
                        last_modified="2026-04-15"),
            make_source("https://example.com/docs", title="Docs"),
        ],
    )
    raw, _ = yamlfm.split_frontmatter(concept.render())
    fm = yamlfm.parse(raw)

    assert fm["type"] == "Table"
    assert fm["title"] == "Orders: daily # snapshot"  # not overwritten by a source title
    assert fm["tags"] == ["sales", "on"]
    assert fm["sources"] == [
        {"resource": "https://example.com/orders", "id": "tbl", "title": "SRC TITLE",
         "author": "team:sales", "usage_count": 5000,
         "last_modified": "2026-04-15T00:00:00Z"},
        {"resource": "https://example.com/docs", "title": "Docs"},
    ]
    assert fm["generated"]["at"] == "2026-04-15T00:00:00Z"
    assert fm["generated"]["by"].startswith("okfgen/")
    assert "id" not in fm and "by" not in fm  # nested keys not lifted to top level


def test_fallback_parses_flow_mapping_and_comments(monkeypatch):
    monkeypatch.setattr(yamlfm, "_pyyaml", None)
    fm = yamlfm.parse(
        "type: Metric\n"
        "usage_window: { from: 2026-06-01T00:00:00Z, to: 2026-06-30T00:00:00Z }\n"
        "stale_after: 2026-09-23T00:00:00Z   # content is stale after this\n"
        'tags: ["a, b", c]\n'
        "count: 42\n"
        "ratio: 0.5\n"
        "flag: true\n"
        "nothing: null\n"
    )
    assert fm["usage_window"] == {"from": "2026-06-01T00:00:00Z", "to": "2026-06-30T00:00:00Z"}
    assert fm["stale_after"] == "2026-09-23T00:00:00Z"
    assert fm["tags"] == ["a, b", "c"]
    assert fm["count"] == 42 and fm["ratio"] == 0.5
    assert fm["flag"] is True and fm["nothing"] is None


def test_fallback_parses_nested_block_mapping(monkeypatch):
    monkeypatch.setattr(yamlfm, "_pyyaml", None)
    fm = yamlfm.parse("type: T\ngenerated:\n  by: okfgen/1\n  at: \"2026-01-01T00:00:00Z\"\ntitle: x\n")
    assert fm == {"type": "T", "generated": {"by": "okfgen/1", "at": "2026-01-01T00:00:00Z"}, "title": "x"}


def test_parse_raises_frontmatter_error_on_invalid_yaml():
    if yamlfm._pyyaml is None:
        pytest.skip("PyYAML not installed")
    with pytest.raises(yamlfm.FrontmatterError):
        yamlfm.parse("type: [unclosed")


# --- follow-up review: C1 controls, parse errors, fallback regressions ------

@pytest.mark.parametrize("value", ["Bob\x92s Tool", "nel\x85here", "c1\x9f", "nonchar\ufffe",
                                   "lone\ud800surrogate"])
def test_unsafe_unicode_roundtrips(parser_mode, value):
    assert _roundtrip({"type": "T", "description": value})["description"] == value


@pytest.mark.parametrize("text", ["timestamp: 2024-02-30", "n: !!int abc"])
def test_pyyaml_value_errors_become_frontmatter_errors(text):
    if yamlfm._pyyaml is None:
        pytest.skip("PyYAML not installed")
    with pytest.raises(yamlfm.FrontmatterError):
        yamlfm.parse(text)


@pytest.mark.parametrize("text", ['a: "\\xZZ"', 'a: "\\UFFFFFFFF"'])
def test_fallback_bad_escapes_become_frontmatter_errors(monkeypatch, text):
    monkeypatch.setattr(yamlfm, "_pyyaml", None)
    with pytest.raises(yamlfm.FrontmatterError):
        yamlfm.parse(text)


def test_fallback_comment_after_key_keeps_block(monkeypatch):
    monkeypatch.setattr(yamlfm, "_pyyaml", None)
    fm = yamlfm.parse("tags: # c\n  - a\nsources:  # provenance\n  - resource: x\n")
    assert fm == {"tags": ["a"], "sources": [{"resource": "x"}]}


def test_fallback_value_on_next_line_is_a_scalar(monkeypatch):
    monkeypatch.setattr(yamlfm, "_pyyaml", None)
    fm = yamlfm.parse("type:\n  Table\ndescription:\n  line one\n  line two\n")
    assert fm == {"type": "Table", "description": "line one line two"}


def test_fallback_skips_garbage_lines_at_top_level(monkeypatch):
    monkeypatch.setattr(yamlfm, "_pyyaml", None)
    assert yamlfm.parse("not a key line\ntype: T\n") == {"type": "T"}


# --- Batch B, phase 2: number-like strings, unusual keys, apostrophes --------

@pytest.mark.parametrize("value", ["=", "<<", "0x1A", "0b10", "0o17", "1_000", "1_", ".inf",
                                   "-.inf", ".NaN", "2024_01", "1:20", "+12", "1e3"])
def test_number_like_and_special_strings_roundtrip(parser_mode, value):
    assert _roundtrip({"type": "T", "title": value})["title"] == value


def test_fallback_reads_unusual_and_quoted_keys(monkeypatch):
    monkeypatch.setattr(yamlfm, "_pyyaml", None)
    fm = yamlfm.parse("títle: x\nMy Key: v\n\"type\": Table\n'q''k': w\n")
    assert fm == {"títle": "x", "My Key": "v", "type": "Table", "q'k": "w"}


def test_fallback_nested_mapping_with_unusual_first_key(monkeypatch):
    monkeypatch.setattr(yamlfm, "_pyyaml", None)
    assert yamlfm.parse("x:\n  My Key: v\n  other: w\n") == {"x": {"My Key": "v", "other": "w"}}


def test_fallback_apostrophes_inside_plain_values(monkeypatch):
    monkeypatch.setattr(yamlfm, "_pyyaml", None)
    fm = yamlfm.parse("title: Bob's guide # note\ntags: [Bob's, Alice]\n")
    assert fm == {"title": "Bob's guide", "tags": ["Bob's", "Alice"]}


def test_fallback_sequence_item_with_quoted_key(monkeypatch):
    monkeypatch.setattr(yamlfm, "_pyyaml", None)
    assert yamlfm.parse('s:\n  - "a": 1\n    b: 2\n') == {"s": [{"a": 1, "b": 2}]}


def test_fallback_flow_values_may_be_quoted_after_a_colon(monkeypatch):
    monkeypatch.setattr(yamlfm, "_pyyaml", None)
    fm = yamlfm.parse('g: {by: "a, b", at: x}\nh: {"k": "x, y"}\n')
    assert fm == {"g": {"by": "a, b", "at": "x"}, "h": {"k": "x, y"}}
