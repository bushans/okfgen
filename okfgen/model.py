"""Core OKF data model: Concept, Bundle, and the on-disk writer."""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

from . import OKF_VERSION, __version__
from . import yamlfm

RESERVED_FILENAMES = {"index.md", "log.md"}

# Text from sources can contain lone surrogates (e.g. "\ud800" in JSON), which
# UTF-8 cannot encode; replace them instead of crashing mid-write.
_ENCODE_ERRORS = "replace"

# Conventional body headings that carry meaning in OKF v0.2 (SPEC.md §4.2).
# `# Citations` is retained for legacy v0.1 bundles; v0.2 moves provenance to the
# `sources` frontmatter field.
CONVENTIONAL_HEADINGS = ("Schema", "Examples", "Computation", "Citations")

# Actor string for `generated.by`, per the OKF v0.2 actor convention (§7):
# `<producer>/<version>`.
PRODUCER = f"okfgen/{__version__}"


def _iso_utc(value) -> Optional[str]:
    """Normalize a date/datetime to an ISO 8601 datetime with an explicit UTC
    offset, as OKF v0.2 requires for every timestamp-valued key (§5)."""
    s = str(value).strip()
    if not s:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):  # date only -> midnight UTC
        return s + "T00:00:00Z"
    if re.search(r"([Zz]|[+-]\d{2}:?\d{2})$", s):  # already carries an offset
        return s[:-1] + "Z" if s.endswith("z") else s
    return s + "Z"  # datetime without an offset -> assume UTC


def make_source(resource: str, *, id=None, title=None, author=None,
                usage_count=None, last_modified=None) -> Dict[str, Any]:
    """Build an OKF v0.2 `sources` entry (§5.1), dropping empty signals.

    `resource` is required; `author`/`usage_count`/`last_modified` are the
    optional per-source credibility signals. `last_modified` is normalized to an
    ISO 8601 datetime with an explicit UTC offset.
    """
    if last_modified:
        last_modified = _iso_utc(last_modified)
    entry: Dict[str, Any] = {"resource": resource}
    for k, v in (("id", id), ("title", title), ("author", author),
                 ("usage_count", usage_count), ("last_modified", last_modified)):
        if v not in (None, ""):
            entry[k] = v
    return entry


def md_cell(value: Any, max_len: int = 0) -> str:
    """One markdown table cell: line breaks collapsed, pipes escaped,
    optionally truncated, so source text can never break the table."""
    text = str(value).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    text = text.replace("|", "\\|")
    return text[:max_len] if max_len else text


def md_table(headers: List[str], rows: Iterable[Iterable[Any]], max_cell: int = 0) -> List[str]:
    """Lines of a markdown table; every cell goes through md_cell()."""
    lines = ["| " + " | ".join(md_cell(h) for h in headers) + " |",
             "|" + "|".join("---" for _ in headers) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(md_cell(c, max_cell) for c in row) + " |")
    return lines


