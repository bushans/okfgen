"""Regression tests for the release-blocking review findings (Batch A, items 3-8)."""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from okfgen import yamlfm
from okfgen.consumer import load_bundle
from okfgen.mcp_server import generate_bundle, make_skill
from okfgen.model import Bundle, Concept, write_bundle
from okfgen.sources import SourceError
from okfgen.sources import git as git_mod
from okfgen.sources.bigquery import BigQuerySource
from okfgen.sources.ckan import CkanSource
from okfgen.sources.firebase import FirebaseSource
from okfgen.sources.scan import scan_directory
from okfgen.sources.socrata import SocrataSource
from okfgen.sources.webdocs import WebDocsSource
from okfgen.validate import validate_bundle
from okfgen.visualize import build_graph_data

SECRET = "ghp_SECRET123"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- item 3: one malformed file must not crash a command --------------------

needs_pyyaml = pytest.mark.skipif(yamlfm._pyyaml is None, reason="PyYAML not installed")


@needs_pyyaml
def test_validate_survives_malformed_root_index(tmp_path):
    _write(tmp_path / "index.md", "---\nokf_version: [unclosed\n---\n# Index\n")
    _write(tmp_path / "c.md", "---\ntype: Thing\n---\nbody\n")
    result = validate_bundle(str(tmp_path))
    assert result.conformant  # reserved index.md is not a concept
    assert any("index.md" in i.file for i in result.issues)


@needs_pyyaml
def test_load_bundle_skips_unparseable_concept(tmp_path):
    _write(tmp_path / "good.md", "---\ntype: Thing\ntitle: Good\n---\nbody\n")
    _write(tmp_path / "bad.md", "---\ntype: [unclosed\n---\nbody\n")
    with pytest.warns(UserWarning, match="skipped 1 unparseable"):
        bundle = load_bundle(str(tmp_path))
    assert [c.path for c in bundle.concepts] == ["good.md"]
    assert bundle.skipped == ["bad.md"]


def test_load_bundle_tolerates_scalar_tags(tmp_path):
    _write(tmp_path / "c.md", "---\ntype: Thing\ntags: 5\n---\nbody\n")
    assert load_bundle(str(tmp_path)).concepts[0].tags == ["5"]


# --- item 4: credentials in git URLs never reach the bundle -----------------

def test_web_resource_base_strips_credentials():
    url = f"https://{SECRET}@github.com/o/r.git"
    base = git_mod.GitSource(url)._web_resource_base(url)
    assert SECRET not in base
    assert base == "https://github.com/o/r/blob/HEAD"


def _fake_clone(returncode=0, stderr=""):
    def run(cmd, **kwargs):
        if returncode == 0 and "clone" in cmd:  # the adapter also runs `git log`
            _write(Path(cmd[-1]) / "README.md", "# Repo\n\nHello.\n")
        return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr=stderr)
    return run


def test_git_bundle_contains_no_credentials(monkeypatch):
    monkeypatch.setattr(git_mod.shutil, "which", lambda _: "git")
    monkeypatch.setattr(git_mod.subprocess, "run", _fake_clone())
    bundle = git_mod.GitSource(f"https://user:{SECRET}@github.com/o/r.git").build()
    assert SECRET not in bundle.source
    for c in bundle.concepts:
        assert SECRET not in c.render()


def test_git_clone_error_redacts_credentials(monkeypatch):
    url = f"https://{SECRET}@github.com/o/r.git"
    monkeypatch.setattr(git_mod.shutil, "which", lambda _: "git")
    monkeypatch.setattr(git_mod.subprocess, "run",
                        _fake_clone(128, f"fatal: repository '{url}' not found"))
    with pytest.raises(SourceError) as err:
        git_mod.GitSource(url).build()
    assert SECRET not in str(err.value)


# --- item 5: symlinks are not followed out of the scanned tree --------------

