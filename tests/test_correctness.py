"""Batch B correctness fixes: crawler redirects and bad links, Socrata IDs,
CKAN query encoding, the SQL DDL parser, and manifest parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from okfgen.sources import ckan as ckan_mod
from okfgen.sources.ckan import CkanSource
from okfgen.sources.schema import SchemaSource
from okfgen.sources.scan import scan_directory
from okfgen.sources.socrata import SocrataSource
from okfgen.sources.webdocs import WebDocsSource


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- crawler: redirects and malformed links ----------------------------------

class _Site(WebDocsSource):
    """URL -> (html, final URL after redirects)."""

    pages = {
        "https://d.example/docs": ("<title>Docs</title><a href='intro'>i</a>"
                                   "<a href='/out'>o</a><a href='http://['>bad</a>",
                                   "https://d.example/docs/"),
        "https://d.example/docs/intro": ("<title>Intro</title>", "https://d.example/docs/intro"),
        "https://d.example/out": ("<title>Evil</title>", "https://evil.example/x"),
    }

    def _fetch(self, url):
        return self.pages.get(url)


def test_crawl_resolves_links_against_the_redirected_url():
    bundle = _Site("https://d.example/docs").build()
    titles = {c.title for c in bundle.concepts}
    assert "Intro" in titles  # "intro" resolved against /docs/, not /
    assert {c.resource for c in bundle.concepts if c.title == "Docs"} == {"https://d.example/docs/"}


def test_crawl_skips_pages_redirected_to_another_host():
    bundle = _Site("https://d.example/docs").build()
    assert "Evil" not in {c.title for c in bundle.concepts}


def test_malformed_link_does_not_abort_the_crawl():
    links = WebDocsSource("https://d.example/")._same_host_links(
        "https://d.example/", ["http://[", "/ok"], "d.example")
    assert links == ["https://d.example/ok"]


# --- Socrata dataset ids -------------------------------------------------------

class _Soc(SocrataSource):
    def _get(self, url):
        raise AssertionError("no network in tests")


@pytest.mark.parametrize("inp, expected", [
    ("socrata:https://data.x.gov/Transport/traffic-data/abcd-1234", "abcd-1234"),
    ("socrata:https://data.x.gov/d/abcd-1234.json", "abcd-1234"),
    ("socrata:https://data.x.gov/resource/wxyz-9876?$limit=5", "wxyz-9876"),
    ("socrata:data.x.gov/street-tree-data/abcd-1234", "abcd-1234"),
])
def test_socrata_id_matches_whole_path_segments(inp, expected):
    assert _Soc(inp)._parse_input() == ("data.x.gov", expected)


def test_socrata_dataset_option_takes_priority():
    src = _Soc("socrata:https://data.x.gov/d/abcd-1234", options={"dataset": "wxyz-9876"})
    assert src._parse_input() == ("data.x.gov", "wxyz-9876")


# --- CKAN query encoding -------------------------------------------------------

def test_ckan_api_url_encodes_parameters(monkeypatch):
    seen = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, *a):
            return b'{"success": true, "result": {}}'

    def fake_urlopen(req, timeout=None):
        seen.append(req.full_url)
        return _Resp()

    monkeypatch.setattr(ckan_mod, "urlopen", fake_urlopen)
    src = CkanSource("ckan:https://portal/dataset/x")
    src._base = "https://portal"
    src._api("package_show", id="a&x=1 b")
    assert seen == ["https://portal/api/3/action/package_show?id=a%26x%3D1+b"]


# --- SQL DDL parser ---------------------------------------------------------------

def test_sql_parser_handles_real_world_ddl(tmp_path):
    sql = tmp_path / "shop.sql"
    sql.write_text(
        "-- orders live in sales\n"
        "CREATE TABLE IF NOT EXISTS `sales`.`orders` (\n"
        "  `id` INT NOT NULL,\n"
        "  amount DECIMAL(10, 2) DEFAULT 0,\n"
        "  note VARCHAR(255) /* free text, may hold (parens) */,\n"
        "  PRIMARY KEY (id)\n"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8;\n"
        "CREATE TABLE b (x TEXT);\n",
        encoding="utf-8")
    data = SchemaSource(str(sql))._parse_sql(sql.read_text(encoding="utf-8"), "shop")
    tables = {(d["id"], t["name"]): t for d in data["datasets"] for t in d["tables"]}
    assert set(tables) == {("sales", "orders"), ("shop", "b")}
    cols = {c["name"]: c["type"] for c in tables[("sales", "orders")]["columns"]}
    assert cols == {"id": "INT", "amount": "DECIMAL(10, 2)", "note": "VARCHAR(255)"}
    assert tables[("shop", "b")]["columns"] == [{"name": "x", "type": "TEXT", "mode": ""}]


# --- manifests ------------------------------------------------------------------

def _deps_body(root: Path) -> str:
    bundle = scan_directory(root, title="x", source_label="x")
    return next((c.body for c in bundle.concepts if c.path == "dependencies.md"), "")


def test_pyproject_lists_only_declared_dependencies(tmp_path):
    _write(tmp_path / "pyproject.toml", (
        '[project]\nname = "demo"\nreadme = "README.md"\nlicense = { text = "Apache-2.0" }\n'
        'keywords = ["okf", "graphs"]\n'
        'dependencies = [\n  "requests>=2",\n  "PyYAML ; python_version >= \'3.9\'",\n]\n\n'
        '[project.optional-dependencies]\ndev = ["pytest>=7", "build"]\n\n'
        '[tool.poetry.dependencies]\npython = "^3.9"\nhttpx = "^0.27"\n'
    ))
    deps = _deps_body(tmp_path)
    for name in ("requests", "PyYAML", "pytest", "build", "httpx"):
        assert f"`{name}`" in deps
    for noise in ("README.md", "Apache-2.0", "okf", "graphs", "demo", "python"):
        assert f"`{noise}`" not in deps


@pytest.mark.parametrize("content", ["[]", '{"dependencies": ["a", "b"]}', '"just a string"'])
def test_package_json_of_unexpected_shape_is_ignored(tmp_path, content):
    _write(tmp_path / "package.json", content)
    assert "package.json" not in _deps_body(tmp_path)


# --- enrich: idempotent backlinks, better singularization --------------------

from okfgen.enrich import _singular, enrich_bundle  # noqa: E402
from okfgen.model import write_bundle  # noqa: E402

SCHOOL = (
    '{"project":"school","datasets":[{"id":"edu","tables":['
    '{"name":"courses","columns":[{"name":"course_id","type":"STRING"}]},'
    '{"name":"students","columns":[{"name":"student_id","type":"STRING"}]},'
    '{"name":"enrollments","columns":[{"name":"enrollment_id","type":"STRING"},'
    '{"name":"course_id","type":"STRING"},{"name":"student_id","type":"STRING"}]}]}]}'
)


@pytest.mark.parametrize("plural, singular", [
    ("courses", "course"), ("houses", "house"), ("databases", "database"),
    ("categories", "category"), ("boxes", "box"), ("classes", "class"),
    ("addresses", "address"), ("matches", "match"), ("orders", "order"),
    ("status", "status"), ("analysis", "analysis"), ("glass", "glass"),
])
def test_singular(plural, singular):
    assert _singular(plural) == singular


def _school_bundle(tmp_path) -> Path:
    schema = tmp_path / "school.json"
    schema.write_text(SCHOOL, encoding="utf-8")
    bundle = SchemaSource(f"schema:{schema}").build()
    out = tmp_path / "bundle"
    write_bundle(bundle, out)
    return out


def test_enrich_infers_join_to_courses(tmp_path):
    out = _school_bundle(tmp_path)
    enrich_bundle(str(out))
    enrollments = (out / "tables" / "edu-enrollments.md").read_text(encoding="utf-8")
    assert "`course_id` → [edu.courses]" in enrollments
    assert "`student_id` → [edu.students]" in enrollments


def test_enrich_is_idempotent(tmp_path):
    out = _school_bundle(tmp_path)

    def snapshot():
        return {p.relative_to(out).as_posix(): p.read_text(encoding="utf-8")
                for p in out.rglob("*.md") if p.name != "log.md"}

    enrich_bundle(str(out))
    first = snapshot()
    assert "# Related" in first["tables/edu-courses.md"]  # referenced by enrollments
    enrich_bundle(str(out))
    assert snapshot() == first


# --- shared markdown table helper ---------------------------------------------

from okfgen.model import md_cell, md_table  # noqa: E402


def test_md_cell_escapes_pipes_collapses_newlines_and_truncates():
    assert md_cell("a|b\r\nc\nd") == "a\\|b c d"
    assert md_cell("abcdef", max_len=3) == "abc"
    assert md_cell(None) == "None" and md_cell(42) == "42"


def test_md_table_shape():
    assert md_table(["A", "B|C"], [(1, "x\ny"), ("long value", 2)], max_cell=4) == [
        "| A | B\\|C |",
        "|---|---|",
        "| 1 | x y |",
        "| long | 2 |",
    ]


def test_multiline_descriptions_no_longer_break_schema_tables(tmp_path):
    schema = tmp_path / "s.json"
    schema.write_text('{"project":"p","datasets":[{"id":"s","tables":[{"name":"t","columns":'
                      '[{"name":"id","type":"STRING","description":"line one\\nline | two"}]}]}]}',
                      encoding="utf-8")
    table = next(c for c in SchemaSource(f"schema:{schema}").build().concepts
                 if c.path.startswith("tables/"))
    assert "| `id` | STRING |  | line one line \\| two |" in table.body


def test_sql_parser_is_quote_aware_and_keeps_following_tables(tmp_path):
    sql = (
        "CREATE TABLE a (\n  x VARCHAR(10) DEFAULT '--',\n  y TEXT DEFAULT 'it\\'s, fine',\n"
        '  "driver\'s name" TEXT,\n  `index` INT,\n  index2 INT,\n  KEY idx_x (x)\n)\nGO\n'
        "CREATE TABLE b (z INT);\n"
    )
    data = SchemaSource("x.sql")._parse_sql(sql, "db")
    tables = {t["name"]: [c["name"] for c in t["columns"]] for d in data["datasets"] for t in d["tables"]}
    assert tables == {"a": ["x", "y", "driver's name", "index", "index2"], "b": ["z"]}


def test_sql_unquoted_index_column_is_kept():
    data = SchemaSource("x.sql")._parse_sql("CREATE TABLE t (index INT, INDEX ix (index));", "db")
    assert [c["name"] for c in data["datasets"][0]["tables"][0]["columns"]] == ["index"]


def test_socrata_dataset_option_may_be_a_full_url():
    src = _Soc("socrata:data.x.gov", options={"dataset": "https://data.x.gov/d/abcd-1234"})
    assert src._parse_input() == ("data.x.gov", "abcd-1234")


def _sql_columns(sql):
    data = SchemaSource("x.sql")._parse_sql(sql, "db")
    return {t["name"]: [c["name"] for c in t["columns"]] for d in data["datasets"] for t in d["tables"]}


def test_sql_mysqldump_index_definitions_are_not_columns():
    sql = ("CREATE TABLE `u` (\n  `id` int NOT NULL,\n  `d` date,\n  PRIMARY KEY (`id`),\n"
           "  KEY `idx` (`id`),\n  INDEX `i2` (`d`),\n  KEY date (`d`),\n"
           "  KEY k USING BTREE (`id`),\n  INDEX ix NONCLUSTERED (`d`)\n) ENGINE=InnoDB;")
    assert _sql_columns(sql) == {"u": ["id", "d"]}


def test_sql_columns_named_key_or_index_with_any_type_are_kept():
    sql = ("CREATE TABLE t (key nvarchar(50), index NUMBER(10), key2 int, "
           "`key` enum('a','b'));")
    assert _sql_columns(sql) == {"t": ["key", "index", "key2", "key"]}


def test_sql_literal_backslash_before_closing_quote():
    sql = "CREATE TABLE a (p varchar(5) DEFAULT '\\', q int); CREATE TABLE b (z int);"
    assert _sql_columns(sql) == {"a": ["p", "q"], "b": ["z"]}


@pytest.mark.parametrize("sql, expected", [
    ("CREATE TABLE a (p varchar(5) DEFAULT '\\', q int); CREATE TABLE b (z int DEFAULT '0');",
     {"a": ["p", "q"], "b": ["z"]}),
    ("CREATE TABLE a (p text DEFAULT 'C:\\', r text DEFAULT 'D:\\', q int);",
     {"a": ["p", "r", "q"]}),
    ("CREATE TABLE a (p text DEFAULT 'say \\'a\\', b', q int DEFAULT 'x');",
     {"a": ["p", "q"]}),
])
def test_sql_backslash_convention_is_detected_per_file(sql, expected):
    assert _sql_columns(sql) == expected
