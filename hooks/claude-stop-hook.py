#!/usr/bin/env python3
"""GLaDOS Claude Code Stop-hook — refuse to end a session mid-run.

The compiled epilogue is an LLM promise kept at ~90% context; this hook is its
mechanical backstop. It refuses session end while a run is in flight
(`.glados/runs/current` or `.glados/runs/stack` exists) and its record is not
saved to the `glados/ledger` branch, where every run's record and step
artifacts live (never on a work branch). `stack` lists every run in flight,
and each listed record, with its step artifacts, must be on the ledger as it
is on disk, under exactly the name the marker gives, as a regular file (a
directory or a link to one or to nothing is no record). With `current` set
and no stack line (no stack file, or an empty one), nothing says which runs
enclose it, so any file under .glados/runs/ not saved blocks too. A marker
or a directory there that cannot be read blocks, since it hides which runs
are in flight. An abandoned run is released by deleting both markers.

Wire it in `.claude/settings.json`:

    {
      "hooks": {
        "Stop": [
          { "hooks": [
            { "type": "command",
              "command": "\\"$(command -v python || command -v python3)\\" .glados/hooks/claude-stop-hook.py" }
          ] }
        ]
      }
    }

The command picks ONE interpreter and runs the hook once: `python` where
there is one (Windows, and every install that worked before), else
`python3` (macOS, and Debian or Ubuntu without `python-is-python3`, where a
bare `python` command fails to start, and a hook that cannot start is a
non-blocking error: the guard would not run and the session would end).
Claude Code runs a hook command in a shell (the POSIX shell, Git Bash on
Windows), which is what `command -v` needs. Where the hook runs from
PowerShell instead, use `python .glados/hooks/claude-stop-hook.py`.

Protocol (Claude Code Stop hook): reads a JSON event on stdin; to block the
stop, prints {"decision": "block", "reason": "..."} and exits 0. The guard is
conditional on the in-flight marker, so ordinary sessions end freely.

A hook that blocks forever strands a session that runs for days with nobody
watching, for instance when a ledger save keeps failing (a push that cannot
reach the remote). So the hook can always be got past, in three ways:

- `stop_hook_active`. Claude Code sets `"stop_hook_active": true` in the event
  when the session is already continuing because a Stop hook blocked the
  previous stop. The hook never blocks such a stop. It still runs the check
  and, with a run unfinished, lets the stop through LOUDLY (see below). So
  within one stop the hook blocks at most once, and that one block is a real
  chance: the agent is told which records are unsaved and how to save them
  (or to abandon the run) and keeps working. Passing unconditionally on
  `stop_hook_active` is what makes the hook unable to loop; the bound in the
  next item covers the stops that do not carry it (an older Claude Code that
  never sets it, or a new stop after the user or a scheduler restarts the
  session). Only a real `true` counts: anything else (a string, a missing
  key) reads as not active, and the hook blocks, as it did before.
- Bounded attempts. The hook blocks at most 3 times per session (the event's
  `session_id`), or `GLADOS_STOP_HOOK_MAX_BLOCKS` times: a whole number, 0
  or more; anything else (not a number, negative) means 3. The next stop is
  let through loudly. The count is the number of blocks since the last stop
  that found nothing unsaved, so a session that ran two runs gets a fresh
  allowance for the second. It is kept in a small file per project and
  session id in a directory of the user's own: `$XDG_RUNTIME_DIR/
  glados-stop-hook/` when that is set, else `glados/stop-hook` under
  %LOCALAPPDATA% on Windows, else `~/.cache/glados/stop-hook/`
  (`GLADOS_STOP_HOOK_STATE_DIR` names another, for tests and unusual
  setups). It is never under `.glados/runs/`, where it would be a file the
  guard could find unsaved and `ledger save` would carry, and never in a
  shared temp directory, where another local user could plant a link. The
  directory is made with mode 0700, and the hook trusts it only if it is
  no link, is owned by this user and is not writable by group or others
  (on Windows only the no-link check exists; the per-user location is what
  protects it). The count is opened without following a link and must be a
  regular file of this user's, and it is stored by writing a new file and
  moving it over the old, so no write goes through a link. A count that is
  not there yet reads as 0, so the hook blocks before the limit, as always,
  and so does one holding no number. A count the hook cannot trust (an
  unsafe directory, or a file that exists but cannot be read, or is a link,
  or is not this user's) cannot bound anything, and neither can one that
  cannot be stored, so then the hook does not block (loudly): a guard that
  cannot count must not be allowed to block forever. An event with no usable
  `session_id` counts under one shared name for the project.
  Two assumptions are stated, not coded. Claude Code runs a session's
  Stop hooks one at a time, so the count's read then write is not
  locked: runs of the hook that overlap for one session could block
  more than the limit before one lets the stop through. And the state
  directory's parents are trusted: the checks cover the directory
  itself, so a GLADOS_STOP_HOOK_STATE_DIR under a directory another
  user can write is not safe.
- Kill switch. `GLADOS_STOP_HOOK=off` (also `0`, `false` or `no`, in any
  case) makes the hook exit 0 at once, before it reads the event or runs
  git. Any other value, or none, leaves it on. This is for the person who
  starts the session; the agent has no reason to set it.

"Loudly" is a stop the hook lets through with a run unfinished. It prints
{"systemMessage": "..."} on stdout, which Claude Code shows to the user as a
warning, and the same text on stderr (the hook log). The message names the
run records that are not saved and how to save or abandon the run, the text
a block carries. A stop with nothing unsaved prints nothing.

Dependency-free; Python 3.10+.
"""

