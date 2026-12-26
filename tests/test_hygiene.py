"""Batch B hygiene fixes: stale output after --overwrite, honest git dates,
minified-asset filtering, and visible --llm failures."""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

import pytest

from okfgen import llm
from okfgen.model import Bundle, Concept, write_bundle
from okfgen.sources import git as git_mod
from okfgen.sources.git import GitSource
from okfgen.sources.scan import scan_directory

VIEWER_MARKER = "drag to pan · scroll to zoom · click a node"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- --overwrite removes what okfgen generated before, nothing else ----------

def test_overwrite_removes_stale_generated_files_only(tmp_path):
    out = tmp_path / "b"
    first = Bundle(title="t")
    first.add(Concept(path="a.md", type="T"))
    first.add(Concept(path="old/b.md", type="T"))
    write_bundle(first, out)
    _write(out / "notes.md", "# My notes\n")  # user file without frontmatter
    _write(out / "mine.md", "---\ntype: Note\ngenerated:\n  by: human:me\n---\nx\n")
    _write(out / "custom.txt", "keep")
    _write(out / "graph.html", f"<html><div id='hint'>{VIEWER_MARKER}</div></html>")

    second = Bundle(title="t")
    second.add(Concept(path="a.md", type="T"))
    write_bundle(second, out, overwrite=True)

    assert (out / "a.md").exists()
    assert not (out / "old").exists()  # stale concept and its empty folder removed
    assert not (out / "graph.html").exists()  # stale okfgen viewer removed
    for kept in ("notes.md", "mine.md", "custom.txt"):
        assert (out / kept).exists(), kept


def test_overwrite_keeps_a_foreign_graph_html(tmp_path):
    out = tmp_path / "b"
    write_bundle(Bundle(title="t"), out)
    _write(out / "graph.html", "<html>someone else's chart</html>")
    write_bundle(Bundle(title="t"), out, overwrite=True)
    assert (out / "graph.html").exists()


# --- git sources use the commit date, not the clone time ---------------------

