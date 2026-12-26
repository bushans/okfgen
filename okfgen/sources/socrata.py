"""Socrata (SODA) open-data source (live, no auth).

Socrata powers a large share of US government open-data portals — NYC Open Data,
data.seattle.gov, data.cityofchicago.org, many state portals. Each dataset has a
stable 4x4 identifier (e.g. `erm2-nwe9`) and an unauthenticated metadata + data
API, so a single adapter turns any Socrata dataset into an OKF bundle:

    dataset metadata -> a "Dataset" overview concept
    the tabular data -> a "Table" concept with the column schema + example rows

Selected via `socrata:` — a dataset URL, `domain/4x4-id`, or a domain + --dataset:

    okfgen generate socrata:https://data.cityofnewyork.us/d/erm2-nwe9
    okfgen generate socrata:data.cityofnewyork.us/erm2-nwe9
    okfgen generate socrata:https://data.seattle.gov --dataset kzjm-xkqj
"""

from __future__ import annotations

import datetime as _dt
import json
import re
from typing import Dict, List, Optional
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from ..model import Bundle, Concept, LogEntry, make_source, md_table, slugify, utcnow_iso
from .base import Source, SourceError, reject_credentials

_PREFIX = "socrata:"
_UA = "okfgen/0.1 (+https://github.com/GoogleCloudPlatform/knowledge-catalog)"
# A 4x4 id as a whole path segment, so "traffic-data" in a slug is not matched.
_ID_RE = re.compile(r"(?:^|/)([a-z0-9]{4}-[a-z0-9]{4})(?=$|[/.?#])")
_DESC_MAX = 120  # chars of a column description shown in the schema table
_CELL_MAX = 40   # chars of a sample value shown in the examples table
_ID_ONLY_RE = re.compile(r"^[a-z0-9]{4}-[a-z0-9]{4}$")


def _strip_prefix(value: str) -> str:
    return value[len(_PREFIX):].strip() if value.lower().startswith(_PREFIX) else value.strip()


def _credibility_source(meta: Dict, resource: str, name: str) -> Dict:
    """A `sources` entry carrying Socrata's real credibility signals (§5.1):
    publisher (author), all-time views (usage_count), last data update."""
    last_mod = None
    if meta.get("rowsUpdatedAt"):
        try:
            last_mod = _dt.datetime.fromtimestamp(
                int(meta["rowsUpdatedAt"]), _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, OverflowError, OSError):
            last_mod = None
    return make_source(resource, id="dataset", title=name,
                       author=meta.get("attribution") or None,
                       usage_count=meta.get("viewCount"), last_modified=last_mod)


class SocrataSource(Source):
    kind = "socrata"

    @classmethod
    def matches(cls, input_value: str) -> bool:
        return input_value.lower().startswith(_PREFIX)

    def _get(self, url: str):
        req = Request(url, headers={"User-Agent": _UA})
        try:
            with urlopen(req, timeout=self.options.get("timeout", 30)) as resp:
                return json.load(resp)
        except Exception as exc:
            raise SourceError(f"Socrata request failed: {url}: {exc}") from exc

    def _parse_input(self):
        reject_credentials(self.input_value)
        raw = _strip_prefix(self.input_value)
        # Domain: from the URL host, or the first path segment when scheme-less.
        if raw.startswith(("http://", "https://")):
            parsed = urlparse(raw)
            domain = parsed.netloc
            tail = parsed.path
        else:
            parts = raw.split("/", 1)
            domain = parts[0]
            tail = "/" + (parts[1] if len(parts) > 1 else "")
        if not domain:
            raise SourceError("socrata: input must include a portal domain.")

        option = (self.options.get("dataset") or "").strip()
        if _ID_ONLY_RE.match(option):
            return domain, option
        ids = _ID_RE.findall(option) or _ID_RE.findall(tail)
        if not ids:
            raise SourceError(
                "No Socrata dataset id (4x4, e.g. erm2-nwe9) found. Pass one in the "
                "URL or via --dataset."
            )
        return domain, ids[-1]  # the id is the last 4x4 segment (e.g. after a slug)

    def build(self) -> Bundle:
        domain, dataset_id = self._parse_input()
        base = f"https://{domain}"
        meta = self._get(f"{base}/api/views/{dataset_id}.json")

        name = meta.get("name") or dataset_id
        description = (meta.get("description") or f"Socrata dataset `{dataset_id}`.").strip()
        page_url = f"{base}/d/{dataset_id}"
        columns = [c for c in meta.get("columns", [])
                   if not str(c.get("fieldName", "")).startswith(":")]

        bundle = Bundle(title=name, description=description[:200], source=page_url)
        bundle.add(self._overview_concept(meta, domain, dataset_id, name, description,
                                          page_url, columns))
        table_source = _credibility_source(meta, f"{base}/resource/{dataset_id}", name)
        bundle.add(self._table_concept(base, domain, dataset_id, name, columns, table_source))
        bundle.log_entries.append(LogEntry(
            date=utcnow_iso()[:10], action="Fetched",
            text=f"Cataloged Socrata dataset '{dataset_id}' from {domain} "
                 f"({len(columns)} columns).",
        ))
        return bundle

    def _overview_concept(self, meta, domain, dataset_id, name, description,
                          page_url, columns) -> Concept:
        meta_lines = []
        if meta.get("category"):
            meta_lines.append(f"- **Category:** {meta['category']}")
        if meta.get("attribution"):
            meta_lines.append(f"- **Attribution:** {meta['attribution']}")
        if meta.get("viewCount") is not None:
            meta_lines.append(f"- **Views:** {meta['viewCount']:,}")
        meta_lines.append(f"- **Columns:** {len(columns)}")
        body = [description, "", "# Schema", "",
                f"- [{name} — table](/tables/{slugify(dataset_id)}.md) — {len(columns)} columns",
                "", "## Metadata", ""] + meta_lines
        return Concept(
            path="overview.md", type="Dataset", title=name, description=description[:200],
            resource=page_url,
            tags=(["open-data", domain] + ([meta["category"]] if meta.get("category") else []))[:10],
            sources=[_credibility_source(meta, page_url, name)],
            body="\n".join(body),
        )

    def _table_concept(self, base, domain, dataset_id, name, columns, source=None) -> Concept:
        rows: List[str] = ["# Schema", ""] + md_table(
            ["Column", "Field", "Type", "Description"],
            [(c.get("name", ""), f"`{c.get('fieldName', '')}`", c.get("dataTypeName", ""),
              str(c.get("description", ""))[:_DESC_MAX]) for c in columns])

        body = "\n".join(rows)

        # Example rows from the SODA data endpoint (best effort).
        try:
            sample = self._get(f"{base}/resource/{dataset_id}.json?$limit=3")
            if isinstance(sample, list) and sample:
                field_names = [c["fieldName"] for c in columns][:8]
                ex = ["", "# Examples", ""] + md_table(
                    field_names, [[row.get(f, "") for f in field_names] for row in sample[:3]],
                    max_cell=_CELL_MAX)
                body += "\n" + "\n".join(ex)
        except SourceError:
            pass

        return Concept(
            path=f"tables/{slugify(dataset_id)}.md",
            type="Table",
            title=f"{name} (table)",
            description=f"Tabular data for Socrata dataset `{dataset_id}`.",
            resource=f"{base}/resource/{dataset_id}",
            tags=["open-data", "table", domain],
            sources=[source] if source else [],
            body=body,
        )