import hashlib
import json
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path


# The way out for an abandoned run. Either marker alone keeps the guard on
# (a stack without current is still in flight), so naming one would leave an
# agent that follows the hint blocked with the same message.
ABANDON = "delete both .glados/runs/current and .glados/runs/stack."
RUNS = ".glados/runs"
LEDGER = "glados/ledger"
# Files directly under .glados/runs/ that never leave the working tree.
LOCAL_ONLY = ("current", "stack", ".gitignore")


def _python() -> str:
    """The command that starts Python in the save hint: the name of the
    interpreter running this hook when that is `python` or `python3` (it is
    on the PATH by that name, since the hook's command found it there). An
    absolute path to any other name (a versioned or venv interpreter,
    python3.12) is used as that path, quoted for a POSIX shell. Anything
    else gets the pick the settings.json command makes. A fixed `python`
    failed on a machine with only `python3`, and cost the agent its chance
    to save."""
    exe = sys.executable or ""
    name = exe.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name.endswith(".exe"):
        name = name[:-4]
    if name in ("python", "python3"):
        return name
    if os.path.isabs(exe):
        return shlex.quote(exe)
    return '"$(command -v python || command -v python3)"'


SAVE = f"{_python()} .glados/glados.py ledger save"
# The plugin's own CLI, beside this hook in a plugin install (bin/glados.py).
PLUGIN_CLI = Path(__file__).resolve().parent.parent / "bin" / "glados.py"


def _save(root: Path) -> str:
    """The save command for this repo: its own .glados/glados.py when it has
    one; in a plugin-only repo, which has none, the plugin's bin/glados.py by
    its absolute path (quoted for a POSIX shell, as the hint is run there).
    With neither, the documented .glados/glados.py form. Never raises."""
    try:
        if os.path.isfile(_os_path(root / ".glados" / "glados.py")):
            return SAVE
        if os.path.isfile(_os_path(PLUGIN_CLI)):
            return f"{_python()} {shlex.quote(PLUGIN_CLI.as_posix())} ledger save"
    except (OSError, ValueError):
        pass
    return SAVE


# Environment: the kill switch, and the bound on blocks per session.
KILL_SWITCH = "GLADOS_STOP_HOOK"
STATE_DIR_ENV = "GLADOS_STOP_HOOK_STATE_DIR"
OFF_VALUES = ("off", "0", "false", "no")
MAX_BLOCKS_ENV = "GLADOS_STOP_HOOK_MAX_BLOCKS"
DEFAULT_MAX_BLOCKS = 3
# How the block message ends, before ABANDON.
def _finish(root: Path) -> str:
    return (f"Finish the epilogue — save it ({_save(root)}) — or, if the run "
            "is abandoned, ")


def _max_blocks() -> int:
    """How many times one session may be blocked: GLADOS_STOP_HOOK_MAX_BLOCKS
    when it is a whole number of 0 or more, else the default. Never raises."""
    try:
        n = int(os.environ.get(MAX_BLOCKS_ENV, "").strip())
    except ValueError:
        return DEFAULT_MAX_BLOCKS
    return n if n >= 0 else DEFAULT_MAX_BLOCKS