def test_scan_ignores_symlinks(tmp_path):
    outside = tmp_path / "outside"
    _write(outside / "secret.md", "# Secret\n\nTOP-SECRET-CONTENT\n")
    root = tmp_path / "repo"
    _write(root / "README.md", "# Repo\n")
    (root / "docs").mkdir()
    try:
        os.symlink(outside / "secret.md", root / "docs" / "leak.md")
        os.symlink(outside, root / "linked", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported here")
    bundle = scan_directory(root, title="repo", source_label="repo")
    assert all("TOP-SECRET-CONTENT" not in c.body for c in bundle.concepts)


# --- item 6: slug collisions never overwrite concepts ------------------------

class _StubCkan(CkanSource):
    def _api(self, action, **params):
        if action == "package_show":
            return {"title": "T", "resources": [
                {"id": "a", "name": "Data", "format": "CSV", "url": "https://p/a.csv"},
                {"id": "b", "name": "Data", "format": "JSON", "url": "https://p/b.json"},
            ]}
        raise AssertionError(action)


def _assert_links_resolve(bundle: Bundle) -> None:
    paths = {c.path for c in bundle.concepts}
    for c in bundle.concepts:
        for target in __import__("re").findall(r"\]\(/([^)]+)\)", c.body):
            assert target in paths, f"{c.path} links to missing {target}"


def test_ckan_duplicate_resource_names_keep_both():
    bundle = _StubCkan("ckan:https://p/dataset/x").build()
    res = sorted(c.path for c in bundle.concepts if c.path.startswith("resources/"))
    assert res == ["resources/data-1.md", "resources/data.md"]
    _assert_links_resolve(bundle)


def _install_fake_module(monkeypatch, name, module):
    google = types.ModuleType("google")
    cloud = types.ModuleType("google.cloud")
    google.cloud = cloud
    setattr(cloud, name, module)
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    monkeypatch.setitem(sys.modules, f"google.cloud.{name}", module)


def test_bigquery_case_colliding_datasets_keep_both(monkeypatch):
    def table(tid):
        field = types.SimpleNamespace(name="id", field_type="STRING", mode="REQUIRED",
                                      description="key | id")
        t = types.SimpleNamespace(table_id=tid, description=None, schema=[field], num_rows=3,
                                  num_bytes=10, table_type="TABLE",
                                  modified=dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc))
        t.reference = t
        return t

    def dataset(did):
        d = types.SimpleNamespace(dataset_id=did, description=None, location="US")
        d.reference = d
        return d

    tables = {"Sales": [table("orders")], "sales": [table("orders")]}

    class Client:
        def __init__(self, project):
            pass

        def list_datasets(self, project):
            return [dataset("Sales"), dataset("sales")]

        def get_dataset(self, ref):
            return ref

        def list_tables(self, ref):
            return tables[ref.dataset_id]

        def get_table(self, ref):
            return ref

    _install_fake_module(monkeypatch, "bigquery", types.SimpleNamespace(Client=Client))
    bundle = BigQuerySource("bq:proj").build()
    paths = [c.path for c in bundle.concepts]
    assert len(paths) == len(set(paths)) == 5  # overview + 2 datasets + 2 tables
    _assert_links_resolve(bundle)
    table_concept = next(c for c in bundle.concepts if c.path.startswith("tables/"))
    assert table_concept.sources[0]["last_modified"] == "2026-01-02T00:00:00+00:00"


def test_firebase_case_colliding_collections_keep_both(monkeypatch):
    class Coll:
        def __init__(self, cid):
            self.id = cid

        def limit(self, n):
            return self

        def stream(self):
            doc = types.SimpleNamespace(id="d1", to_dict=lambda: {"name": "x", "age": 3})
            return [doc]

    class Client:
        def __init__(self, project):
            pass

        def collections(self):
            return [Coll("Users"), Coll("users")]

    _install_fake_module(monkeypatch, "firestore", types.SimpleNamespace(Client=Client))
    bundle = FirebaseSource("firebase:proj").build()
    colls = sorted(c.path for c in bundle.concepts if c.path.startswith("collections/"))
    assert colls == ["collections/users-1.md", "collections/users.md"]
    _assert_links_resolve(bundle)


# --- item 7: visualizer only links http(s) resources -------------------------