def test_git_last_modified_is_the_commit_date(monkeypatch):
    def run(cmd, **kwargs):
        if "clone" in cmd:
            _write(Path(cmd[-1]) / "README.md", "# R\n")
            _write(Path(cmd[-1]) / "docs" / "guide.md", "# Guide\n")
            _write(Path(cmd[-1]) / "src" / "app.py", "def run():\n    pass\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        assert "log" in cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="2025-03-04T05:06:07+00:00\n", stderr="")

    monkeypatch.setattr(git_mod.shutil, "which", lambda _: "git")
    monkeypatch.setattr(git_mod.subprocess, "run", run)
    bundle = GitSource("https://github.com/o/r.git").build()
    dated = [c for c in bundle.concepts if c.sources]
    assert dated and all(c.sources[0]["last_modified"] == "2025-03-04T05:06:07+00:00"
                         for c in dated)


def test_local_scan_still_uses_file_mtimes(tmp_path):
    _write(tmp_path / "docs" / "guide.md", "# Guide\n")
    bundle = scan_directory(tmp_path, title="x", source_label="x")
    doc = next(c for c in bundle.concepts if c.path.startswith("docs/"))
    assert doc.sources[0]["last_modified"].endswith("Z")


# --- minified assets are not treated as source code ---------------------------

def test_minified_files_are_skipped(tmp_path):
    _write(tmp_path / "web" / "app.js", "function shown() {}\n")
    _write(tmp_path / "web" / "app.min.js", "function hidden(){}\n")
    _write(tmp_path / "web" / "site.min.css", "body{}\n")
    bundle = scan_directory(tmp_path, title="x", source_label="x")
    body = "".join(c.body for c in bundle.concepts)
    assert "shown" in body and "hidden" not in body and "app.min.js" not in body


# --- --llm failures are visible -------------------------------------------------

def _fake_anthropic(create):
    client = types.SimpleNamespace(messages=types.SimpleNamespace(create=create))
    return types.SimpleNamespace(Anthropic=lambda: client)


def test_llm_request_failure_warns(monkeypatch):
    def create(**kwargs):
        raise RuntimeError("model not found")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setitem(sys.modules, "anthropic", _fake_anthropic(create))
    with pytest.warns(UserWarning, match="LLM request failed.*model not found"):
        assert llm.synthesize_answer("q", "context") is None


def test_llm_missing_package_warns_when_key_is_set(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setitem(sys.modules, "anthropic", None)  # import raises ImportError
    with pytest.warns(UserWarning, match="anthropic"):
        assert llm.enrich_description("t", "Table", "body") is None


def test_llm_without_key_is_silent_and_off(monkeypatch, recwarn):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert llm.available() is False
    assert llm.write_skill_description("t", "s", ["k"]) is None
    assert not recwarn.list


def test_llm_success_returns_text(monkeypatch):
    def create(**kwargs):
        return types.SimpleNamespace(content=[types.SimpleNamespace(text="  A sentence.  ")])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setitem(sys.modules, "anthropic", _fake_anthropic(create))
    assert llm.synthesize_answer("q", "c") == "A sentence."


def test_default_llm_model_is_current(monkeypatch):
    import importlib
    monkeypatch.delenv("OKFGEN_LLM_MODEL", raising=False)
    assert importlib.reload(llm)._DEFAULT_MODEL == "claude-opus-5-5"
    monkeypatch.setenv("OKFGEN_LLM_MODEL", "claude-sonnet-5-5")
    assert importlib.reload(llm)._DEFAULT_MODEL == "claude-sonnet-5-5"
    monkeypatch.delenv("OKFGEN_LLM_MODEL")
    importlib.reload(llm)


# --- re-review: overwrite cleanup is index-scoped and link-safe ---------------

def _two_runs(out, first_paths, second_paths):
    first = Bundle(title="t")
    for p in first_paths:
        first.add(Concept(path=p, type="T"))
    write_bundle(first, out)
    second = Bundle(title="t")
    for p in second_paths:
        second.add(Concept(path=p, type="T"))
    return second


def test_overwrite_never_touches_git_or_unlisted_folders(tmp_path):
    out = tmp_path / "b"
    second = _two_runs(out, ["a.md", "old/b.md"], ["a.md"])
    (out / ".git" / "refs" / "heads").mkdir(parents=True)  # empty, as after `git gc`
    (out / ".git" / "refs" / "tags").mkdir()
    (out / "my-empty-folder").mkdir()
    _write(out / "nested" / "x.md", "---\ntype: T\ngenerated:\n  by: okfgen/0.1.0\n---\nx\n")
    write_bundle(second, out, overwrite=True)
    assert (out / ".git" / "refs" / "heads").is_dir() and (out / ".git" / "refs" / "tags").is_dir()
    assert (out / "my-empty-folder").is_dir()
    assert (out / "nested" / "x.md").exists()  # another bundle's file, not in our index
    assert not (out / "old").exists()  # ours, listed in the previous index


def test_overwrite_without_previous_index_deletes_nothing(tmp_path):
    out = tmp_path / "b"
    _write(out / "stale.md", "---\ntype: T\ngenerated:\n  by: okfgen/0.1.0\n---\nx\n")
    write_bundle(Bundle(title="t"), out, overwrite=True)
    assert (out / "stale.md").exists()


def test_overwrite_does_not_delete_through_links(tmp_path):
    outside = tmp_path / "outside"
    _write(outside / "keep.md", "---\ntype: T\ngenerated:\n  by: okfgen/0.1.0\n---\nmine\n")
    out = tmp_path / "b"
    second = _two_runs(out, ["a.md"], ["a.md"])
    try:
        import os
        os.symlink(outside, out / "ext", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory links not supported here")
    index = out / "index.md"
    index.write_text(index.read_text(encoding="utf-8") + "\n- [k](/ext/keep.md)\n", encoding="utf-8")
    write_bundle(second, out, overwrite=True)
    assert (outside / "keep.md").exists()


def test_llm_empty_reply_warns(monkeypatch):
    def create(**kwargs):
        return types.SimpleNamespace(content=[])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setitem(sys.modules, "anthropic", _fake_anthropic(create))
    with pytest.warns(UserWarning, match="empty"):
        assert llm.enrich_description("t", "Table", "body") is None


def test_overwrite_ignores_short_name_aliases_of_hidden_folders(tmp_path):
    out = tmp_path / "b"
    second = _two_runs(out, ["a.md"], ["a.md"])
    _write(out / ".git" / "x.md", "---\ntype: T\ngenerated:\n  by: okfgen/0.1.0\n---\nx\n")
    if not (out / "GIT~1" / "x.md").exists():
        pytest.skip("no 8.3 short names on this filesystem")
    index = out / "index.md"
    index.write_text(index.read_text(encoding="utf-8") + "\n- [x](/GIT~1/x.md)\n", encoding="utf-8")
    write_bundle(second, out, overwrite=True)
    assert (out / ".git" / "x.md").exists()