def _state_dir(use_override: bool = True):
    """The directory that holds the block counts, or None when there is no
    place to put one. Per user, never a shared one such as /tmp, where
    another local user could plant a link in it: GLADOS_STOP_HOOK_STATE_DIR
    (for tests and unusual setups), else $XDG_RUNTIME_DIR, else
    %LOCALAPPDATA% on Windows, else ~/.cache."""
    try:
        override = os.environ.get(STATE_DIR_ENV, "") if use_override else ""
        if override:
            return Path(override)
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        if runtime and os.path.isabs(runtime):
            return Path(runtime) / "glados-stop-hook"
        if os.name == "nt":
            local = os.environ.get("LOCALAPPDATA", "")
            base = Path(local) if local else Path.home() / "AppData" / "Local"
            return base / "glados" / "stop-hook"
        return Path.home() / ".cache" / "glados" / "stop-hook"
    except (RuntimeError, OSError, ValueError):
        return None     # no home directory to be found


def _euid():
    """This user's id, or None where there are no user ids (Windows)."""
    return os.geteuid() if hasattr(os, "geteuid") else None


def _safe_dir(path: Path, create: bool) -> bool:
    """Whether ``path`` is a directory only this user can write, created
    with mode 0700 when asked: not a link, owned by this user, and not
    writable by group or others. On Windows there is no owner or mode to
    ask of a directory the same way: what is checked there is that it is
    a directory and no link or junction, under the per-user %LOCALAPPDATA%,
    which only this user (and administrators) can write by default."""
    try:
        if create:
            os.makedirs(path, mode=0o700, exist_ok=True)
        st = os.lstat(path)
    except (OSError, ValueError):
        return False
    if _is_link(st) or not stat.S_ISDIR(st.st_mode):
        return False
    uid = _euid()
    if uid is not None and (st.st_uid != uid or st.st_mode & 0o022):
        return False
    return True


def _canonical(path) -> str:
    """One spelling per directory: the real path (links resolved), in the
    platform's case (Windows and its separators fold; POSIX keeps case).
    Two spellings of the same directory share one block count; keyed on the
    spelling, an uppercased cwd on Windows started a fresh count, and a clean
    stop under one spelling cleared the other's. Never raises."""
    try:
        return os.path.normcase(os.path.realpath(_os_path(str(path))))
    except (OSError, ValueError):
        return os.path.normcase(str(path))


def _inside(child, parent) -> bool:
    """Whether ``child`` is ``parent`` or under it, asked of the file system:
    each existing directory on ``child``'s way up is compared with ``parent``
    by identity (device and inode, or Windows file index), so another case on
    a case-insensitive disk (macOS, Windows) or a link to it still counts. A
    ``parent`` not there yet is compared by its canonical spelling. Never
    raises."""
    want, have = _canonical(parent), _canonical(child)
    try:
        if os.path.commonpath([have, want]) == want:
            return True
    except ValueError:      # different drives, or a mix of kinds
        pass
    try:
        top = os.stat(_os_path(str(parent)))
    except (OSError, ValueError):
        return False
    here = Path(os.path.abspath(str(child)))
    for step in (here, *here.parents):
        try:
            st = os.stat(_os_path(str(step)))
        except (OSError, ValueError):
            continue
        if (st.st_dev, st.st_ino) == (top.st_dev, top.st_ino):
            return True
    return False


def _count_file(root: Path, event):
    """Where this session's block count lives, or None: a per-user directory,
    never the work tree (a file under .glados/runs/ is one the guard may find
    unsaved, and `ledger save` would carry it). A state directory inside this
    repo's .glados/ is never used: an override there gives way to the
    per-user default, and a default there too (an odd XDG_RUNTIME_DIR) means
    no place (None). One file per project (by its canonical path, see
    _canonical) and session id, named by a hash so no id can make an odd file
    name. An event with no usable session_id shares one name. Nothing is
    touched here."""
    glados = root / ".glados"
    base = None
    for use_override in (True, False):
        candidate = _state_dir(use_override)
        if candidate is not None and not _inside(candidate, glados):
            base = candidate
            break
    if base is None:
        return None
    sid = event.get("session_id") if isinstance(event, dict) else None
    sid = sid if isinstance(sid, str) and sid else "no-session"
    key = hashlib.sha256(f"{_canonical(root)}\0{sid}".encode(
        "utf-8", "surrogatepass")).hexdigest()[:24]
    return base / key


