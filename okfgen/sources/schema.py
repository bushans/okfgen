"""Database schema source (offline).

A cloud-free "your database" producer: reads a schema description from a JSON
file (or a simple SQL `CREATE TABLE` DDL file) and mints dataset + table
concepts identical in shape to the BigQuery source — so join-path enrichment and
the visualizer work the same way, no credentials required.

Selected via `schema:PATH` or `--type schema` with a file path.

JSON shape:
    {
      "project": "acme",
      "title": "Acme Sales",
      "description": "...",
      "console_url": "https://...",           # optional
      "datasets": [
        {"id": "sales", "description": "...",
         "tables": [
            {"name": "orders", "description": "...", "num_rows": 12000,
             "columns": [
                {"name": "order_id", "type": "STRING", "mode": "REQUIRED",
                 "description": "..."}
             ]}
         ]}
      ]
    }
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Optional

from ..model import (Bundle, Concept, LogEntry, make_source, md_table, slugify, unique_paths,
                     utcnow_iso)
from .base import Source, SourceError

_PREFIX = "schema:"


def _strip_prefix(value: str) -> str:
    return value[len(_PREFIX):].strip() if value.lower().startswith(_PREFIX) else value.strip()


class SchemaSource(Source):
    kind = "schema"

    @classmethod
    def matches(cls, input_value: str) -> bool:
        v = input_value.strip()
        if v.lower().startswith(_PREFIX):
            return True
        # Auto-detect a .sql DDL file or a .json file that looks like a schema.
        p = Path(v)
        if p.suffix.lower() == ".sql" and p.is_file():
            return True
        if p.suffix.lower() == ".json" and p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                return isinstance(data, dict) and "datasets" in data
            except Exception:
                return False
        return False

    def build(self) -> Bundle:
        path = Path(_strip_prefix(self.input_value)).expanduser()
        if not path.is_file():
            raise SourceError(f"Schema file not found: {path}")
        if path.suffix.lower() == ".sql":
            data = self._parse_sql(path.read_text(encoding="utf-8"), path.stem)
        else:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise SourceError(f"Invalid schema JSON in {path}: {exc}") from exc
        return self._to_bundle(data)

    # --- builders -----------------------------------------------------------

    def _to_bundle(self, data: Dict) -> Bundle:
        project = data.get("project") or self.options.get("title") or "database"
        title = data.get("title") or f"Database: {project}"
        console = data.get("console_url", "")
        bundle = Bundle(
            title=title,
            description=data.get("description", f"Data catalog for `{project}`."),
            source=f"schema://{project}",
        )

        datasets = data.get("datasets") or []
        if not datasets:
            raise SourceError("Schema has no 'datasets'.")
        ds_ids = [ds.get("id") or "dataset" for ds in datasets]
        ds_paths = unique_paths("datasets", [slugify(d) for d in ds_ids])

        bundle.add(Concept(
            path="overview.md",
            type="Data Project",
            title=title,
            description=data.get("description", f"{len(datasets)} dataset(s) in `{project}`.")[:200],
            resource=console,
            tags=["database", "catalog"],
            sources=[make_source(console, id="database", title=title)] if console else [],
            body="# Schema\n\n" + "\n".join(
                f"- [{ds_id}](/{path})" for ds_id, path in zip(ds_ids, ds_paths)
            ),
        ))

        n_tables = 0
        tables_taken: List[str] = []
        for ds, ds_id, ds_path in zip(datasets, ds_ids, ds_paths):
            tables = ds.get("tables") or []
            t_paths = unique_paths(
                "tables", [f"{slugify(ds_id)}-{slugify(t.get('name') or 'table')}" for t in tables],
                taken=tables_taken)
            tables_taken = tables_taken + t_paths
            bundle.add(Concept(
                path=ds_path,
                type="Dataset",
                title=ds_id,
                description=(ds.get("description") or f"Dataset `{ds_id}`.")[:200],
                resource=ds.get("resource", ""),
                tags=["database", "dataset"],
                body="# Schema\n\n" + ("\n".join(
                    f"- [{t.get('name')}](/{path})" for t, path in zip(tables, t_paths)
                ) or "No tables."),
            ))
            for t, path in zip(tables, t_paths):
                bundle.add(self._table_concept(ds_id, t, path))
                n_tables += 1

        bundle.log_entries.append(LogEntry(
            date=utcnow_iso()[:10], action="Generated",
            text=f"Cataloged {n_tables} table(s) across {len(datasets)} dataset(s) from schema file.",
        ))
        return bundle

    def _table_concept(self, ds_id: str, table: Dict, path: str) -> Concept:
        name = table.get("name") or "table"
        cols = table.get("columns") or []
        rows = ["# Schema", ""] + md_table(
            ["Column", "Type", "Mode", "Description"],
            [(f"`{c.get('name', '')}`", c.get("type", ""), c.get("mode", ""),
              c.get("description", "")) for c in cols])
        body = "\n".join(rows)
        meta = []
        if table.get("num_rows") is not None:
            meta.append(f"- **Rows:** {table['num_rows']:,}")
        if table.get("type"):
            meta.append(f"- **Table type:** {table['type']}")
        if meta:
            body = "# Examples\n\n" + "\n".join(meta) + "\n\n" + body
        return Concept(
            path=path,
            type="Table",
            title=f"{ds_id}.{name}",
            description=(table.get("description") or f"Table `{ds_id}.{name}`.")[:200],
            resource=table.get("resource", ""),
            tags=["database", "table", ds_id],
            sources=[make_source(table["resource"], title=f"{ds_id}.{name}",
                                 last_modified=table.get("last_modified"))]
                    if table.get("resource") else [],
            body=body,
        )

    # --- minimal SQL DDL parsing -------------------------------------------

    def _parse_sql(self, sql: str, default_ds: str) -> Dict:
        """Parse `CREATE TABLE name (col type, ...) [table options];` statements.

        A valid file uses one quoting convention: MySQL backslash escapes
        (`'it\\'s'`) or literal backslashes (`'C:\\'`, standard SQL). Misreading
        it only ever loses columns, so parse both ways and keep the richer one."""
        results = [self._parse_sql_with(sql, default_ds, escapes) for escapes in (True, False)]
        datasets = max(results, key=_column_count)  # ties keep the MySQL reading
        if not datasets:
            raise SourceError("No CREATE TABLE statements found in SQL file.")
        return {"project": default_ds, "title": f"Database: {default_ds}",
                "datasets": list(datasets.values())}

    def _parse_sql_with(self, sql: str, default_ds: str, escapes: bool) -> Dict[str, Dict]:
        sql = _strip_sql_comments(sql, escapes)
        datasets: Dict[str, Dict] = {}
        pos = 0
        while True:
            m = _CREATE_TABLE_RE.search(sql, pos)
            if not m:
                break
            body, pos = _paren_body(sql, m.end() - 1, escapes)
            # Continue right after the body: table options (`ENGINE=...`), `;`
            # or a `GO` batch separator are simply skipped by the next search.
            ds_id, tbl = _table_name(m.group(1), default_ds)
            columns = [c for c in map(_column, self._split_columns(body, escapes)) if c]
            ds = datasets.setdefault(ds_id, {"id": ds_id, "tables": []})
            ds["tables"].append({"name": tbl, "columns": columns})
        return datasets

    def _split_columns(self, body: str, escapes: bool = True) -> List[str]:
        """Split a column list on top-level commas (outside quotes and parens)."""
        out, depth, start, i = [], 0, 0, 0
        while i < len(body):
            ch = body[i]
            if ch in _QUOTES:
                i = _scan_quoted(body, i, escapes)
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                out.append(body[start:i])
                start = i + 1
            i += 1
        out.append(body[start:])
        return out


# --- SQL DDL helpers ---------------------------------------------------------

_QUOTES = "'\"`"
_CREATE_TABLE_RE = re.compile(
    r"create\s+table\s+(?:if\s+not\s+exists\s+)?([^\s(]+(?:\s*\.\s*[^\s(]+)*)\s*\(",
    re.IGNORECASE)
_CONSTRAINT_RE = re.compile(r"(?i)^(primary\s+key|foreign\s+key|constraint|unique|check"
                            r"|fulltext|spatial)\b")
# `KEY [name] [USING x | CLUSTERED] (cols)` defines an index. A column named
# key/index looks the same up to the "(", but then holds a size (`(255)`,
# `(max)`) or enum values (`('a','b')`) rather than column names.
_INDEX_DEF_RE = re.compile(
    r"(?i)^(?:key|index)\b\s*(?:`[^`]*`|\"[^\"]*\"|\[[^\]]*\]|\w+)?\s*"
    r"(?:using\s+\w+\s*|(?:non)?clustered\s*)?\(\s*(?P<args>.*)", re.DOTALL)
_SIZE_ARGS_RE = re.compile(r"(?i)^(?:\d|'|max\s*\))")
_COLUMN_RE = re.compile(r'^(`[^`]+`|"[^"]+"|\[[^\]]+\]|\S+)\s*(.*)$', re.DOTALL)
_TYPE_RE = re.compile(r"([A-Za-z_]\w*)\s*(\([^)]*\))?")


def _unquote_ident(name: str) -> str:
    return name.strip().strip('`"[]')


def _column_count(datasets: Dict[str, Dict]) -> int:
    return sum(len(t["columns"]) + 1 for d in datasets.values() for t in d["tables"])


def _scan_quoted(text: str, i: int, escapes: bool = True) -> int:
    """Index just past the quoted string or identifier that starts at text[i];
    handles doubled quotes (`'it''s'`) and, when `escapes`, MySQL backslash
    escapes. An unterminated string runs to the end of the text."""
    end = _scan_quoted_once(text, i, backslash_escapes=escapes and text[i] != "`")
    return len(text) if end is None else end


def _scan_quoted_once(text: str, i: int, backslash_escapes: bool) -> Optional[int]:
    quote, j = text[i], i + 1
    while j < len(text):
        ch = text[j]
        if ch == "\\" and backslash_escapes:
            j += 2
            continue
        if ch == quote:
            if j + 1 < len(text) and text[j + 1] == quote:
                j += 2
                continue
            return j + 1
        j += 1
    return None


def _strip_sql_comments(sql: str, escapes: bool = True) -> str:
    """Remove `-- ...` and `/* ... */` comments, leaving quoted text intact
    (so `DEFAULT '--'` is a value, not a comment)."""
    out, i = [], 0
    while i < len(sql):
        if sql[i] in _QUOTES:
            j = _scan_quoted(sql, i, escapes)
            out.append(sql[i:j])
            i = j
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = len(sql) if j == -1 else j
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = len(sql) if j == -1 else j + 2
            out.append(" ")
        else:
            out.append(sql[i])
            i += 1
    return "".join(out)


def _paren_body(text: str, open_idx: int, escapes: bool = True):
    """(inner text, index after the matching ")") for the "(" at open_idx,
    ignoring parentheses inside quotes."""
    depth, i = 0, open_idx
    while i < len(text):
        ch = text[i]
        if ch in _QUOTES:
            i = _scan_quoted(text, i, escapes)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1:i], i + 1
        i += 1
    return text[open_idx + 1:], len(text)


def _table_name(raw: str, default_ds: str):
    parts = [_unquote_ident(p) for p in raw.split(".") if p.strip()]
    return (parts[-2], parts[-1]) if len(parts) >= 2 else (default_ds, parts[0])


def _column(line: str):
    line = line.strip()
    if not line or _CONSTRAINT_RE.match(line):
        return None
    index_def = _INDEX_DEF_RE.match(line)
    if index_def and not _SIZE_ARGS_RE.match(index_def.group("args")):
        return None
    m = _COLUMN_RE.match(line)
    if not m:
        return None
    t = _TYPE_RE.match(m.group(2).strip())
    col_type = (t.group(1) + (t.group(2) or "")) if t else ""
    return {"name": _unquote_ident(m.group(1)), "type": col_type.upper(), "mode": ""}
