"""Enrichment agent (pass 2).

Producers draft concepts (pass 1). This agent enriches a drafted bundle the way
the OKF blog's reference agent does — deterministically inferring **join paths**
between tables from foreign-key naming, wiring **backlinks** so the graph is
navigable both ways, and (optionally, with `--llm`) rewriting descriptions from
authoritative context. Everything it adds is a plain markdown link or section,
so the output stays conformant and diffable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import yamlfm
from .consumer import _LINK_RE, LoadedBundle, LoadedConcept, _resolve_link, load_bundle
from .model import utcnow_iso

_JOINS_HEADING = "# Joins"
_RELATED_HEADING = "# Related"

# Concept types we treat as join-able relations.
_TABLE_TYPES = ("table", "dataset", "collection")

_COL_RE = re.compile(r"^\s*\|\s*`?([A-Za-z_][A-Za-z0-9_]*)`?\s*\|")


@dataclass
class EnrichReport:
    joins_added: int = 0
    backlinks_added: int = 0
    descriptions_rewritten: int = 0
    concepts_changed: int = 0
    notes: List[str] = field(default_factory=list)


def _is_tableish(c: LoadedConcept) -> bool:
    t = c.type.lower()
    return any(k in t for k in _TABLE_TYPES)


def _singular(name: str) -> str:
    if name.endswith("ies") and len(name) > 3:
        return name[:-3] + "y"  # categories -> category
    if name.endswith(("sses", "xes", "ches", "shes")):
        return name[:-2]  # classes -> class, boxes -> box (but courses -> course)
    if name.endswith("s") and not name.endswith(("ss", "us", "is")):
        return name[:-1]  # orders -> order; status, analysis stay as-is
    return name


def _base_name(title: str) -> str:
    """`sales.orders` -> `orders`; used to match FK targets by table name."""
    base = title.split(".")[-1].strip().lower()
    return re.sub(r"[^a-z0-9_]", "", base)


def _columns(body: str) -> List[str]:
    cols: List[str] = []
    in_schema = False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            in_schema = stripped.lower().startswith("# schema")
            continue
        if not in_schema:
            continue
        m = _COL_RE.match(line)
        if m:
            name = m.group(1).lower()
            if name in ("column", "field"):  # header row
                continue
            cols.append(name)
    return cols


def _build_table_index(bundle: LoadedBundle) -> Dict[str, LoadedConcept]:
    """Map singular table base-names -> concept, for FK resolution."""
    idx: Dict[str, LoadedConcept] = {}
    for c in bundle.concepts:
        if not _is_tableish(c):
            continue
        base = _base_name(c.title)
        if not base:
            continue
        idx.setdefault(_singular(base), c)
        idx.setdefault(base, c)
    return idx


def _infer_joins(concept: LoadedConcept, table_index: Dict[str, LoadedConcept]) -> List[Tuple[str, LoadedConcept]]:
    """Return (column, target_concept) join pairs inferred from FK naming."""
    joins: List[Tuple[str, LoadedConcept]] = []
    self_base = _singular(_base_name(concept.title))
    seen = set()
    for col in _columns(concept.body):
        if not col.endswith("_id") and col != "id":
            continue
        if col == "id":
            continue
        ref = _singular(col[:-3])  # drop `_id`
        if not ref or ref == self_base:
            continue
        target = table_index.get(ref)
        if target and target.path != concept.path and target.path not in seen:
            joins.append((col, target))
            seen.add(target.path)
    return joins


def _rel_link(from_path: str, to_path: str) -> str:
    """Bundle-absolute link (always valid from any depth)."""
    return f"/{to_path}"


def _strip_section(body: str, heading: str) -> str:
    """Remove a previously-generated section so enrichment is idempotent."""
    lines = body.splitlines()
    out: List[str] = []
    skipping = False
    for line in lines:
        if line.strip() == heading:
            skipping = True
            continue
        if skipping and line.startswith("# ") and line.strip() != heading:
            skipping = False
        if not skipping:
            out.append(line)
    return "\n".join(out).rstrip("\n")


def _authored_links(concept: LoadedConcept) -> List[str]:
    """Links the producer wrote. Ignores this agent's own `# Joins`/`# Related`
    sections from an earlier run, which would otherwise count as authored and
    suppress the backlinks on a second run."""
    body = _strip_section(_strip_section(concept.body, _JOINS_HEADING), _RELATED_HEADING)
    links: List[str] = []
    for _label, target in _LINK_RE.findall(body):
        resolved = _resolve_link(concept.path, target)
        if resolved and resolved not in links:
            links.append(resolved)
    return links


Joins = Dict[str, List[Tuple[str, LoadedConcept]]]


def enrich_bundle(
    bundle_dir: str,
    out_dir: Optional[str] = None,
    use_llm: bool = False,
    doc_context: str = "",
) -> EnrichReport:
    bundle = load_bundle(bundle_dir)
    report = EnrichReport()
    table_index = _build_table_index(bundle)
    inferred = _infer_all_joins(bundle, table_index)
    links, backlinks = _link_graph(bundle, inferred)

    out_root = Path(out_dir) if out_dir else bundle.directory
    if out_dir and Path(out_dir).resolve() != bundle.directory.resolve():
        _copy_tree(bundle.directory, Path(out_dir))

    for c in bundle.concepts:
        incoming = [p for p in backlinks.get(c.path, []) if p not in links[c.path]]
        rewritten = _enrich_concept(c, bundle, inferred.get(c.path, []), incoming,
                                    report, use_llm, doc_context)
        if rewritten is not None:
            report.concepts_changed += 1
            dest = out_root / c.path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(rewritten, encoding="utf-8",
                            errors="replace")  # lone surrogates from source text

    _append_log(out_root, report)
    report.notes.append(f"table concepts indexed: {len(table_index)}")
    return report


def _infer_all_joins(bundle: LoadedBundle, table_index: Dict[str, LoadedConcept]) -> Joins:
    """Pass 2a: foreign-key join paths for every table-like concept."""
    inferred: Joins = {}
    for c in bundle.concepts:
        joins = _infer_joins(c, table_index) if _is_tableish(c) else []
        if joins:
            inferred[c.path] = joins
    return inferred


def _link_graph(bundle: LoadedBundle, inferred: Joins):
    """(outgoing links incl. inferred joins, incoming links) per concept path."""
    links: Dict[str, List[str]] = {c.path: _authored_links(c) for c in bundle.concepts}
    for path, joins in inferred.items():
        for _col, target in joins:
            if target.path not in links[path]:
                links[path].append(target.path)
    backlinks: Dict[str, List[str]] = {c.path: [] for c in bundle.concepts}
    for src, targets in links.items():
        for dst in targets:
            if dst in backlinks and src not in backlinks[dst]:
                backlinks[dst].append(src)
    return links, backlinks


def _enrich_concept(c: LoadedConcept, bundle: LoadedBundle,
                    joins: List[Tuple[str, LoadedConcept]], incoming: List[str],
                    report: EnrichReport, use_llm: bool, doc_context: str) -> Optional[str]:
    """The concept's rewritten document, or None when nothing changed."""
    body = _strip_section(_strip_section(c.body, _JOINS_HEADING), _RELATED_HEADING)
    fm = dict(c.frontmatter)
    changed = False

    if use_llm:
        from .llm import enrich_description
        new_desc = enrich_description(c.title, c.type, body, doc_context)
        if new_desc and new_desc != c.description:
            fm["description"] = new_desc
            report.descriptions_rewritten += 1
            changed = True

    if joins:
        lines = [_JOINS_HEADING, ""] + [
            f"- `{col}` → [{target.title}]({_rel_link(c.path, target.path)})"
            for col, target in joins]
        body = body.rstrip("\n") + "\n\n" + "\n".join(lines)
        report.joins_added += len(joins)
        changed = True

    if incoming:  # backlinks: incoming links not already outgoing
        lines = [_RELATED_HEADING, "", "Referenced by:"] + [
            f"- [{src.title}]({_rel_link(c.path, src.path)})"
            for src in (bundle.get(p) for p in sorted(incoming)) if src]
        body = body.rstrip("\n") + "\n\n" + "\n".join(lines)
        report.backlinks_added += len(incoming)
        changed = True

    return yamlfm.dump_document(fm, body) if changed else None


def _copy_tree(src: Path, dst: Path) -> None:
    import shutil
    if dst.exists() and any(dst.iterdir()):
        raise FileExistsError(f"Output directory {dst} is not empty.")
    shutil.copytree(src, dst, dirs_exist_ok=True)


def _append_log(root: Path, report: EnrichReport) -> None:
    log_path = root / "log.md"
    date = utcnow_iso()[:10]
    entry = (
        f"- **Enriched** okfgen pass 2: {report.joins_added} join(s), "
        f"{report.backlinks_added} backlink(s) added across "
        f"{report.concepts_changed} concept(s)."
    )
    if log_path.exists():
        text = log_path.read_text(encoding="utf-8").rstrip("\n")
        if f"## {date}" in text:
            text = text.replace(f"## {date}\n", f"## {date}\n\n{entry}\n", 1)
        else:
            text = text.replace("# Log\n", f"# Log\n\n## {date}\n\n{entry}\n", 1)
        log_path.write_text(text + "\n", encoding="utf-8")
    else:
        log_path.write_text(f"# Log\n\n## {date}\n\n{entry}\n", encoding="utf-8")