# Where the platform has it, a counter that is a link is refused at open.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# And a count that is a FIFO must not make the open wait for a writer.
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _own_file(fd: int) -> bool:
    """Whether an open file is a regular file of this user's."""
    st = os.fstat(fd)
    uid = _euid()
    return stat.S_ISREG(st.st_mode) and (uid is None or st.st_uid == uid)


def _read_count(path: Path):
    """Blocks so far: 0 when there is no count yet (or it holds no number),
    so the hook blocks before the limit as it always did; None when it
    cannot be trusted: the directory is not safe, or the count exists but
    cannot be read, is a link, or is not this user's regular file. The hook
    then cannot bound its blocks and lets the stop through."""
    if not _safe_dir(path.parent, create=False):
        # Never made yet is no count; one made unsafely is not trusted.
        return 0 if not _present(path.parent) else None
    try:
        if _is_link(os.lstat(path)):
            return None
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError):
        return None
    try:
        if not _own_file(fd):
            return None
        data = os.read(fd, 64)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        n = int(data.decode("ascii").strip())
    except ValueError:
        return 0
    return n if n > 0 else 0


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte, or raise. os.write may write fewer bytes than asked
    (a full disk, a signal): taken as done, a count of 10 written as "1"
    read back as 1, and the hook could block again past its limit."""
    while data:
        n = os.write(fd, data)
        if n <= 0:
            raise OSError("the block count was not written")
        data = data[n:]


def _write_count(path: Path, n: int) -> bool:
    """Whether the count was stored. Never raises, and never writes through
    a link: it is written to a new file of its own, made without following
    a link, written in full and flushed to disk, then moved over the count,
    which replaces whatever stands there (a link included) instead of
    opening it. Any failure before the move leaves the old count as it was
    and returns False, so the caller takes its warning path."""
    if not _safe_dir(path.parent, create=True):
        return False
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
                     0o600)
        try:
            _write_all(fd, str(n).encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except (OSError, ValueError):
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
    return True


def _reset_count(path):
    """Forget the count (a stop found nothing unsaved). Only in a safe
    directory, and a link there is removed, never followed. Returns None
    when the count is gone (or never was), else why it could not be removed:
    a count left behind would give the next run in this session a spent
    allowance without a word, so the caller says so."""
    if path is None:
        return None
    if not _safe_dir(path.parent, create=False):
        # Never made is nothing to reset; one that is there but unsafe (a
        # link, another user's, writable by others) is left alone, and said.
        if not _present(path.parent):
            return None
        return ("its directory is not safe to change: a link, not this "
                "user's, or writable by others")
    try:
        os.unlink(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        return f"{type(e).__name__}: {e.strerror or e}"
    return None


def _let_through(why: str, reason: str) -> int:
    """Allow the stop, loudly: the user sees what is left unfinished."""
    message = (f"GLaDOS stop hook: letting this session end with a run "
               f"unfinished ({why}). {reason}")
    json.dump({"systemMessage": message}, sys.stdout)
    print(message, file=sys.stderr)
    return 0


def _repo_root(cwd: str) -> Path:
    # A cwd that is no directory (one decoded wrongly, or since removed)
    # would read both markers as absent and let the session end: fall back
    # to the process's working directory, where Claude Code runs the hook.
    if cwd and os.path.isdir(_os_path(cwd)):
        return Path(cwd)
    return Path.cwd()


def _git(root: Path, *args, stdin: str = "") -> str:
    # surrogateescape both ways: a file name that is not UTF-8 (Linux holds
    # any bytes) reaches git as its own bytes and comes back as the same
    # string, where replacement made a name git could not find and a
    # ledger path that matched no file, so the guard blocked forever.
    try:
        # core.longpaths: Git for Windows opens a path of 260 characters
        # or more only with it ("Filename too long" otherwise), and
        # hash-object then failed for every file; elsewhere it is ignored.
        out = subprocess.run(["git", "-C", str(root), "-c",
                              "core.longpaths=true", *args], input=stdin,
                             capture_output=True, text=True,
                             encoding="utf-8", errors="surrogateescape",
                             timeout=20)
        return out.stdout if out.returncode == 0 else ""
    except (OSError, ValueError, subprocess.SubprocessError):
        # ValueError: a name no codec writes (a lone surrogate on Windows).
        # Nothing is shown saved, so the guard blocks.
        return ""


def _present(path: Path) -> bool:
    """Whether a marker exists, asked of the file itself (lstat), so a marker
    that is a link to nothing is there, and then unreadable. One whose
    presence cannot be checked (a permission error on .glados/runs/) counts
    as there too. Path.exists() will not do: from Python 3.13 it reads any
    error as absent, and a guard that crashes fails OPEN; either way the
    session would end."""
    try:
        os.lstat(_os_path(path))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):
        return True
    return True


def _os_path(path) -> str:
    """``path`` as the guard hands it to the OS. On Windows that is its
    \\\\?\\ form: with LongPathsEnabled at 0, Windows' default, a path of
    260 characters or more (a step artifact deep under `<stem>.evidence/`)
    is reported as no such file, so the guard walked past it and let the
    session end with it unsaved. The \\\\?\\ form has no such limit, and
    names each entry exactly as its directory lists it."""
    text = os.fspath(path)
    if os.name != "nt" or text.startswith(("\\\\?\\", "\\\\.\\")):
        return text
    try:
        text = os.path.abspath(text)
    except ValueError:      # a NUL in it: no file has that name
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _marker_lines(path: Path):
    """The non-empty lines of a marker file, or None when it cannot be read.

    Never raises: a guard that crashes fails OPEN. The agent writes these
    files with whatever its shell does, so a UTF-8 BOM (and, from Windows
    PowerShell 5.1 redirection, UTF-16) is normal, and a BOM left on a line
    would make a saved record look unsaved forever.

    A marker is a regular file. Reading a FIFO waits for a writer that may
    never come, and a link to a device such as /dev/zero never ends: the
    host kills a guard that does not answer, a non-blocking error, so the
    session ended. Anything else cannot be read, and blocks."""
    try:
        if not stat.S_ISREG(os.stat(_os_path(path)).st_mode):
            return None
        with open(_os_path(path), "rb") as f:
            data = f.read()
    except (OSError, ValueError):
        return None
    codec = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    try:
        text = data.decode(codec)
    except ValueError:
        return None
    if "\0" in text:
        # Half UTF-8, half UTF-16 (PowerShell 5.1's Set-Content, then
        # `>>`) decodes to names full of NULs: no record has one.
        return None
    lines = (line.replace("\ufeff", "").strip() for line in text.splitlines())
    return [line for line in lines if line]


def in_flight_records(root: Path):
    """(refs, sweep): the records of every run in flight, outermost first,
    and whether every file under .glados/runs/ that is not saved counts as
    well; None when no run is in flight.

    `.glados/runs/stack` lists them: every run writes it, its last line
    equal to `current`, and a nested run (build-feature runs plan-feature
    inside itself) pushes onto it, so an outer run stays guarded while an
    inner one runs and after it ends. A `current` the stack does not list
    is still checked. With `current` set and no stack line (no stack file,
    from a preamble that predates it or deleted by hand, or an empty one),
    nothing says which runs enclose it, so every file not saved counts,
    as 918f16a's dirty check did; so it does behind an unreadable marker."""
    runs = root / RUNS
    stack, marker = runs / "stack", runs / "current"
    has_stack, has_current = _present(stack), _present(marker)
    if not has_stack and not has_current:
        return None  # no run in flight — never block ordinary sessions
    stack_lines = _marker_lines(stack) if has_stack else []
    refs = list(stack_lines or [])
    if not has_current:
        # A stack with no current: still in flight unless the stack is empty.
        # An unreadable stack is in flight (unreadable_markers blocks on it).
        if stack_lines is None:
            return [], True
        return (refs, False) if refs else None
    for ref in (_marker_lines(marker) or [])[:1]:
        if ref not in refs:
            refs.append(ref)
    # An empty `current` is still a run in flight; an unreadable one blocks.
    return refs, not stack_lines