def test_graph_data_drops_non_http_resource_links(tmp_path):
    b = Bundle(title="v")
    b.add(Concept(path="bad.md", type="T", title="bad", resource="javascript:alert(1)"))
    b.add(Concept(path="ok.md", type="T", title="ok", resource="https://example.com"))
    write_bundle(b, tmp_path / "b")
    nodes = {n["id"]: n for n in build_graph_data(load_bundle(str(tmp_path / "b")))["nodes"]}
    assert nodes["bad.md"]["resource_url"] == ""
    assert nodes["ok.md"]["resource_url"] == "https://example.com"


def test_visualizer_template_links_only_resource_url():
    src = Path(__file__).resolve().parent.parent.joinpath("okfgen", "visualize.py").read_text(encoding="utf-8")
    assert 'href="${esc(n.resource)}"' not in src
    assert "n.resource_url" in src


# --- item 8: MCP tools do not overwrite unless asked -------------------------

SCHEMA = ('{"project":"p","datasets":[{"id":"s","tables":[{"name":"t","columns":'
          '[{"name":"id","type":"STRING"}]}]}]}')


def test_mcp_generate_refuses_nonempty_dir_by_default(tmp_path):
    schema = tmp_path / "s.json"
    schema.write_text(SCHEMA, encoding="utf-8")
    out = tmp_path / "out"
    _write(out / "index.md", "KEEP ME")
    msg = generate_bundle(f"schema:{schema}", out_dir=str(out))
    assert msg.startswith("error:")
    assert (out / "index.md").read_text(encoding="utf-8") == "KEEP ME"
    assert "Generated" in generate_bundle(f"schema:{schema}", out_dir=str(out), overwrite=True)


def test_mcp_skill_refuses_nonempty_dir_by_default(tmp_path):
    schema = tmp_path / "s.json"
    schema.write_text(SCHEMA, encoding="utf-8")
    out = tmp_path / "skill"
    _write(out / "SKILL.md", "KEEP ME")
    assert make_skill(f"schema:{schema}", out_dir=str(out)).startswith("error:")
    assert (out / "SKILL.md").read_text(encoding="utf-8") == "KEEP ME"
    assert "Wrote skill" in make_skill(f"schema:{schema}", out_dir=str(out), overwrite=True)


# --- follow-up review: crash paths and remaining credential leaks -----------

@needs_pyyaml
def test_load_bundle_warns_and_skips_invalid_date(tmp_path):
    _write(tmp_path / "good.md", "---\ntype: Thing\n---\nbody\n")
    _write(tmp_path / "bad.md", "---\ntype: Thing\ntimestamp: 2024-02-30\n---\nbody\n")
    with pytest.warns(UserWarning, match="skipped 1 unparseable"):
        bundle = load_bundle(str(tmp_path))
    assert bundle.skipped == ["bad.md"]


@needs_pyyaml
def test_validate_survives_invalid_date_in_root_index(tmp_path):
    _write(tmp_path / "index.md", "---\nokf_version: 2024-02-30\n---\n# Index\n")
    _write(tmp_path / "c.md", "---\ntype: Thing\n---\nbody\n")
    assert validate_bundle(str(tmp_path)).conformant


def test_scan_writes_parseable_frontmatter_for_cp1252_readme(tmp_path):
    (tmp_path / "README.md").write_bytes(b"# Bob\x92s Tool\n\nHello.\n")
    bundle = scan_directory(tmp_path, title="t", source_label="t")
    write_bundle(bundle, tmp_path / "out")
    loaded = load_bundle(str(tmp_path / "out"))
    assert not loaded.skipped
    overview = loaded.get("overview.md")
    assert overview.description == "Bob\u2019s Tool"  # cp1252 0x92 is a right quote


@pytest.mark.parametrize("url", [
    f"https://user:{SECRET}@github.com/o/r.git",
    "https://user:SEC#RET123@github.com/o/r.git",
    "https://user:SEC?RET123@github.com/o/r.git",
    "https://user:SEC/RET123@github.com/o/r.git",
])
def test_redact_url_removes_all_userinfo(url):
    redacted = git_mod.redact_url(url)
    assert "SEC" not in redacted and "user" not in redacted
    assert redacted.startswith("https://") and redacted.endswith("github.com/o/r.git")


