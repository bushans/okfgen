"""Git repository source: shallow-clone a repo URL and scan it."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from ..model import Bundle
from .base import Source, SourceError
from .scan import scan_directory


# `scheme://<userinfo>@rest`. Greedy up to the last "@" so a password holding
# "#", "?" or "/" (which a URL parser would treat as the end of the host) is
# still removed in full. An "@" inside a repo path would be over-redacted,
# which is the safe failure for a credential filter.
_USERINFO_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*://)(.*)@")
_MIN_SECRET_LEN = 4  # don't scrub trivial user names like "git" from output


def _userinfo(url: str) -> str:
    m = _USERINFO_RE.match(url)
    return m.group(2) if m else ""


def redact_url(url: str) -> str:
    """Drop `user:token@` from a URL so credentials are only ever passed to
    `git clone` and never written to the bundle, logs, or an error message."""
    return _USERINFO_RE.sub(r"\1", url, count=1)


def _scrub(text: str, url: str) -> str:
    """Remove the credentials of `url` from arbitrary text (e.g. git stderr)."""
    userinfo = _userinfo(url)
    if not userinfo:
        return text
    text = text.replace(url, redact_url(url)).replace(userinfo + "@", "")
    secret = userinfo.split(":", 1)[1] if ":" in userinfo else userinfo
    return text.replace(secret, "***") if len(secret) >= _MIN_SECRET_LEN else text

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
            )
            return bundle
        except subprocess.TimeoutExpired:
            # `from None`: the chained TimeoutExpired carries the raw command,
            # credentials included.
            raise SourceError(f"git clone timed out for {redact_url(url)}") from None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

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