def unreadable_markers(root: Path) -> list:
    """The markers that exist but cannot be read or decoded. Such a marker
    hides which runs are in flight, so no run on it can be shown saved: it
    blocks, where reading it as no record at all let the session end with
    an outer run's record unsaved, or a run's record not yet written."""
    runs = root / RUNS
    return [f"{RUNS}/{name}" for name in ("stack", "current")
            if _present(runs / name) and _marker_lines(runs / name) is None]


def _prefix(root: Path) -> str:
    """``root``'s directory inside its repository, with a trailing '/' ('' at
    the top level). A project in a subdirectory (a monorepo package) keeps
    its records in its own .glados/runs/, and `ledger save` puts them on the
    ledger under this prefix; git reads --full-tree paths and
    hash-object --stdin-paths from the top level, whatever the cwd."""
    return _git(root, "rev-parse", "--show-prefix").rstrip("\r\n")


def _ledger_blobs(root: Path, prefix: str) -> dict:
    """path (from ``root``) -> every blob the ledger holds for it, on the
    local glados/ledger branch and on each remote's copy this clone has
    fetched."""
    refs = ["refs/heads/" + LEDGER]
    refs += [r for r in _git(root, "for-each-ref", "--format=%(refname)",
                             "refs/remotes").split()
             if r.endswith("/" + LEDGER)]
    blobs: dict = {}
    for ref in refs:
        out = _git(root, "ls-tree", "-r", "-z", "--full-tree", ref, "--",
                   prefix + RUNS)
        for rec in out.split("\0"):
            meta, _, path = rec.partition("\t")
            parts = meta.split()
            if len(parts) == 3 and parts[1] == "blob" and \
                    path.startswith(prefix):
                blobs.setdefault(path[len(prefix):], set()).add(parts[2])
    return blobs