def test_scrub_leaves_ssh_git_user_output_readable():
    url = "ssh://git@github.com/o/r.git"
    text = "github.com: git-upload-pack 'o/r.git' failed"
    assert git_mod._scrub(text, url) == text


def test_cli_generate_does_not_print_credentials(monkeypatch, capsys):
    from okfgen.cli import main
    monkeypatch.setattr(git_mod.shutil, "which", lambda _: "git")
    monkeypatch.setattr(git_mod.subprocess, "run", _fake_clone(128, "fatal: nope"))
    assert main(["generate", f"https://user:{SECRET}@github.com/o/r.git", "--type", "git"]) == 2
    captured = capsys.readouterr()
    assert SECRET not in captured.err and SECRET not in captured.out


def test_git_timeout_error_has_no_chained_command(monkeypatch):
    def run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(git_mod.shutil, "which", lambda _: "git")
    monkeypatch.setattr(git_mod.subprocess, "run", run)
    with pytest.raises(SourceError) as err:
        git_mod.GitSource(f"https://{SECRET}@github.com/o/r.git").build()
    assert err.value.__suppress_context__ and err.value.__cause__ is None


# --- final review: credentials in web/CKAN/Socrata inputs, @-in-path URLs ---

TOKEN = "TOK123secret"


@pytest.mark.parametrize("raw, expected", [
    (f"ckan:https://u:{TOKEN}@portal/dataset/x", "ckan:https://portal/dataset/x"),
    (f"socrata:https://u:{TOKEN}@data.x.gov/d/abcd-1234", "socrata:https://data.x.gov/d/abcd-1234"),
    (f"socrata:u:{TOKEN}@data.x.gov/abcd-1234", "socrata:data.x.gov/abcd-1234"),
    (f"  https://u:{TOKEN}@host/x.git", "  https://host/x.git"),
    (f"https://user:SEC/RET{TOKEN}@github.com/o/r.git", "https://github.com/o/r.git"),
    ("https://unpkg.com/pkg@1.0/docs", "https://unpkg.com/pkg@1.0/docs"),
    ("https://host:8080/pkg@1.0", "https://host:8080/pkg@1.0"),
    ("git@github.com:o/r.git", "git@github.com:o/r.git"),
    ("schema:C:\\data\\x.json", "schema:C:\\data\\x.json"),
    ("bq:my-project", "bq:my-project"),
])
def test_redact_url_handles_prefixes_and_leaves_plain_urls(raw, expected):
    assert git_mod.redact_url(raw) == expected


def test_git_resource_base_keeps_at_sign_in_path():
    src = git_mod.GitSource("https://example.org/o/r@v2.git")
    assert src._web_resource_base("https://example.org/o/r@v2.git") == "https://example.org/o/r@v2"


def _no_network(*args, **kwargs):
    raise AssertionError("must reject credentials before any request")


@pytest.mark.parametrize("make", [
    lambda: type("W", (WebDocsSource,), {"_fetch": _no_network})(
        f"https://oauth2:{TOKEN}@gitlab.corp/group/proj"),
    lambda: type("C", (CkanSource,), {"_api": _no_network})(
        f"ckan:https://u:{TOKEN}@portal/dataset/x"),
    lambda: type("S", (SocrataSource,), {"_get": _no_network})(
        f"socrata:https://u:{TOKEN}@data.x.gov/d/abcd-1234"),
    lambda: type("S2", (SocrataSource,), {"_get": _no_network})(
        f"socrata:u:{TOKEN}@data.x.gov/abcd-1234"),
])
def test_http_adapters_reject_embedded_credentials(make):
    with pytest.raises(SourceError) as err:
        make().build()
    assert TOKEN not in str(err.value)
    assert "credentials" in str(err.value)


@pytest.mark.parametrize("source", [
    f"https://oauth2:{TOKEN}@gitlab.corp/group/proj",
    f"ckan:https://u:{TOKEN}@portal/dataset/x",
    f"socrata:https://u:{TOKEN}@data.x.gov/d/abcd-1234",
])
def test_cli_and_mcp_never_echo_tokens(source, capsys):
    from okfgen.cli import main
    assert main(["generate", source]) == 2
    captured = capsys.readouterr()
    assert TOKEN not in captured.err and TOKEN not in captured.out
    assert TOKEN not in generate_bundle(source)


