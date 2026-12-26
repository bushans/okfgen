"""End-to-end tests for the `okfgen` CLI, driven through `main()` (offline)."""

from __future__ import annotations

from pathlib import Path

import pytest

from okfgen import __version__
from okfgen.cli import main

SCHEMA = (
    '{"project":"acme","title":"Acme Sales","datasets":[{"id":"sales","tables":['
    '{"name":"customers","columns":[{"name":"customer_id","type":"STRING"}]},'
    '{"name":"orders","columns":[{"name":"order_id","type":"STRING"},'
    '{"name":"customer_id","type":"STRING"}]}]}]}'
)


@pytest.fixture
def schema_src(tmp_path) -> str:
    path = tmp_path / "acme.schema.json"
    path.write_text(SCHEMA, encoding="utf-8")
    return f"schema:{path}"


@pytest.fixture
def bundle(tmp_path, schema_src) -> Path:
    out = tmp_path / "acme-okf"
    assert main(["generate", schema_src, "-o", str(out)]) == 0
    return out


def test_generate_writes_conformant_bundle_and_prints_path(tmp_path, schema_src, capsys):
    out = tmp_path / "out"
    assert main(["generate", schema_src, "-o", str(out)]) == 0
    assert capsys.readouterr().out.strip() == str(out)
    assert (out / "index.md").exists() and (out / "tables").is_dir()


def test_generate_no_validate_flag(tmp_path, schema_src):
    assert main(["generate", schema_src, "-o", str(tmp_path / "o"), "--no-validate"]) == 0


def test_generate_refuses_nonempty_dir_without_overwrite(bundle, schema_src, capsys):
    assert main(["generate", schema_src, "-o", str(bundle)]) == 2
    assert "not empty" in capsys.readouterr().err
    assert main(["generate", schema_src, "-o", str(bundle), "--overwrite"]) == 0


def test_generate_reports_unknown_source(capsys):
    assert main(["generate", "definitely-not-a-source-xyz"]) == 2
    assert "error:" in capsys.readouterr().err


def test_generate_reports_build_failure(tmp_path, capsys):
    assert main(["generate", f"schema:{tmp_path / 'missing.json'}"]) == 2
    assert "error:" in capsys.readouterr().err


def test_enrich_in_place_and_missing_bundle(bundle, tmp_path, capsys):
    assert main(["enrich", str(bundle)]) == 0
    assert "join(s)" in capsys.readouterr().err
    assert main(["enrich", str(tmp_path / "nope")]) == 2


def test_enrich_to_new_dir(bundle, tmp_path):
    out = tmp_path / "enriched"
    assert main(["enrich", str(bundle), "-o", str(out)]) == 0
    assert (out / "index.md").exists()


def test_visualize_default_and_missing(bundle, tmp_path):
    assert main(["visualize", str(bundle)]) == 0
    assert (bundle / "graph.html").exists()
    assert main(["visualize", str(tmp_path / "nope")]) == 2


def test_search_hits_misses_and_export(bundle, tmp_path, capsys):
    assert main(["search", str(bundle), "orders"]) == 0
    assert "orders" in capsys.readouterr().out
    assert main(["search", str(bundle), "zzzqqq"]) == 1
    export = tmp_path / "index.json"
    assert main(["search", str(bundle), "--export", str(export)]) == 0
    assert export.exists()
    assert main(["search", str(bundle)]) == 2  # neither terms nor --export


def test_ask_prints_answer(bundle, capsys):
    assert main(["ask", str(bundle), "how", "do", "orders", "join", "customers?"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Q: how do orders join customers?") and "Citations:" in out


def test_skill_from_source_and_refusal(tmp_path, schema_src, capsys):
    out = tmp_path / "acme-skill"
    assert main(["skill", schema_src, "-o", str(out)]) == 0
    assert (out / "SKILL.md").exists()
    assert main(["skill", schema_src, "-o", str(out)]) == 2  # not empty
    assert main(["skill", schema_src, "-o", str(out), "--overwrite", "--name", "acme"]) == 0
    assert "name: acme" in (out / "SKILL.md").read_text(encoding="utf-8")


def test_validate_pass_strict_and_fail(bundle, tmp_path):
    assert main(["validate", str(bundle), "-q"]) == 0
    assert main(["validate", str(bundle), "--strict"]) == 1  # schema tables lack resource
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "c.md").write_text("no frontmatter here", encoding="utf-8")
    assert main(["validate", str(bad)]) == 1


def test_no_command_prints_help_and_version(capsys):
    assert main([]) == 1
    assert "usage" in capsys.readouterr().err.lower()
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out