def _listing(path: Path, unlistable: list) -> list:
    """A directory's entries, sorted. One that cannot be listed goes in
    ``unlistable``: nothing in it can be shown saved, so it blocks, where
    the error used to crash the guard (a non-blocking error to both
    hosts)."""
    try:
        with os.scandir(_os_path(path)) as it:
            return sorted(path / entry.name for entry in it)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        unlistable.append(path)
        return []


# A junction's reparse tag (winnt.h). CPython's stat module defines
# IO_REPARSE_TAG_MOUNT_POINT on Windows alone, and only a Windows stat result
# has st_reparse_tag, so both are read with a default: read bare, the
# constant raised AttributeError on Linux and macOS at the first entry
# walked, and the guard crashed open.
JUNCTION = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _is_link(st) -> bool:
    """A symbolic link, or a Windows junction, which lstat reports as a
    directory: walked into, a junction back to .glados/runs/ looped until
    the path grew too long or, with long paths on, until Python's recursion
    limit crashed the guard open."""
    return stat.S_ISLNK(st.st_mode) or \
        getattr(st, "st_reparse_tag", 0) == JUNCTION


def _walk(entry: Path, unlistable: list) -> list:
    """Every file at or under ``entry``, walked by hand: rglob skips a
    directory it cannot read without a word. A link is never followed into
    a directory. A link to a file counts as one; os.path.isfile answers
    False for one whose target cannot be reached, where Path.is_file()
    raised on Python 3.10 to 3.12 (a link into a directory this user may
    not search; on Windows a junction to a directory it was denied) and
    the guard crashed open.

    ``entry`` was just listed by its directory, so one that cannot be
    looked at now, even as no such file (on Windows, what a path too long
    for the OS reads as), goes in ``unlistable`` and blocks: skipped, it
    let the session end with that file unsaved."""
    try:
        st = os.lstat(_os_path(entry))
    except (OSError, ValueError):
        unlistable.append(entry)
        return []
    if _is_link(st):
        return [entry] if os.path.isfile(_os_path(entry)) else []
    if stat.S_ISDIR(st.st_mode):
        return [f for child in _listing(entry, unlistable)
                for f in _walk(child, unlistable)]
    return [entry] if stat.S_ISREG(st.st_mode) else []


def _not_a_record(entry: Path):
    """What the entry under a record's name is instead of a record, or None
    when it is one: a regular file, once links are followed. A directory, or
    a link to one or to nothing, holds no record to check, and counting it
    as the record let a run end with none."""
    try:
        mode = os.stat(_os_path(entry)).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return "a link to nothing"
    except (OSError, ValueError):
        return "an entry that cannot be read"
    if stat.S_ISREG(mode):
        return None
    if not stat.S_ISDIR(mode):
        return "not a regular file"
    try:
        linked = _is_link(os.lstat(_os_path(entry)))
    except OSError:
        linked = False
    return "a link to a directory" if linked else "a directory"


