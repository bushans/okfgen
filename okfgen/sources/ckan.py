"""CKAN open-data source (live, no auth).

CKAN is the open-source platform behind thousands of public data portals
(data.gov, data.gov.au, the EU Open Data Portal, and hundreds of city portals
like Toronto Open Data). Its Action API is unauthenticated JSON, so a single
adapter turns any CKAN dataset into an OKF bundle:

    dataset  -> a "Dataset" overview concept
    resource -> a "Data Resource" concept, with a live column schema and a few
                example rows pulled from the CKAN DataStore when available.

Selected via `ckan:` — either a dataset page URL or a portal root + `--dataset`:

    okfgen generate ckan:https://portal/dataset/some-slug
    okfgen generate ckan:https://portal --dataset some-slug
"""

from __future__ import annotations

import json
from typing import Dict, List, Optional
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from ..model import (Bundle, Concept, LogEntry, make_source, md_table, slugify, unique_paths,
                     utcnow_iso)
from .base import Source, SourceError, reject_credentials

_PREFIX = "ckan:"
_CELL_MAX = 40  # chars of a sample value shown in the examples table
_UA = "okfgen/0.1 (+https://github.com/GoogleCloudPlatform/knowledge-catalog)"


def _strip_prefix(value: str) -> str:
    return value[len(_PREFIX):].strip() if value.lower().startswith(_PREFIX) else value.strip()


class CkanSource(Source):
    kind = "ckan"

    @classmethod
    def matches(cls, input_value: str) -> bool:
        return input_value.lower().startswith(_PREFIX)

    # --- API helpers --------------------------------------------------------

    def _api(self, action: str, **params) -> dict:
        query = urlencode(params)
        url = f"{self._base}/api/3/action/{action}?{query}"
        req = Request(url, headers={"User-Agent": _UA})
        try:
            with urlopen(req, timeout=self.options.get("timeout", 30)) as resp:
                data = json.load(resp)
        except Exception as exc:
            raise SourceError(f"CKAN request failed ({action}): {exc}") from exc
        if not data.get("success"):
            raise SourceError(f"CKAN API returned an error for {action}: {data.get('error')}")
        return data["result"]

    def _parse_input(self) -> str:
        reject_credentials(self.input_value)
        raw = _strip_prefix(self.input_value)
        if not raw.startswith(("http://", "https://")):
            raise SourceError("ckan: input must be an https URL (portal or dataset page).")
        if "/dataset/" in raw:
            root, _, tail = raw.partition("/dataset/")
            self._base = root.rstrip("/")
            slug = tail.split("/")[0].split("?")[0]
        else:
            self._base = raw.rstrip("/")
            slug = self.options.get("dataset")
        if not slug:
            raise SourceError(
                "No CKAN dataset specified. Use ckan:<portal>/dataset/<slug> "
                "or pass --dataset <slug>."
            )
        return slug

    # --- build --------------------------------------------------------------

    def build(self) -> Bundle:
        self._base = ""
        slug = self._parse_input()
        pkg = self._api("package_show", id=slug)
        portal = urlparse(self._base).netloc
        description = (pkg.get("notes") or f"CKAN dataset `{slug}`.").strip()[:200]

        bundle = Bundle(title=pkg.get("title") or slug, description=description,
                        source=f"{self._base}/dataset/{slug}")
        resources = pkg.get("resources", [])
        res_paths = unique_paths(
            "resources", [slugify(r.get("name") or r.get("id")) for r in resources])
        bundle.add(self._overview_concept(pkg, slug, portal, description, resources, res_paths))

        n_schemas = 0
        for r, path in zip(resources, res_paths):
            concept, had_schema = self._resource_concept(
                slug, portal, r, path, pkg.get("metadata_modified"))
            bundle.add(concept)
            n_schemas += 1 if had_schema else 0

        bundle.log_entries.append(LogEntry(
            date=utcnow_iso()[:10], action="Fetched",
            text=f"Cataloged {len(resources)} resource(s) from CKAN dataset "
                 f"'{slug}' on {portal} ({n_schemas} with live column schemas).",
        ))
        return bundle

    def _overview_concept(self, pkg: Dict, slug: str, portal: str, description: str,
                          resources: List[Dict], res_paths: List[str]) -> Concept:
        """The `Dataset` concept: notes, a resource index, and publisher metadata."""
        title = pkg.get("title") or slug
        org = (pkg.get("organization") or {}).get("title", "")
        tags = [t.get("name") for t in pkg.get("tags", []) if t.get("name")]
        body: List[str] = [pkg["notes"].strip(), ""] if pkg.get("notes") else []
        body += ["# Schema", "", "Resources in this dataset:", ""]
        body += [f"- [{r.get('name') or r.get('id')}](/{path}) — {r.get('format', '?')}"
                 for r, path in zip(resources, res_paths)]
        body += ["", "## Metadata", ""]
        if org:
            body.append(f"- **Publisher:** {org}")
        if pkg.get("license_title"):
            body.append(f"- **License:** {pkg['license_title']}")
        if pkg.get("metadata_modified"):
            body.append(f"- **Last modified:** {pkg['metadata_modified']}")
        body.append(f"- **Resources:** {len(resources)}")

        page_url = f"{self._base}/dataset/{slug}"
        return Concept(
            path="overview.md", type="Dataset", title=title, description=description,
            resource=page_url, tags=(["open-data", portal] + tags)[:12],
            sources=[make_source(page_url, id="dataset", title=title, author=org or None,
                                 last_modified=pkg.get("metadata_modified"))],
            body="\n".join(body),
        )

    def _resource_concept(self, slug: str, portal: str, r: Dict, path: str,
                          dataset_modified=None):
        rid = r.get("id", "")
        name = r.get("name") or rid
        body_parts: List[str] = []
        had_schema = False

        if r.get("description"):
            body_parts.append(r["description"].strip())

        # Pull live column schema + example rows from the DataStore, if enabled.
        if r.get("datastore_active") and rid:
            try:
                ds = self._api("datastore_search", resource_id=rid, limit=3)
                fields = [f for f in ds.get("fields", []) if not str(f.get("id", "")).startswith("_")]
                if fields:
                    had_schema = True
                    body_parts += ["# Schema", ""] + md_table(
                        ["Column", "Type"], [(f"`{f.get('id')}`", f.get("type")) for f in fields])
                    rows = ds.get("records", [])
                    if rows:
                        cols = [f["id"] for f in fields]
                        body_parts += ["", "# Examples", ""] + md_table(
                            cols, [[row.get(c, "") for c in cols] for row in rows[:3]],
                            max_cell=_CELL_MAX)
                    total = ds.get("total")
                    if total is not None:
                        body_parts.append("")
                        body_parts.append(f"_Total rows: {total:,}_")
            except SourceError:
                body_parts.append("_(DataStore schema unavailable for this resource.)_")

        return Concept(
            path=path,
            type="Data Resource",
            title=name,
            description=(r.get("description") or f"{r.get('format', 'data')} resource "
                        f"in dataset {slug}.").strip()[:200],
            resource=r.get("url") or f"{self._base}/dataset/{slug}",
            tags=["open-data", "resource"] + ([r["format"].lower()] if r.get("format") else []),
            extra={"format": r.get("format", "")} if r.get("format") else {},
            sources=[make_source(r.get("url") or f"{self._base}/dataset/{slug}",
                                 title=name,
                                 last_modified=r.get("last_modified") or dataset_modified)],
            body="\n".join(body_parts).strip() or f"{r.get('format','Data')} resource.",
        ), had_schema