def utcnow_iso() -> str:
    # Honor a fixed timestamp so committed sample bundles are reproducible.
    override = __import__("os").environ.get("OKFGEN_TIMESTAMP")
    if override:
        return override
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def slugify(text: str, fallback: str = "concept") -> str:
    """Produce a filesystem- and URL-safe slug from arbitrary text."""
    text = (text or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = text.strip("-")
    return text or fallback


@dataclass
class Concept:
    """A single OKF concept document.

    `path` is bundle-relative (POSIX, e.g. "tables/customers.md"). `type` is the
    only required frontmatter field per the spec; everything else is recommended.
    """

    path: str
    type: str
    title: Optional[str] = None
    description: Optional[str] = None
    resource: Optional[str] = None
    tags: List[str] = field(default_factory=list)
    timestamp: Optional[str] = None  # ISO time of last content change (-> generated.at)
    sources: List[Dict[str, Any]] = field(default_factory=list)  # OKF v0.2 provenance (§5.1)
    body: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    def frontmatter(self) -> Dict[str, Any]:
        fm: Dict[str, Any] = {"type": self.type}
        if self.title:
            fm["title"] = self.title
        if self.description:
            fm["description"] = self.description
        if self.resource:
            fm["resource"] = self.resource
        if self.tags:
            fm["tags"] = list(self.tags)
        if self.sources:
            fm["sources"] = self.sources
        # OKF v0.2: last content change is recorded as `generated: { by, at }`
        # (§5.2), which supersedes the v0.1 `timestamp` field (§13.1).
        fm["generated"] = {"by": PRODUCER, "at": self.timestamp or utcnow_iso()}
        for k, v in self.extra.items():
            if k not in fm:
                fm[k] = v
        return fm

    def render(self) -> str:
        return yamlfm.dump_document(self.frontmatter(), self.body or "")


@dataclass
class LogEntry:
    date: str  # ISO date, e.g. "2026-07-01"
    text: str
    action: Optional[str] = None  # optional bold prefix word


@dataclass
class Bundle:
    """An in-memory OKF bundle ready to be written to disk."""

    title: str
    description: str = ""
    concepts: List[Concept] = field(default_factory=list)
    log_entries: List[LogEntry] = field(default_factory=list)
    okf_version: str = OKF_VERSION
    source: str = ""

    def add(self, concept: Concept) -> Concept:
        self.concepts.append(concept)
        return concept

    def used_paths(self) -> set:
        return {c.path for c in self.concepts}

    def unique_path(self, directory: str, slug: str) -> str:
        """Return a bundle-relative .md path that doesn't collide."""
        return _free_path(directory, slug, self.used_paths())


def _free_path(directory: str, slug: str, used: Set[str]) -> str:
    """First `<directory>/<slug>[-N].md` not in `used` and not a reserved name."""
    base = slug or "concept"
    directory = directory.strip("/")
    n = 0
    while True:
        name = base if n == 0 else f"{base}-{n}"
        path = f"{directory}/{name}.md" if directory else f"{name}.md"
        if path not in used and Path(path).name not in RESERVED_FILENAMES:
            return path
        n += 1


def unique_paths(directory: str, slugs: Iterable[str],
                 taken: Iterable[str] = ()) -> List[str]:
    """Collision-free paths for `slugs`, in order. Producers precompute these so
    two sources whose names slugify alike (e.g. "Data" twice, or "Users" vs
    "users") get distinct concepts and links can point at the right one."""
    used = set(taken)
    paths: List[str] = []
    for slug in slugs:
        path = _free_path(directory, slug, used)
        used.add(path)
        paths.append(path)
    return paths


def render_root_index(bundle: Bundle) -> str:
    """Root index.md: a small frontmatter block declaring okf_version + listing."""
    fm = yamlfm.dump({"okf_version": bundle.okf_version})
    lines: List[str] = [yamlfm.FRONTMATTER_DELIM, fm, yamlfm.FRONTMATTER_DELIM, ""]
    lines.append(f"# {bundle.title}")
    lines.append("")
    if bundle.description:
        lines.append(bundle.description)
        lines.append("")
    if bundle.source:
        lines.append(f"_Source: {bundle.source}_")
        lines.append("")

    # Group concepts by their top-level directory for progressive disclosure.
    groups: Dict[str, List[Concept]] = {}
    for c in sorted(bundle.concepts, key=lambda x: x.path):
        top = c.path.split("/")[0] if "/" in c.path else "."
        groups.setdefault(top, []).append(c)

    for group in sorted(groups):
        heading = "Root" if group == "." else group.replace("-", " ").title()
        lines.append(f"## {heading}")
        lines.append("")
        for c in groups[group]:
            label = c.title or c.path
            desc = f" — {c.description}" if c.description else ""
            lines.append(f"- [{label}](/{c.path}){desc}")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def render_log(bundle: Bundle) -> str:
    """log.md: entries grouped by ISO date, newest first."""
    lines: List[str] = ["# Log", ""]
    by_date: Dict[str, List[LogEntry]] = {}
    for e in bundle.log_entries:
        by_date.setdefault(e.date, []).append(e)
    for date in sorted(by_date, reverse=True):
        lines.append(f"## {date}")
        lines.append("")
        for e in by_date[date]:
            prefix = f"**{e.action}** " if e.action else ""
            lines.append(f"- {prefix}{e.text}")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def _generated_by_okfgen(path: Path) -> bool:
    """True when a concept file's frontmatter says okfgen produced it."""
    try:
        raw, _ = yamlfm.split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
        fm = yamlfm.parse(raw) if raw else {}
    except (OSError, yamlfm.FrontmatterError):
        return False
    generated = fm.get("generated")
    return isinstance(generated, dict) and str(generated.get("by", "")).startswith("okfgen/")


_INDEX_LINK_RE = re.compile(r"\]\(/([^)\s]+\.md)\)")


def _inside(path: Path, root: Path) -> bool:
    """True if `path` really lives under `root` and not in a hidden folder
    such as `.git`. Resolving first means symlinks, Windows junctions and
    8.3 short names (`GIT~1`) are judged by where they actually point."""
    try:
        rel = path.resolve().relative_to(root)
    except (OSError, ValueError):
        return False
    return not any(part.startswith(".") for part in rel.parts)


def _previous_concepts(out_dir: Path) -> Optional[Set[str]]:
    """Concept paths the previous okfgen run listed in its root index.md, or
    None when there is no such index (then nothing is deleted)."""
    index = out_dir / "index.md"
    if not index.is_file() or index.is_symlink():
        return None
    try:
        text = index.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return {rel for rel in _INDEX_LINK_RE.findall(text)
            if not any(part.startswith(".") for part in Path(rel).parts)}


def _remove_stale_output(out_dir: Path, keep: Set[str]) -> None:
    """Before an --overwrite, delete concepts the previous run generated that
    this bundle won't rewrite, so consumers don't serve removed concepts.

    Deliberately narrow: only files listed in the previous root index.md,
    stamped `generated.by: okfgen/...`, and really inside out_dir; then only
    the folders this cleanup emptied. Hidden folders (e.g. `.git`), other
    bundles' files, user folders and anything behind a link are never touched.
    """
    previous = _previous_concepts(out_dir)
    if previous is None:
        return
    root = out_dir.resolve()
    emptied: Set[Path] = set()
    for rel in sorted(previous - keep):
        path = out_dir / rel
        if (path.is_file() and not path.is_symlink() and _inside(path, root)
                and _generated_by_okfgen(path)):
            path.unlink()
            emptied.add(path.parent)
    from .visualize import VIEWER_MARKER  # lazy: visualize imports this module
    viewer = out_dir / "graph.html"
    if (viewer.is_file() and not viewer.is_symlink()
            and VIEWER_MARKER in viewer.read_text(encoding="utf-8", errors="replace")):
        viewer.unlink()
    for folder in sorted(emptied, key=lambda p: len(p.parts), reverse=True):
        _prune_empty_parents(folder, out_dir, root)


def _prune_empty_parents(folder: Path, stop: Path, root: Path) -> None:
    """Remove `folder` and then its parents while empty, stopping at `stop`."""
    while folder != stop and _inside(folder, root) and not folder.is_symlink():
        try:
            if any(folder.iterdir()):
                return
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def write_bundle(bundle: Bundle, out_dir: Path, overwrite: bool = False) -> Dict[str, int]:
    """Write the bundle to disk. Returns simple stats."""
    out_dir = Path(out_dir)
    if out_dir.exists() and any(out_dir.iterdir()) and not overwrite:
        raise FileExistsError(
            f"Output directory {out_dir} is not empty. Use --overwrite to replace it."
        )
    if overwrite and out_dir.is_dir():
        _remove_stale_output(out_dir, keep={c.path for c in bundle.concepts})
    out_dir.mkdir(parents=True, exist_ok=True)

    written = 0
    for c in bundle.concepts:
        dest = out_dir / Path(c.path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(c.render(), encoding="utf-8", errors=_ENCODE_ERRORS)
        written += 1

    (out_dir / "index.md").write_text(render_root_index(bundle), encoding="utf-8",
                                      errors=_ENCODE_ERRORS)
    if bundle.log_entries:
        (out_dir / "log.md").write_text(render_log(bundle), encoding="utf-8",
                                        errors=_ENCODE_ERRORS)

    return {"concepts": written, "files": written + 1 + (1 if bundle.log_entries else 0)}