def _files_to_check(root: Path, refs, sweep: bool):
    """(files, missing, not_records, unlistable): the repo-relative files
    each in-flight run owns (its record and its step artifacts,
    `<record-stem>.*`), and with ``sweep`` every file under .glados/runs/
    except the markers and the files this branch tracks unchanged (records
    committed before they moved to the ledger); the records a marker names
    that are not on disk under exactly that name; (path, what it is) for
    each record name whose entry is no record (_not_a_record); and the
    directories that could not be listed."""
    runs = root / RUNS
    unlistable: list = []
    entries = _listing(runs, unlistable)
    files, missing = [], []
    if sweep:
        tracked = set(_git(root, "ls-files", "-z", "--", RUNS).split("\0"))
        # --relative: from ``root``, as ls-files and `rel` are, not from
        # the top level, for a project in a subdirectory.
        changed = set(_git(root, "diff", "--name-only", "--relative", "-z",
                           "HEAD", "--", RUNS).split("\0"))
        for entry in entries:
            if entry.name in LOCAL_ONLY:
                continue
            for f in _walk(entry, unlistable):
                rel = f.relative_to(root).as_posix()
                if rel not in tracked or rel in changed:
                    files.append(rel)
    names = {entry.name: entry for entry in entries}
    not_records: list = []
    for ref in refs:
        name = Path(ref).name
        stem = name[:-3] if name.endswith(".md") else name
        # Exactly that name. On Windows and macOS `Outer.md` (on Windows,
        # `outer.md.` too) opens outer.md, but no entry below matches it,
        # so the run would be checked as having no files at all.
        if name not in names:
            missing.append(f"{RUNS}/{name}")
        elif (what := _not_a_record(names[name])) is not None:
            not_records.append((f"{RUNS}/{name}", what))
        for entry in entries:
            if entry.name == name or entry.name.startswith(stem + "."):
                files += [f.relative_to(root).as_posix()
                          for f in _walk(entry, unlistable)]
    shown = sorted({p.relative_to(root).as_posix() for p in unlistable})
    return (sorted(set(files)), missing, list(dict.fromkeys(not_records)),
            shown)


def _hashes(root: Path, prefix: str, files: list, unreadable: list) -> dict:
    """path -> the blob `git add` would make of each file. git stops at the
    first file it cannot read (a permission error, a lock, a path too long
    for it), which answered nothing for any file, and every file was then
    listed as not saved: each is then asked alone, and one git cannot read
    goes in ``unreadable``, to be named."""
    if not files:
        return {}
    shas = _git(root, "hash-object", "--stdin-paths",
                stdin="".join(prefix + f + "\n" for f in files)).split()
    if len(shas) == len(files):
        return dict(zip(files, shas))
    hashes = {}
    for f in files:
        sha = _git(root, "hash-object", "--stdin-paths",
                   stdin=prefix + f + "\n").split()
        if len(sha) == 1:
            hashes[f] = sha[0]
        else:
            unreadable.append(f)
    return hashes


