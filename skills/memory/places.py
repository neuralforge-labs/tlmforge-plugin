"""Which repo, and which owner, a folder belongs to.

Never runs git: a repo can carry settings that make git start programs. `.git/config` is read as plain text.
"""
import hashlib
import os
import re
import stat
from typing import NamedTuple, Optional, Tuple

MAX_CONFIG = 256 * 1024
_URL = re.compile(r"(?:(?:ssh|git|https?|git\+ssh|ssh\+git)://(?:[^/@]*@)?([\w.-]+)(?::\d+)?/|(?:[^/@:]+@)?([\w.-]{2,}):(?!//|[\\:])/?)(.+)", re.I)
_PART = re.compile(r"[\w.~%+-]{1,200}")
# Names that mean a different server for each client: an ssh alias, a private address, a tunnel.
_SHARED_NAME = re.compile(r"^[^.]+$|^[\d.]+$|\.(?:local|internal|lan|localdomain)$|^git-codecommit\.")
_SUBMODULE = re.compile(r"/\.git/(?:worktrees/[^/]+/)?modules/")


class Place(NamedTuple):
    repo: str          # "github.com/acme/orders", or "local/<hash>" without a usable address
    owner: str = ""    # "github.com/acme"
    local: str = ""    # "local/<hash>": rules taught before the repo had an address are stored under this

    @property
    def ids(self) -> Tuple[str, str]:
        return self.repo, self.local or self.repo


def repo_id(url: str) -> Optional[str]:
    m = _URL.fullmatch(url.strip())
    if not m:
        return None
    path = re.sub(r"\.git$", "", m.group(3).strip("/"), flags=re.I)
    parts = path.split("/")
    if not all(_PART.fullmatch(p) and p.strip(".") for p in parts):
        return None
    host = (m.group(1) or m.group(2)).lower()
    host = {"ssh.github.com": "github.com", "altssh.gitlab.com": "gitlab.com", "altssh.bitbucket.org": "bitbucket.org"}.get(host, host)  # the same over port 443
    if _SHARED_NAME.search(host):
        return None
    return "/".join([host, *parts]).lower()


def _read(path: str) -> str:
    """A small plain file, or "". Anything else (a pipe, a huge file) could hang or flood the hook."""
    try:
        if os.path.isdir(path):
            return ""
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with open(fd, encoding="utf-8", errors="replace") as f:
            st = os.fstat(fd)
            return f.read() if stat.S_ISREG(st.st_mode) and st.st_size <= MAX_CONFIG else ""
    except OSError:
        return ""


def _remotes(config: str) -> dict:
    out, name = {}, None
    for line in config.splitlines():
        line = line.strip()
        head = re.match(r'\[\s*([\w.-]+)(?:\s+"((?:[^"\\]|\\.)*)")?\s*\]', line)
        if head:
            name = head.group(2) if head.group(1).lower() == "remote" else None
            line = line[head.end():].strip()
        value = name is not None and re.match(r'url\s*=\s*(?:"([^"]*)"|([^\s;#"]+))\s*(?:[;#].*)?$', line, re.I)
        if value:
            out.setdefault(name, value.group(1) or value.group(2) or "")
    return out


def _git_folder(root: str) -> Tuple[Optional[str], bool]:
    """(the folder that holds `config`, is it a submodule). A `.git` file counts only if the repo it names knows about it."""
    dot = os.path.join(root, ".git")
    if os.path.islink(dot):
        return None, False
    if os.path.isdir(dot):
        return os.path.realpath(dot), False
    m = re.match(r"gitdir:\s*(.+)", _read(dot))
    target = os.path.realpath(os.path.join(root, m.group(1).strip())) if m else ""
    if _SUBMODULE.search(target + "/"):
        return target, True
    common, back = _read(os.path.join(target, "commondir")).strip(), _read(os.path.join(target, "gitdir")).strip()
    if target and common and back and os.path.realpath(os.path.join(target, back)) == os.path.realpath(dot):
        return os.path.realpath(os.path.join(target, common)), False
    return None, False


def _repo_folder(cwd: str) -> Optional[str]:
    """The git folder that holds the settings of the repo `cwd` is in."""
    here, inside = cwd, None
    while True:
        if os.path.lexists(os.path.join(here, ".git")):
            if here == os.path.realpath(os.path.expanduser("~")) and here != cwd:
                return None  # a home folder kept in git is not the repo of everything below it
            folder, submodule = _git_folder(here)
            if not submodule:
                return folder if not inside or (folder and inside.startswith(folder + os.sep)) else None
            inside = inside or folder
        if os.path.dirname(here) == here:
            return None
        here = os.path.dirname(here)


def find(cwd: str) -> Optional[Place]:
    """None when the folder is gone."""
    if not cwd or not os.path.isdir(cwd):
        return None
    folder = _repo_folder(os.path.realpath(cwd))
    config = _read(os.path.join(folder, "config")) if folder else ""
    top = folder or os.path.realpath(cwd)
    remotes = _remotes(config)
    url = remotes.get("origin") or remotes.get("upstream") or (list(remotes.values())[0] if len(remotes) == 1 else "")
    rid = repo_id(url)
    # With the inode: another client's repo cloned to the same path later is a different folder.
    key = f"{top}|{os.stat(top).st_ino}".encode("utf-8", "surrogateescape")
    local = "local/" + hashlib.sha256(key).hexdigest()[:16]
    if not rid:
        return Place(local, "", local)
    parts = rid.split("/")
    return Place(rid, "/".join(parts[:-1]) if len(parts) > 2 else "", local)


def label(repo: str) -> str:
    return "this folder" if repo.startswith("local/") else repo
