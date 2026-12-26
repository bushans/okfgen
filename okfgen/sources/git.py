"""Git repository source: shallow-clone a repo URL and scan it."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from ..model import Bundle
from .base import Source, SourceError, redact_url, scrub_secrets
from .scan import scan_directory


# Kept as a module name for callers/tests; the logic lives in base.
_scrub = scrub_secrets


# Recognize common git remote spellings.
_GIT_URL_RE = re.compile(
    r"^(?:"
    r"https?://[^\s]+?(?:\.git)?/?|"           # https://host/org/repo(.git)
    r"git@[^\s:]+:[^\s]+?(?:\.git)?|"          # git@host:org/repo(.git)
    r"ssh://git@[^\s]+|"
    r"git://[^\s]+"
    r")$"
)
_KNOWN_HOSTS = ("github.com", "gitlab.com", "bitbucket.org", "dev.azure.com")


class GitSource(Source):
    kind = "git"

    @classmethod
    def matches(cls, input_value: str) -> bool:
        v = input_value.strip()
        if v.endswith(".git"):
            return True
        if v.startswith("git@") or v.startswith("git://") or v.startswith("ssh://git@"):
            return True
        if v.startswith(("http://", "https://")) and any(h in v for h in _KNOWN_HOSTS):
            return True
        return False

    def _repo_name(self, url: str) -> str:
        name = url.rstrip("/").split("/")[-1]
        name = name.split(":")[-1]  # git@host:org/repo form
        if name.endswith(".git"):
            name = name[:-4]
        return name or "repository"

    def build(self) -> Bundle:
        url = self.input_value.strip()
        if shutil.which("git") is None:
            raise SourceError(
                "The `git` executable was not found on PATH. Install git, or clone "
                "the repo yourself and pass the local path instead."
            )
        name = self.options.get("title") or self._repo_name(url)
        tmp = Path(tempfile.mkdtemp(prefix="okfgen-git-"))
        clone_dir = tmp / "repo"
        try:
            proc = subprocess.run(
                ["git", "clone", "--depth", "1", "--quiet", url, str(clone_dir)],
                capture_output=True, text=True, timeout=self.options.get("timeout", 300),
            )
            safe_url = redact_url(url)
            if proc.returncode != 0:
                detail = _scrub(proc.stderr.strip() or proc.stdout.strip(), url)
                raise SourceError(f"git clone failed for {safe_url}:\n{detail}")
            bundle = scan_directory(
                clone_dir,
                title=name,
                source_label=safe_url,
                resource_base=self._web_resource_base(safe_url),
                last_modified=self._head_commit_date(clone_dir),
                use_mtime=False,  # file mtimes in a fresh clone are just "now"
            )
            return bundle
        except subprocess.TimeoutExpired:
            # `from None`: the chained TimeoutExpired carries the raw command,
            # credentials included.
            raise SourceError(f"git clone timed out for {redact_url(url)}") from None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _head_commit_date(self, clone_dir: Path) -> Optional[str]:
        """Committer date of the cloned HEAD (ISO 8601 with offset). A shallow
        clone has no per-file history, so this is the honest recency signal."""
        try:
            proc = subprocess.run(["git", "-C", str(clone_dir), "log", "-1", "--format=%cI"],
                                  capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        return (proc.stdout or "").strip() or None if proc.returncode == 0 else None

    def _web_resource_base(self, url: str) -> str:
        """Best-effort https browse URL for building `resource` links."""
        u = redact_url(url)
        if u.startswith("git@"):
            host, _, path = u[4:].partition(":")
            u = f"https://{host}/{path}"
        if u.endswith(".git"):
            u = u[:-4]
        if u.startswith(("http://", "https://")):
            # Point resources at the default-branch blob view when we can guess it.
            if any(h in u for h in ("github.com", "gitlab.com")):
                return u.rstrip("/") + "/blob/HEAD"
            return u.rstrip("/")
        return ""