def in_flight_without_record(root: Path):
    """Return a reason string if a run is unfinished, else None (allow)."""
    found = in_flight_records(root)
    if found is None:
        return None
    refs, sweep = found

    # A run's trail is saved when every file it owns is on the ledger as it
    # is on disk, compared by the blob `git add` would make of it. Behind an
    # unreadable marker every file under .glados/runs/ is listed.
    unreadable = unreadable_markers(root)
    files, missing, not_records, unlistable = _files_to_check(
        root, refs, sweep or bool(unreadable))
    prefix = _prefix(root)
    ledger = _ledger_blobs(root, prefix)
    hashes = _hashes(root, prefix, files, unlistable)
    absent = list(dict.fromkeys(m for m in missing if m not in ledger))
    # A record name whose entry is no record is unsaved, whatever the
    # ledger holds under it: the run has no record on disk to save.
    unsaved = sorted(set(f for f in files
                         if hashes.get(f) not in ledger.get(f, ()))
                     | set(absent) | {path for path, _ in not_records})
    if unreadable or unlistable:
        problems = ([" and ".join(unreadable) + " cannot be read or "
                     "decoded as UTF-8 or UTF-16 text"] if unreadable else [])
        problems += ([" and ".join(unlistable) + " cannot be listed or read"]
                     if unlistable else [])
        fixes = ([f"rewrite {'them' if len(unreadable) > 1 else 'it'} "
                  "as text (stack: each run's record filename, "
                  "one per line, outermost first; current: the innermost "
                  "one's)"] if unreadable else [])
        fixes += ([f"give this user read access to {RUNS}/ and all in it"]
                  if unlistable else [])
        fixes.append(f"save every record ({_save(root)})")
        fix = (", ".join(fixes[:-1]) + (", and " if len(fixes) > 2 else
                                        " and ") + fixes[-1])
        listed = (f"; not saved to the {LEDGER} branch: "
                  + ", ".join(unsaved)) if unsaved else ""
        return ("A GLaDOS run is in flight, but " + "; ".join(problems)
                + ", so which runs are in flight, and whether each one's "
                "record is saved, is unknown" + listed + ". "
                + fix[0].upper() + fix[1:] + "; or, if the run is "
                "abandoned, " + ABANDON)
    if not unsaved:
        return None
    reason = ("A GLaDOS run is in flight (.glados/runs/current or "
              ".glados/runs/stack is set; the stack lists every run in "
              "flight, outermost first) but its run record is not saved to "
              f"the {LEDGER} branch: " + ", ".join(unsaved) + ".")
    if absent:
        reason += (" A marker names " + ", ".join(absent) + ", but no file "
                   "has exactly the name: write that record, or correct "
                   "the marker line to the file's name, case included.")
    for path, what in not_records:
        reason += (f" {path} is {what}, not a record file: put the record "
                   "file there under that name, or correct the marker line "
                   "to the record's name.")
    return reason + " " + _finish(root) + ABANDON


def main() -> int:
    # The kill switch comes first: nothing is read, nothing is run.
    if os.environ.get(KILL_SWITCH, "").strip().lower() in OFF_VALUES:
        return 0
    # Claude Code writes the event in UTF-8. Read as text, stdin decodes in
    # the locale's codec, the ANSI code page on Windows until Python 3.15:
    # a cwd with an ë in it became a path that does not exist, and the
    # guard allowed. json.loads finds UTF-8 (BOM or not), -16 or -32 in
    # the bytes themselves.
    try:
        event = json.loads(sys.stdin.buffer.read())
    except (ValueError, OSError, AttributeError):
        event = {}
    # Valid JSON that is not an object (null, a list), or a cwd that is
    # not text, crashed here: exit 1 is a non-blocking error, so the
    # session ended. Fall back to the process cwd, as for no cwd.
    cwd = event.get("cwd") if isinstance(event, dict) else None
    root = _repo_root(cwd if isinstance(cwd, str) else "")
    counter = _count_file(root, event)
    reason = in_flight_without_record(root)
    if not reason:
        failed = _reset_count(counter)
        if failed:
            # The stop is allowed (nothing is unsaved); the user hears that the
            # next run here may be blocked fewer times than the limit, and why.
            message = (f"GLaDOS stop hook: could not reset its block count at "
                       f"{counter} ({failed}). The next run in this session "
                       f"may be blocked fewer than {MAX_BLOCKS_ENV} times; "
                       "delete that file to restore the full allowance.")
            json.dump({"systemMessage": message}, sys.stdout)
            print(message, file=sys.stderr)
        return 0
    # A stop that is already the result of this hook's block is never
    # blocked again: the agent has had its chance.
    if isinstance(event, dict) and event.get("stop_hook_active") is True:
        return _let_through("the stop already follows a block", reason)
    # A count that cannot be trusted (no safe place for it, or one that
    # exists and cannot be read) cannot bound the blocks, so the stop goes
    # through. A count that is only not there yet reads as 0.
    blocked = None if counter is None else _read_count(counter)
    if blocked is None:
        return _let_through("its block count cannot be read safely", reason)
    limit = _max_blocks()
    if blocked >= limit:
        return _let_through(f"blocked {blocked} time(s) already, the limit "
                            f"({MAX_BLOCKS_ENV}={limit})", reason)
    # Count the block before making it, for the same reason.
    if not _write_count(counter, blocked + 1):
        return _let_through("its block count cannot be stored safely", reason)
    json.dump({"decision": "block", "reason": reason}, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