# --- final review: remaining PyYAML error types, lone surrogates ------------

@needs_pyyaml
def test_tag_constructor_errors_become_frontmatter_errors(tmp_path):
    with pytest.raises(yamlfm.FrontmatterError):
        yamlfm.parse("x: !!bool abc")
    _write(tmp_path / "index.md", "---\nokf_version: !!timestamp x\n---\n# Index\n")
    _write(tmp_path / "c.md", "---\ntype: Thing\n---\nbody\n")
    assert validate_bundle(str(tmp_path)).conformant


def test_lone_surrogates_do_not_crash_the_pipeline(tmp_path):
    from okfgen.cli import main
    schema = tmp_path / "s.json"
    # json.loads turns "\ud800" into a lone surrogate, which UTF-8 cannot encode.
    schema.write_text(
        '{"project":"p","title":"T \\ud800","description":"bad \\ud800 x","datasets":'
        '[{"id":"s","description":"d \\udfff","tables":[{"name":"t","description":"x \\ud800",'
        '"columns":[{"name":"id","type":"STRING","description":"c \\ud800"}]}]}]}',
        encoding="utf-8")
    out = tmp_path / "b"
    assert main(["generate", f"schema:{schema}", "-o", str(out)]) == 0
    assert main(["enrich", str(out)]) == 0
    assert main(["visualize", str(out)]) == 0
    assert main(["skill", str(out), "-o", str(tmp_path / "sk")]) == 0


# --- confirmation review: odd input forms, IPv6, MCP output encoding ---------

def test_detect_failure_does_not_echo_credentials():
    from okfgen.detect import build_source
    with pytest.raises(SourceError) as err:
        build_source(f"HTTPS://u:{TOKEN}@host/x")  # uppercase scheme: no adapter matches
    assert TOKEN not in str(err.value)


def test_prefixes_are_case_insensitive_for_credentials():
    from okfgen.sources.base import has_credentials
    assert has_credentials(f"SOCRATA:u:{TOKEN}@host/abcd-1234")
    assert has_credentials(f"Ckan:u:{TOKEN}@host/dataset/x")
    src = type("S", (SocrataSource,), {"_get": _no_network})(f"SOCRATA:u:{TOKEN}@host/abcd-1234")
    with pytest.raises(SourceError) as err:
        src.build()
    assert TOKEN not in str(err.value)


@pytest.mark.parametrize("url", ["https://[::1]/pkg@1.0", "https://[2001:db8::1]/a?e=x@y"])
def test_ipv6_urls_with_at_sign_in_path_are_untouched(url):
    assert git_mod.redact_url(url) == url


def test_ipv6_userinfo_is_still_redacted():
    assert git_mod.redact_url(f"https://u:{TOKEN}@[::1]/x") == "https://[::1]/x"


def test_mcp_results_are_always_utf8_encodable(tmp_path):
    schema = tmp_path / "s.json"
    schema.write_text('{"project":"p","title":"T \\ud800","datasets":[{"id":"s \\ud800",'
                      '"tables":[{"name":"t","columns":[{"name":"id","type":"STRING"}]}]}]}',
                      encoding="utf-8")
    for result in (generate_bundle(f"schema:{schema}", out_dir=str(tmp_path / "b")),
                   make_skill(f"schema:{schema}", out_dir=str(tmp_path / "sk"))):
        result.encode("utf-8")  # must not raise


# --- Batch B, phase 1: query-string tokens, bare credentials, skill retry ----

from okfgen.sources.base import has_credentials, redact_url, scrub_secrets  # noqa: E402

BARE = f"u:{TOKEN}@host/abcd-1234"


@pytest.mark.parametrize("raw, expected", [
    ("https://host/o/r.git?token=abcd1234&x=1", "https://host/o/r.git?token=***&x=1"),
    ("https://h/x?access_token=zz99zz&API_KEY=k1k2k3", "https://h/x?access_token=***&API_KEY=***"),
    ("https://h/x?page=2&sort=name", "https://h/x?page=2&sort=name"),
])
def test_redact_url_masks_secret_query_values(raw, expected):
    assert redact_url(raw) == expected


