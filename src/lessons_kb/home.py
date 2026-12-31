"""Where things are: the knowledge home (plain files), the state folder (the index and the list of projects) and the
projects the index covers.

    KB_HOME     the knowledge home. Else ~/.local/share/lessons-kb.
    KB_STATE    the state folder. Else $KB_HOME/state/kb when KB_HOME is set, else ~/.local/state/lessons-kb.

Layout of a home, every part optional:
    kb/lessons/NNN-slug.md      lesson records (`kb add lesson`)
    kb/lesson-marks.jsonl       what a matched lesson was worth: {"id": 1, "verdict": "caught" or "false"}
    kb/notes/*.md               free notes (`kb add note`); front matter `repo: owner/repo` limits one to a project
    kb/maintainers/*.md         one note per project (front matter `repo: owner/repo`), with history/ beside it
    kb/projects/*.md            the same, for a project's own conventions
    kb/rules/owner__repo.json   per-project rules
    kb/records/*.jsonl          records imported from other tools, always shown as quotes
    config.json                 optional: {"sources": [{"path": "/more/notes"}]} names extra note folders

An extra note folder may hold *.md files itself and the folders notes/, maintainers/ and projects/.

<state>/projects.json maps a project to its checkout, written by `kb init`. Only projects listed there are indexed:
    {"owner/repo": {"checkout": "/path/to/clone", "branch": "origin/main"}}
Only the *.db index files in the state folder can be made again, by `kb build`. Deleting the whole folder also loses
projects.json, and every project must be registered again.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys

from . import text
from .ext import DEFAULT_EXTENSION, Extension, given

REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class Problem(Exception):
    """The command cannot do what was asked, and says why. Never a quiet empty answer."""


def usable_path(value) -> pathlib.Path:
    """A path somebody wrote down, with `~` filled in. Problem when no file can have that name."""
    try:
        path = pathlib.Path(value).expanduser()     # RuntimeError: ~name of a user this machine does not have
        if b"\0" in os.fsencode(path):
            raise ValueError("a NUL character")
    except (RuntimeError, ValueError) as exc:
        raise Problem(f"{text.quoted(value)} cannot be used as a path: {text.one_line(exc, 200)}") from exc
    return path


def home(ext: Extension = DEFAULT_EXTENSION) -> pathlib.Path:
    found = ext.resolve_home() if ext.resolve_home else None
    return usable_path(found or os.environ.get("KB_HOME") or "~/.local/share/lessons-kb")


def state(ext: Extension = DEFAULT_EXTENSION) -> pathlib.Path:
    found = ext.resolve_state() if ext.resolve_state else None
    if found or os.environ.get("KB_STATE"):
        return usable_path(found or os.environ["KB_STATE"])
    if os.environ.get("KB_HOME") or (ext.resolve_home and ext.resolve_home()):     # a home of its own, an index of its own
        return home(ext) / "state" / "kb"
    return usable_path("~/.local/state/lessons-kb")


def index_path(repo: str = "", ext: Extension = DEFAULT_EXTENSION) -> pathlib.Path:
    """The index file of one project, or the global one (our own words about every project) when no project is named.
    One small file per project keeps a question fast however many projects there are."""
    if repo and repo.lower() != "global":
        return state(ext) / "projects" / (slug_file(repo.lower()) + ".db")
    return state(ext) / "global.db"


def all_rule_dirs(ext: Extension = DEFAULT_EXTENSION) -> list:
    """Every folder that may hold rule files, also one that is not there. Of two files with one name the last wins."""
    return [*(ext.extra_rule_dirs() if ext.extra_rule_dirs else ()), home(ext) / "kb" / "rules"]


def rule_dirs(ext: Extension = DEFAULT_EXTENSION) -> list:
    return [folder for folder in all_rule_dirs(ext) if folder.is_dir()]


def note_folders(config: dict, ext: Extension = DEFAULT_EXTENSION) -> list:
    """(name, folder) of the home and of every extra note folder its config names."""
    out = [("home", home(ext) / "kb")]
    for item in config.get("sources") or []:
        path = usable_path(item["path"])
        out.append((str(path), path))
    return out


def slug_file(repo: str) -> str:
    return repo.replace("/", "__")


def _registry(ext: Extension) -> tuple:
    """(registered projects, what is wrong with the list or ''). A list that is not there is an empty one. Two names
    that differ only in case are one project, with one index file: the last one given is the newest."""
    path = state(ext) / "projects.json"
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError, RecursionError) as exc:
        return {}, f"cannot read {path}: {text.one_line(exc, 200)}"
    if not isinstance(saved, dict):
        return {}, f"cannot read {path}: expected a JSON object"
    out, wrong = {}, []
    for repo, item in saved.items():
        try:
            os.fsencode(repo)
            if not isinstance(item, dict):
                raise Problem("expected an object with a checkout")
            checkout = usable_path(str(item["checkout"])) if item.get("checkout") else None
        except (Problem, UnicodeEncodeError) as exc:
            wrong.append(f"{text.quoted(repo)}: {text.one_line(exc, 200)}")
            continue
        for same in [one for one in out if one.lower() == repo.lower()]:
            del out[same]
        out[repo] = {"checkout": checkout, "branch": str(item.get("branch") or "")}
    return out, f"cannot use every project in {path}: {'; '.join(wrong)}" if wrong else ""


def projects(ext: Extension = DEFAULT_EXTENSION) -> dict:
    """{owner/repo: {"checkout": Path or None, "branch": str}}: what `kb init` registered, and what an extension makes
    of that."""
    out = _registry(ext)[0]
    return ext.discover_projects(out) if ext.discover_projects else out


def registry_problem(ext: Extension = DEFAULT_EXTENSION) -> str:
    """What is wrong with the list of projects, or ''. A list that is not there yet is fine."""
    return _registry(ext)[1]


def registry_readable(ext: Extension = DEFAULT_EXTENSION) -> bool:
    """False when the list of projects cannot be trusted: the registry does not parse, or there is none (a loaded
    snapshot comes without one). Then no index file is removed for looking unlisted. An extension that finds projects
    itself needs no registry, but when it finds none at all, what it looks in is more likely missing than empty."""
    if ext.discover_projects and not projects(ext):
        return False
    if registry_problem(ext):
        return False
    return bool(ext.discover_projects) or (state(ext) / "projects.json").exists()


def drop_output() -> None:
    """After the reader of standard output went away: let the exit not try to write to it again."""
    try:
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, sys.stdout.fileno())
        os.close(null)
    except (OSError, ValueError):
        pass


def register(repo: str, checkout: pathlib.Path, branch: str = "", ext: Extension = DEFAULT_EXTENSION) -> pathlib.Path:
    import contextlib
    import fcntl
    import tempfile

    path = state(ext) / "projects.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.parent.resolve() / (path.name + ".lock")
        with open(str(lock_path), "a") as lock_handle:
            fcntl.flock(lock_handle, fcntl.LOCK_EX)
            try:
                try:
                    os.lstat(path)
                except FileNotFoundError:
                    saved = {}
                except OSError as exc:
                    raise Problem(f"cannot read project registry {path}: {exc}") from exc
                else:
                    try:
                        raw = path.read_text(encoding="utf-8")
                    except (OSError, UnicodeError) as exc:
                        raise Problem(f"cannot read project registry {path}: {exc}") from exc
                    try:
                        saved = json.loads(raw)
                    except ValueError as exc:
                        raise Problem(f"invalid project registry {path}: {exc}") from exc
                    if not isinstance(saved, dict):
                        raise Problem(f"invalid project registry {path}: expected a JSON object")
                # The last entry is the newest, which names a checkout listed twice. Case makes no other project.
                saved = {name: item for name, item in saved.items() if name.lower() != repo.lower()}
                saved[repo] = {"checkout": str(checkout), "branch": branch}
                tmp = None
                try:
                    fd, raw_tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".projects.", suffix=".tmp")
                    tmp = pathlib.Path(raw_tmp)
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(json.dumps(saved, indent=2) + "\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp, path)
                    tmp = None
                except OSError as exc:
                    raise Problem(f"cannot write project registry {path}: {exc}") from exc
                finally:
                    if tmp is not None:
                        with contextlib.suppress(OSError):
                            tmp.unlink()
            finally:
                fcntl.flock(lock_handle, fcntl.LOCK_UN)
    except (OSError, RuntimeError) as exc:
        raise Problem(f"cannot lock project registry {path}: {exc}") from exc
    return path


_GIT_PLACES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
               "GIT_ALTERNATE_OBJECT_DIRECTORIES")


def git_env() -> dict:
    """The environment for a git command. Inside a git hook these variables name the repository of the hook, and git
    would read that one whatever folder it is told to run in."""
    return {k: v for k, v in os.environ.items() if k not in _GIT_PLACES}


def git(cwd, *args, timeout: int = 30) -> str:
    """Output of a git command, or '' when it fails. Never raises: a missing clone is not an error for an index."""
    import subprocess  # here, not at the top: most commands never run git
    try:
        out = subprocess.run(["git", "-C", str(cwd), "-c", "core.quotepath=off", *args],
                             capture_output=True, timeout=timeout, env=git_env())
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.decode("utf-8", "replace") if out.returncode == 0 else ""


def top_of(folder):
    """The top folder of the git checkout that holds a folder, or None. Does not start git."""
    folder = pathlib.Path(folder)
    for one in (folder, *folder.parents):
        try:
            if (one / ".git").exists():
                return one
        except OSError:
            continue
    return None


def _git_folder(top: pathlib.Path):
    """The git folder of a checkout. Follows the `.git` file of a linked worktree to the folder all worktrees share."""
    dot = top / ".git"
    if dot.is_dir():
        return dot
    m = re.match(r"gitdir: (.+)", dot.read_text(encoding="utf-8", errors="replace"))
    if not m:
        return None
    gitdir = (top / m.group(1).strip()).resolve()
    common = gitdir / "commondir"
    if common.is_file():
        gitdir = (gitdir / common.read_text(encoding="utf-8", errors="replace").strip()).resolve()
    return gitdir


def _registered(ext: Extension = DEFAULT_EXTENSION) -> dict:
    """{top folder: owner/repo} of the registered checkouts. Of two names for one folder, the one given last."""
    out = {}
    for repo, item in projects(**given(ext)).items():
        if item["checkout"]:
            try:
                out[item["checkout"].resolve()] = repo
            except (OSError, RuntimeError):     # RuntimeError: a symlink loop on Python 3.9
                continue
    return out


def repo_of(checkout, ext: Extension = DEFAULT_EXTENSION) -> str:
    """owner/repo of a checkout: the name it was registered with (also for its linked worktrees), else from its
    remotes (`upstream` first, then `origin`). Outside any git checkout, the name of a registered folder around it.
    Then what an extension says. '' when none matches.
    Reads the git files without starting git: this runs on every question asked from a checkout."""
    try:
        here = pathlib.Path(checkout).resolve()
    except (OSError, RuntimeError):
        return ""
    known, top, shared, config = _registered(ext), top_of(here), None, ""
    around = [folder for folder in (here, *here.parents) if folder in known]        # the closest one first
    if top:
        # A repository of its own inside a registered checkout, such as a submodule, is not that project.
        if around and (around[0] == top or top in around[0].parents):
            return known[around[0]]
        try:
            shared = _git_folder(top)
            if shared and shared.name == ".git" and shared.parent in known:
                return known[shared.parent]
            config = (shared / "config").read_text(encoding="utf-8", errors="replace") if shared else ""
        except (OSError, RuntimeError):
            pass
    remotes = dict(re.findall(r'(?msi)^\[remote "([^"]+)"\][^\n]*\n(.*?)(?=^\[|\Z)', config))
    for remote in ("upstream", "origin"):
        url = re.search(r'(?mi)^\s*url\s*=\s*"?([^\s"]+)', remotes.get(remote, ""))
        m = re.search(r"[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url.group(1)) if url else None
        if m:
            return m.group(1)
    if around and not top:       # a nameless repository is not the project around it
        return known[around[0]]
    return (ext.resolve_repo_fallback(here) if ext.resolve_repo_fallback else None) or ""


def from_top(repo: str, path: str, ext: Extension = DEFAULT_EXTENSION) -> str:
    """An absolute path as the project names it, from the top folder of its checkout. Others are taken as given, also
    a path in another project's checkout or in a repository of its own inside this one."""
    if not os.path.isabs(path):
        return path
    folder, name = os.path.split(path)
    folder = os.path.realpath(folder)
    checkouts = {key: os.path.realpath(item["checkout"]) for key, item in projects(**given(ext)).items() if item["checkout"]}
    roots = [root for key, root in checkouts.items() if key.lower() == repo.lower()]
    top = top_of(folder)
    owner = repo_of(top, ext) if top else ""
    # Also a linked worktree, which is not registered. A checkout with two names is found by either.
    if owner and (owner.lower() == repo.lower() or checkouts.get(owner) in roots):
        roots.append(str(top))
    full = os.path.join(folder, name)
    around = [root for root in roots if full.startswith(root.rstrip(os.sep) + os.sep)]
    root = max(around, key=len, default="")
    return path if not root or (top and len(str(top)) > len(root)) else os.path.relpath(full, root)
