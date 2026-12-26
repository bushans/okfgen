"""Deterministic filesystem scanning shared by the local-dir and git sources.

Extracts a project overview, per-directory summaries, documentation concepts,
and a dependency inventory from a directory tree. No LLM, no invented
"insight" — just structured facts pulled straight from the files.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..model import Bundle, Concept, LogEntry, make_source, slugify, utcnow_iso

# Directories that never carry useful knowledge for a bundle.
IGNORE_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "env", ".env", "dist", "build", ".next", ".nuxt", "target", ".idea",
    ".vscode", ".pytest_cache", ".mypy_cache", ".ruff_cache", "coverage",
    ".gradle", "vendor", ".terraform", "bin", "obj", ".cache", "__snapshots__",
}
IGNORE_FILE_SUFFIXES = {
    ".lock", ".log", ".map", ".min.js", ".min.css", ".pyc", ".pyo", ".class",
    ".o", ".so", ".dll", ".dylib", ".exe", ".bin", ".png", ".jpg", ".jpeg",
    ".gif", ".ico", ".pdf", ".zip", ".gz", ".tar", ".woff", ".woff2", ".ttf",
}
# Matched against the whole file name so multi-part endings like `.min.js`
# work (Path.suffix would only see `.js`).
_IGNORED_ENDINGS = tuple(sorted(IGNORE_FILE_SUFFIXES))

# Map extensions to human language names, used for the tech summary.
LANG_BY_EXT = {
    ".py": "Python", ".js": "JavaScript", ".jsx": "JavaScript", ".ts": "TypeScript",
    ".tsx": "TypeScript", ".go": "Go", ".rs": "Rust", ".java": "Java",
    ".kt": "Kotlin", ".rb": "Ruby", ".php": "PHP", ".c": "C", ".h": "C",
    ".cpp": "C++", ".cc": "C++", ".cs": "C#", ".swift": "Swift", ".scala": "Scala",
    ".sh": "Shell", ".sql": "SQL", ".r": "R", ".m": "Objective-C", ".dart": "Dart",
    ".ex": "Elixir", ".clj": "Clojure", ".hs": "Haskell", ".lua": "Lua",
}

README_NAMES = ["README.md", "README.rst", "README.txt", "README", "readme.md"]
DOC_SUFFIXES = {".md", ".markdown", ".mdx", ".rst"}


def _is_regular_file(path: Path) -> bool:
    """A real file, not a symlink: a scanned (possibly cloned, untrusted) tree
    must never pull in content from outside itself via links."""
    return path.is_file() and not path.is_symlink()


def _iter_files(root: Path):
    """Yield regular files under root, pruning ignored directories and
    anything reached through a symlink."""
    root_real = root.resolve()
    for path in sorted(root.rglob("*")):
        rel_parts = path.relative_to(root).parts
        if any(part in IGNORE_DIRS for part in rel_parts):
            continue
        if not _is_regular_file(path):
            continue
        try:
            path.resolve().relative_to(root_real)  # also catches symlinked dirs
        except ValueError:
            continue
        yield path


def _read_text(path: Path, limit: int = 200_000) -> Optional[str]:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:4096]:  # binary
        return None
    # utf-8 first; then cp1252, the usual encoding of non-UTF-8 files from
    # Windows (it maps 0x80-0x9f to real punctuation like ’ instead of C1
    # control codes); latin-1 last, since it accepts any byte sequence.
    for encoding in ("utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)[:limit]
        except UnicodeDecodeError:
            continue
    return None


def _mtime_iso(path: Path) -> Optional[str]:
    """Last-modified ISO 8601 UTC datetime of a file — a recency credibility signal."""
    try:
        import datetime as _dt
        return _dt.datetime.fromtimestamp(
            path.stat().st_mtime, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return None


def _first_heading(md: str) -> Optional[str]:
    for line in md.splitlines():
        line = line.strip()
        if line.startswith("#"):
            return line.lstrip("#").strip() or None
        if line:
            # rST style: a title underlined by === on the next line is common,
            # but the first non-empty line is a reasonable title fallback.
            return line[:120]
    return None


def _find_readme(root: Path) -> Optional[Path]:
    for name in README_NAMES:
        p = root / name
        if _is_regular_file(p):
            return p
    # Case-insensitive fallback.
    for child in root.iterdir():
        if _is_regular_file(child) and child.name.lower().startswith("readme"):
            return child
    return None


# --- lightweight definition extraction per language -------------------------

_DEF_PATTERNS = {
    "Python": [
        (r"^\s*def\s+([a-zA-Z_]\w*)\s*\(", "function"),
        (r"^\s*class\s+([a-zA-Z_]\w*)", "class"),
    ],
    "JavaScript": [
        (r"^\s*(?:export\s+)?(?:async\s+)?function\s+([a-zA-Z_$][\w$]*)", "function"),
        (r"^\s*(?:export\s+)?class\s+([a-zA-Z_$][\w$]*)", "class"),
    ],
    "TypeScript": [
        (r"^\s*(?:export\s+)?(?:async\s+)?function\s+([a-zA-Z_$][\w$]*)", "function"),
        (r"^\s*(?:export\s+)?(?:abstract\s+)?class\s+([a-zA-Z_$][\w$]*)", "class"),
        (r"^\s*(?:export\s+)?interface\s+([a-zA-Z_$][\w$]*)", "interface"),
    ],
    "Go": [
        (r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(", "function"),
        (r"^\s*type\s+([A-Za-z_]\w*)\s+struct", "type"),
    ],
    "Rust": [
        (r"^\s*(?:pub\s+)?fn\s+([a-zA-Z_]\w*)", "function"),
        (r"^\s*(?:pub\s+)?struct\s+([a-zA-Z_]\w*)", "struct"),
    ],
    "Java": [
        (r"^\s*(?:public|private|protected).*\bclass\s+([A-Za-z_]\w*)", "class"),
    ],
}


def _extract_defs(text: str, lang: str, max_defs: int = 40) -> List[Tuple[str, str]]:
    patterns = _DEF_PATTERNS.get(lang)
    if not patterns:
        return []
    out: List[Tuple[str, str]] = []
    for line in text.splitlines():
        for pat, kind in patterns:
            m = re.match(pat, line)
            if m:
                out.append((m.group(1), kind))
                break
        if len(out) >= max_defs:
            break
    return out


# --- dependency manifest parsing --------------------------------------------

# --- pyproject.toml -----------------------------------------------------------
# A small line-based reader (tomllib is 3.11+ and this must also run on 3.9)
# that keeps only declared dependencies: PEP 621 `[project] dependencies`, the
# `[project.optional-dependencies]` arrays, and Poetry dependency tables.

_TOML_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")
_TOML_KEY_RE = re.compile(r"^\s*([A-Za-z0-9_.\-\"']+)\s*=\s*(.*)$")
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._\-]*)")
_TOML_STRING_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'')


def _is_poetry_deps(section: str) -> bool:
    return (section in ("tool.poetry.dependencies", "tool.poetry.dev-dependencies")
            or (section.startswith("tool.poetry.group.") and section.endswith(".dependencies")))


def _pyproject_dependencies(text: str) -> List[str]:
    names: List[str] = []
    lines = text.splitlines()
    section, i = "", 0
    while i < len(lines):
        header = _TOML_SECTION_RE.match(lines[i])
        kv = None if header else _TOML_KEY_RE.match(lines[i])
        if header:
            section = header.group(1).strip()
        elif kv and _is_poetry_deps(section):
            key = kv.group(1).strip("\"'")
            if key.lower() != "python":
                names.append(key)
        elif kv and kv.group(2).lstrip().startswith("[") and (
                (section == "project" and kv.group(1) == "dependencies")
                or section == "project.optional-dependencies"):
            array = kv.group(2)
            while array.count("[") > array.count("]") and i + 1 < len(lines):
                i += 1
                array += "\n" + lines[i]
            for double, single in _TOML_STRING_RE.findall(array):
                m = _REQ_NAME_RE.match(double or single)
                if m:
                    names.append(m.group(1))
        i += 1
    return list(dict.fromkeys(names))


def _parse_dependencies(root: Path) -> List[Tuple[str, List[str]]]:
    """Return list of (manifest_name, [dependency strings])."""
    found: List[Tuple[str, List[str]]] = []

    pkg = root / "package.json"
    if _is_regular_file(pkg):
        text = _read_text(pkg) or "{}"
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        deps = []
        if isinstance(data, dict):  # a package.json can be any JSON value
            for field in ("dependencies", "devDependencies"):
                section = data.get(field)
                if isinstance(section, dict):
                    deps += list(section.keys())
        if deps:
            found.append(("package.json (npm)", sorted(set(deps))))

    req = root / "requirements.txt"
    if _is_regular_file(req):
        text = _read_text(req) or ""
        deps = [
            re.split(r"[<>=!~ \[]", ln.strip())[0]
            for ln in text.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        deps = [d for d in deps if d]
        if deps:
            found.append(("requirements.txt (pip)", deps))

    pyproject = root / "pyproject.toml"
    if _is_regular_file(pyproject):
        deps = _pyproject_dependencies(_read_text(pyproject) or "")
        if deps:
            found.append(("pyproject.toml", deps[:60]))

    gomod = root / "go.mod"
    if _is_regular_file(gomod):
        text = _read_text(gomod) or ""
        deps = re.findall(r"^\s+([^\s]+)\s+v[0-9]", text, re.MULTILINE)
        if deps:
            found.append(("go.mod", sorted(set(deps))))

    cargo = root / "Cargo.toml"
    if _is_regular_file(cargo):
        text = _read_text(cargo) or ""
        m = re.search(r"\[dependencies\](.*?)(?:\n\[|\Z)", text, re.DOTALL)
        if m:
            deps = re.findall(r"^\s*([A-Za-z0-9_\-]+)\s*=", m.group(1), re.MULTILINE)
            if deps:
                found.append(("Cargo.toml", deps))

    return found


@dataclass(frozen=True)
class _ScanContext:
    """Settings shared by the per-concept builders of one scan."""
    root: Path
    title: str
    source_label: str
    resource_base: str
    last_modified: Optional[str]
    use_mtime: bool

    def resource(self, rel: str) -> str:
        return (self.resource_base.rstrip("/") + "/" + rel) if self.resource_base else rel

    def modified(self, paths: List[Path]) -> Optional[str]:
        """Recency signal: newest file mtime, or the fixed date (git commit)."""
        if not self.use_mtime:
            return self.last_modified
        return max((_mtime_iso(p) for p in paths), default=None)


def scan_directory(
    root: Path,
    title: str,
    source_label: str,
    resource_base: str = "",
    max_code_files_per_dir: int = 200,
    last_modified: Optional[str] = None,
    use_mtime: bool = True,
) -> Bundle:
    """Scan a directory tree into an OKF bundle."""
    ctx = _ScanContext(Path(root), title, source_label, resource_base, last_modified, use_mtime)
    bundle = Bundle(title=title, source=source_label)
    files = list(_iter_files(ctx.root))
    readme = _find_readme(ctx.root)

    bundle.add(_overview_concept(ctx, files, readme))
    deps = _dependencies_concept(ctx)
    if deps:
        bundle.add(deps)
    _add_doc_concepts(ctx, bundle, files, readme)
    _add_module_concepts(ctx, bundle, files, max_code_files_per_dir)

    bundle.log_entries.append(LogEntry(
        date=utcnow_iso()[:10],
        action="Generated",
        text=f"Bundle synthesized from {source_label} by okfgen ({len(bundle.concepts)} concepts).",
    ))
    return bundle


def _overview_concept(ctx: _ScanContext, files: List[Path], readme: Optional[Path]) -> Concept:
    """The `Project` concept: README text plus a language/layout summary."""
    description = f"Overview of {ctx.title}."
    body = [f"No README was found in `{ctx.title}`."]
    if readme is not None:
        text = _read_text(readme) or ""
        heading = _first_heading(text)
        if heading:
            description = heading[:200]
        body = [text.strip()]

    lang_counts: Dict[str, int] = {}
    for f in files:
        lang = LANG_BY_EXT.get(f.suffix.lower())
        if lang:
            lang_counts[lang] = lang_counts.get(lang, 0) + 1
    body += ["", "# Schema", "", f"- **Files scanned:** {len(files)}"]
    if lang_counts:
        langs = ", ".join(f"{lang} ({n})" for lang, n in
                          sorted(lang_counts.items(), key=lambda kv: -kv[1]))
        body.append(f"- **Languages:** {langs}")
    top_dirs = sorted({f.relative_to(ctx.root).parts[0] for f in files
                       if len(f.relative_to(ctx.root).parts) > 1})
    if top_dirs:
        body.append(f"- **Top-level directories:** {', '.join(top_dirs)}")

    return Concept(
        path="overview.md", type="Project", title=ctx.title, description=description,
        resource=ctx.resource_base or ctx.source_label,
        tags=sorted(lang_counts.keys()) or ["project"],
        body="\n".join(body).strip(),
    )


def _dependencies_concept(ctx: _ScanContext) -> Optional[Concept]:
    """Declared dependencies from the manifests at the root, if any."""
    deps = _parse_dependencies(ctx.root)
    if not deps:
        return None
    lines: List[str] = []
    for manifest, items in deps:
        lines += [f"## {manifest}", ""] + [f"- `{d}`" for d in items] + [""]
    return Concept(
        path="dependencies.md", type="Dependencies", title=f"{ctx.title} — Dependencies",
        description="Declared third-party dependencies parsed from manifest files.",
        tags=["dependencies"], body="# Schema\n\n" + "\n".join(lines).strip(),
    )


def _add_doc_concepts(ctx: _ScanContext, bundle: Bundle, files: List[Path],
                      readme: Optional[Path]) -> None:
    """One `Document` concept per markdown/rst file (the README is the overview)."""
    for f in files:
        if f.suffix.lower() not in DOC_SUFFIXES or (readme is not None and f == readme):
            continue
        rel = f.relative_to(ctx.root).as_posix()
        text = _read_text(f) or ""
        heading = _first_heading(text) or f.stem.replace("-", " ").replace("_", " ").title()
        resource = ctx.resource(rel)
        bundle.add(Concept(
            path=bundle.unique_path("docs", slugify(f.stem)), type="Document", title=heading,
            description=f"Documentation file `{rel}`.", resource=resource,
            tags=["documentation"],
            sources=[make_source(resource, title=rel, last_modified=ctx.modified([f]))],
            body=text.strip(),
        ))


def _add_module_concepts(ctx: _ScanContext, bundle: Bundle, files: List[Path],
                         max_files: int) -> None:
    """One `Code Module` concept per directory that holds source files."""
    by_dir: Dict[str, List[Path]] = {}
    for f in files:
        if f.name.lower().endswith(_IGNORED_ENDINGS) or f.suffix.lower() not in LANG_BY_EXT:
            continue
        parent = f.relative_to(ctx.root).parent.as_posix()
        by_dir.setdefault(parent or ".", []).append(f)

    for directory in sorted(by_dir):
        code_files = sorted(by_dir[directory])[:max_files]
        if not code_files:
            continue
        label = directory if directory != "." else "(root)"
        slug = slugify(directory.replace("/", "-")) if directory != "." else "root"
        resource = ctx.resource(directory) if directory != "." else directory
        bundle.add(Concept(
            path=bundle.unique_path("modules", slug), type="Code Module", title=label,
            description=f"Source directory `{label}` — {len(code_files)} file(s).",
            resource=resource,
            tags=["code"] + sorted({LANG_BY_EXT[cf.suffix.lower()] for cf in code_files}),
            sources=[make_source(resource, title=label, last_modified=ctx.modified(code_files))],
            body=_module_body(ctx.root, code_files),
        ))


def _module_body(root: Path, code_files: List[Path]) -> str:
    """`# Schema` listing each file with its top-level definitions."""
    lines = ["# Schema", ""]
    for cf in code_files:
        lang = LANG_BY_EXT.get(cf.suffix.lower(), "")
        text = _read_text(cf) or ""
        defs = _extract_defs(text, lang)
        lines.append(f"### `{cf.relative_to(root).as_posix()}`")
        if defs:
            lines += [f"- {kind} `{name}`" for name, kind in defs]
        else:
            lines.append(f"- {lang} source ({text.count(chr(10)) + 1} lines)")
        lines.append("")
    return "\n".join(lines).strip()
