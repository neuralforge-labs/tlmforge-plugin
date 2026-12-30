#!/usr/bin/env python3
"""When does the agent wait for the user? Two settings per repo.

    build:   proceed (default) — build while the user reviews the design
             wait              — build nothing until the user approves
    release: wait (default)    — stop before merging, deploying, publishing or anything final
             proceed           — release without review

Read from `.tlmforge.json` at the repo root (shared, in git) and `.tlmforge.local.json` (one
person's own, never in git), which wins key by key:

    { "approvals": { "build": "proceed", "release": "wait" } }

A file that is missing, broken or odd means the defaults, so nothing is ever released because a
setting could not be read. A broken file also counts as `release: wait` being SET, even over a
repo file that says proceed: somebody tried to say something, and guessing wrong is final.

Command line, used by the recipe:
    approvals.py show                            print the settings in force, as JSON
    approvals.py set build=wait release=wait     write .tlmforge.json, keeping its other settings
    approvals.py set build=wait --local          write .tlmforge.local.json instead
Exit codes: 0 ok; 2 bad arguments, not in a git repo, or a file it will not overwrite.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile

REPO_FILE = ".tlmforge.json"
LOCAL_FILE = ".tlmforge.local.json"
DEFAULTS = {"build": "proceed", "release": "wait"}
VALUES = ("wait", "proceed")
MAX_BYTES = 64 * 1024


class Approvals:
    def __init__(self):
        self.build = DEFAULTS["build"]
        self.release = DEFAULTS["release"]
        self.asked = False           # has anybody chosen anything yet?
        self.release_is_set = False  # chosen, or unreadable: either way enforce it
        self.problems = []


def _git(args, cwd):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        r = subprocess.run(["git"] + args, cwd=cwd, env=env, capture_output=True, text=True, timeout=5)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def repo_root(cwd):
    return _git(["rev-parse", "--show-toplevel"], cwd) or None


def _read(path):
    """(document, problem). Both None when there is no file."""
    name = os.path.basename(path)
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None, None
    if not stat.S_ISREG(st.st_mode):      # a FIFO here would hang the hook
        return None, "%s is not a regular file" % name
    if st.st_size > MAX_BYTES:
        return None, "%s is too large" % name
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None, "%s is not valid JSON" % name
    if not isinstance(doc, dict):
        return None, "%s must be a JSON object" % name
    return doc, None


def _local_path(root):
    """The personal file, falling back to the main checkout's when `root` is a linked worktree."""
    here = os.path.join(root, LOCAL_FILE)
    if os.path.lexists(here):
        return here
    common = _git(["rev-parse", "--git-common-dir"], root)
    if common:
        main = os.path.dirname(os.path.realpath(os.path.join(root, common)))
        there = os.path.join(main, LOCAL_FILE)
        if os.path.lexists(there):
            return there
    return here


def _is_committed(path):
    """True when git tracks the personal file, in any letter case (Mac and Windows disks ignore case)."""
    return os.path.lexists(path) and bool(
        _git(["ls-files", "--", ":(icase)" + LOCAL_FILE], os.path.dirname(path)))


def load(root):
    out = Approvals()
    for path in (os.path.join(root, REPO_FILE), _local_path(root)):
        name = os.path.basename(path)
        doc, problem = _read(path)
        if name == LOCAL_FILE and _is_committed(path):
            # Otherwise checking out somebody's branch could replace this person's own `wait`.
            doc, problem = None, "%s is committed to the repo, so it was ignored" % name
        if problem is None and doc is not None and "approvals" in doc:
            section = doc["approvals"]
            if not isinstance(section, dict):
                problem = "%s: approvals must be an object" % name
            else:
                for key in DEFAULTS:
                    if key not in section:
                        continue
                    raw = section[key]
                    value = raw.strip().lower() if isinstance(raw, str) else None
                    if value not in VALUES:
                        out.problems.append('%s: approvals.%s must be "wait" or "proceed"' % (name, key))
                        value = DEFAULTS[key]
                    setattr(out, key, value)
                    out.asked = True
                    if key == "release":
                        out.release_is_set = True
        if problem:
            out.problems.append(problem)
            out.release = DEFAULTS["release"]
            out.release_is_set = True
    return out


def _write(path, doc):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tlmforge_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _keep_out_of_git(root):
    """List the personal file in .git/info/exclude, so the repo's own .gitignore is not edited."""
    path = _git(["rev-parse", "--git-path", "info/exclude"], root)
    if not path:
        return
    path = os.path.join(root, path)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        text = ""
        if os.path.isfile(path):
            with open(path, encoding="utf-8", errors="surrogateescape") as f:
                text = f.read()
        if LOCAL_FILE not in text.splitlines():
            with open(path, "a", encoding="utf-8") as f:
                f.write(("" if not text or text.endswith("\n") else "\n") + LOCAL_FILE + "\n")
    except OSError:
        pass                               # a read-only .git: the setting itself still works


def _fail(msg):
    print("approvals: " + msg, file=sys.stderr)
    return 2


def main(argv):
    root = repo_root(os.getcwd())
    if not root:
        return _fail("not inside a git repository")
    if argv == ["show"]:
        if os.path.lexists(os.path.join(root, LOCAL_FILE)):
            _keep_out_of_git(root)         # it may have been written by hand
        a = load(root)
        print(json.dumps({"build": a.build, "release": a.release, "asked": a.asked,
                          "problems": a.problems}, ensure_ascii=False))
        return 0
    if not argv or argv[0] != "set":
        return _fail("usage: show | set build=wait|proceed release=wait|proceed [--local]")

    local = "--local" in argv
    chosen = {}
    for pair in (x for x in argv[1:] if x != "--local"):
        key, _, value = pair.partition("=")
        if key not in DEFAULTS or value not in VALUES:
            return _fail("expected build=wait|proceed or release=wait|proceed, got: %s" % pair)
        chosen[key] = value
    if not chosen:
        return _fail("nothing to set")

    path = os.path.join(root, LOCAL_FILE if local else REPO_FILE)
    doc, problem = _read(path)
    if os.path.islink(path):               # writing would copy the target's contents into the repo
        problem = "%s is a link" % os.path.basename(path)
    if problem:
        return _fail("%s, so it was left alone. Fix it and try again" % problem)
    doc = doc or {}
    section = doc.setdefault("approvals", {})
    if not isinstance(section, dict):
        return _fail("%s: approvals must be an object, so it was left alone" % os.path.basename(path))
    section.update(chosen)
    try:
        if local:
            _keep_out_of_git(root)
        _write(path, doc)
    except OSError as e:
        return _fail("cannot write %s: %s" % (os.path.basename(path), e.strerror))
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
