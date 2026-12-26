"""Offline tests for source-adapter paths not covered elsewhere: the web
crawl loop, local directories, a real `git clone` of a throwaway local repo,
and the manifest/definition parsers in the directory scanner."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from okfgen.sources import SourceError
from okfgen.sources import git as git_mod
from okfgen.sources.git import GitSource
from okfgen.sources.localdir import LocalDirSource
from okfgen.sources.scan import scan_directory
from okfgen.sources.webdocs import WebDocsSource


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- web docs crawl ----------------------------------------------------------

class _Site(WebDocsSource):
    """A crawler whose network is a dict of URL -> HTML."""

    pages = {
        "https://docs.example.com/": (
            "<title>Home</title><h1>Home</h1><p>Welcome to the docs. More here.</p>"
            "<a href='/guide'>guide</a><a href='https://other.example.com/x'>other</a>"
            "<a href='/broken'>broken</a>"
        ),
        "https://docs.example.com/guide": (
            "<title>Guide</title><h2>Setup</h2><p>Install it.</p><a href='/deep'>deep</a>"
        ),
        "https://docs.example.com/deep": "<title>Deep</title><p>Too deep.</p>",
    }

    def _fetch(self, url):
        if url in self.pages:
            return self.pages[url], url
        raise SourceError(f"404 for {url}")


def test_crawl_follows_same_host_links_within_depth():
    bundle = _Site("https://docs.example.com/", options={"max_depth": 1}).build()
    titles = {c.title for c in bundle.concepts}
    assert titles == {"Home", "Guide"}  # /deep is depth 2; /broken 404s; other host skipped
    assert {c.resource for c in bundle.concepts} == {
        "https://docs.example.com/", "https://docs.example.com/guide"}
    assert bundle.log_entries and "Crawled 2 page(s)" in bundle.log_entries[0].text


def test_crawl_respects_max_pages():
    bundle = _Site("https://docs.example.com/", options={"max_pages": 1}).build()
    assert len(bundle.concepts) == 1


def test_crawl_surfaces_seed_failure():
    with pytest.raises(SourceError):
        _Site("https://docs.example.com/missing").build()


def test_crawl_with_no_html_pages_raises():
    class _Empty(WebDocsSource):
        def _fetch(self, url):
            return None  # e.g. the seed served a PDF
    with pytest.raises(SourceError, match="No HTML pages"):
        _Empty("https://docs.example.com/").build()


def test_webdocs_matches():
    assert WebDocsSource.matches("https://docs.example.com/")
    assert not WebDocsSource.matches("https://github.com/o/r.git")
    assert not WebDocsSource.matches("ftp://example.com/")


# --- local directory ---------------------------------------------------------

def test_localdir_builds_with_title_and_label_overrides(tmp_path):
    _write(tmp_path / "proj" / "README.md", "# Proj\n\nHello.\n")
    src = LocalDirSource(str(tmp_path / "proj"),
                         options={"title": "My Project", "source_label": "proj"})
    bundle = src.build()
    assert bundle.title == "My Project" and bundle.source == "proj"
    assert LocalDirSource.matches(str(tmp_path / "proj"))


def test_localdir_rejects_non_directory(tmp_path):
    assert not LocalDirSource.matches(str(tmp_path / "missing"))
    with pytest.raises(SourceError):
        LocalDirSource(str(tmp_path / "missing")).build()


# --- git ---------------------------------------------------------------------

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


@needs_git
def test_git_clones_a_local_repository(tmp_path):
    repo = tmp_path / "src"
    _write(repo / "README.md", "# Demo\n\nA demo repo.\n")
    _write(repo / "app" / "main.py", "def run():\n    pass\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(git + ["init", "-q", str(repo)], check=True)
    subprocess.run(git + ["-C", str(repo), "add", "."], check=True)
    subprocess.run(git + ["-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    url = repo.resolve().as_uri()
    bundle = GitSource(url, options={"title": "demo"}).build()
    assert bundle.source == url
    assert any(c.path == "overview.md" and c.title == "demo" for c in bundle.concepts)
    assert any("run" in c.body for c in bundle.concepts if c.path.startswith("modules/"))


def test_git_requires_git_on_path(monkeypatch):
    monkeypatch.setattr(git_mod.shutil, "which", lambda _: None)
    with pytest.raises(SourceError, match="not found on PATH"):
        GitSource("https://github.com/o/r.git").build()


def test_git_clone_timeout_is_reported(monkeypatch):
    def run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(git_mod.shutil, "which", lambda _: "git")
    monkeypatch.setattr(git_mod.subprocess, "run", run)
    with pytest.raises(SourceError, match="timed out"):
        GitSource("https://github.com/o/r.git").build()


def test_git_matches_and_repo_name():
    assert GitSource.matches("git@github.com:o/r.git")
    assert GitSource.matches("https://gitlab.com/o/r")
    assert not GitSource.matches("https://docs.example.com/")
    assert GitSource("x")._repo_name("git@github.com:o/my-repo.git") == "my-repo"
    assert GitSource("x")._web_resource_base("git@github.com:o/r.git") == \
        "https://github.com/o/r/blob/HEAD"
    assert GitSource("x")._web_resource_base("https://example.org/o/r.git") == \
        "https://example.org/o/r"


# --- scanner: manifests and language definitions ----------------------------

def test_scan_parses_manifests_and_definitions(tmp_path):
    root = tmp_path / "poly"
    _write(root / "README.md", "# Poly\n")
    _write(root / "package.json", '{"dependencies": {"express": "^4"}, "devDependencies": {"jest": "1"}}')
    _write(root / "requirements.txt", "requests>=2\n# comment\nflask[async]==3\n")
    _write(root / "go.mod", "module x\n\nrequire (\n\tgithub.com/pkg/errors v0.9.1\n)\n")
    _write(root / "Cargo.toml", '[package]\nname = "x"\n\n[dependencies]\nserde = "1"\n\n[dev-dependencies]\n')
    _write(root / "src" / "main.go", "package main\n\nfunc Serve() {}\ntype Config struct {}\n")
    _write(root / "src" / "lib.rs", "pub fn parse() {}\npub struct Token;\n")
    _write(root / "src" / "App.java", "public class App {}\n")
    _write(root / "src" / "index.ts", "export interface Options {}\nexport function start() {}\n")

    bundle = scan_directory(root, title="poly", source_label="poly")
    deps = next(c for c in bundle.concepts if c.path == "dependencies.md").body
    for name in ("express", "jest", "requests", "flask", "github.com/pkg/errors", "serde"):
        assert name in deps
    module = next(c for c in bundle.concepts if c.path.startswith("modules/src")).body
    for name in ("Serve", "Config", "parse", "Token", "App", "Options", "start"):
        assert name in module


def test_scan_tolerates_invalid_package_json(tmp_path):
    _write(tmp_path / "README.md", "# X\n")
    _write(tmp_path / "package.json", "{not json")
    bundle = scan_directory(tmp_path, title="x", source_label="x")
    assert all(c.path != "dependencies.md" for c in bundle.concepts)