def test_bare_userinfo_is_detected_without_false_positives():
    assert has_credentials(BARE)
    for plain in ["C:\\Users\\me\\repo", "git@github.com:o/r.git", "schema:./a@b.json",
                  "bq:my-project", "./docs/readme.md"]:
        assert not has_credentials(plain), plain


@pytest.mark.parametrize("kind", ["web", "socrata", "ckan", "git", "local", "schema"])
def test_forced_type_never_echoes_bare_credentials(kind, monkeypatch, capsys):
    from okfgen.cli import main
    monkeypatch.setattr(git_mod.shutil, "which", lambda _: "git")
    monkeypatch.setattr(git_mod.subprocess, "run",
                        _fake_clone(128, f"fatal: '{BARE}' does not appear to be a repo"))
    assert main(["generate", BARE, "-t", kind]) == 2
    captured = capsys.readouterr()
    assert TOKEN not in captured.err and TOKEN not in captured.out
    assert TOKEN not in generate_bundle(BARE, source_type=kind)


def test_scrub_secrets_removes_query_and_userinfo_values():
    src = f"https://u:{TOKEN}@h/x?token=qq11qq22"
    text = f"boom {src} and again {TOKEN} and qq11qq22"
    cleaned = scrub_secrets(text, src)
    assert TOKEN not in cleaned and "qq11qq22" not in cleaned


def test_webdocs_stores_masked_urls_but_fetches_the_original():
    seen = []

    class _W(WebDocsSource):
        def _fetch(self, url):
            seen.append(url)
            return "<title>Docs</title><p>Hi.</p>", url

    bundle = _W("https://docs.example.com/?token=abcd1234").build()
    assert seen == ["https://docs.example.com/?token=abcd1234"]
    assert "abcd1234" not in bundle.source
    assert all("abcd1234" not in c.render() for c in bundle.concepts)


def test_failed_skill_run_does_not_block_retry(tmp_path):
    from okfgen.skill import build_skill
    out = tmp_path / "skill"
    with pytest.raises(SourceError):
        build_skill(f"schema:{tmp_path / 'missing.json'}", str(out))
    schema = tmp_path / "s.json"
    schema.write_text(SCHEMA, encoding="utf-8")
    assert build_skill(f"schema:{schema}", str(out)).concept_count >= 1


# --- re-review: log leak, public query params, prefixed `@` paths -------------

def test_crawl_log_and_errors_mask_query_tokens():
    class _W(WebDocsSource):
        def _fetch(self, url):
            return "<title>D</title>", url
    bundle = _W("https://d.org/docs?token=SECRET123").build()
    assert all("SECRET123" not in e.text for e in bundle.log_entries)

    class _Empty(WebDocsSource):
        def _fetch(self, url):
            return None
    with pytest.raises(SourceError) as err:
        _Empty("https://d.org/docs?token=SECRET123").build()
    assert "SECRET123" not in str(err.value)


@pytest.mark.parametrize("url", ["https://d.org/x?key=installation", "https://d.org/x?auth=oauth",
                                 "https://d.org/x?sig=v2&page=1"])
def test_ambiguous_params_with_ordinary_values_are_kept(url):
    assert redact_url(url) == url


def test_ambiguous_params_with_secret_looking_values_are_masked():
    assert redact_url("https://d.org/x?key=AIzaSyA1b2C3d4E5f6G7h8") == "https://d.org/x?key=***"


@pytest.mark.parametrize("raw", ["schema:data@v2.sql", "bq:proj@x", "firebase:app@prod"])
def test_known_prefixes_are_not_mistaken_for_credentials(raw):
    assert not has_credentials(raw) and redact_url(raw) == raw


@pytest.mark.parametrize("param", ["$$app_token", "app_token", "X-Amz-Signature",
                                   "X-Amz-Security-Token"])
def test_service_specific_secret_params_are_masked(param):
    assert redact_url(f"https://d.org/x?{param}=abc&page=2") == f"https://d.org/x?{param}=***&page=2"
