# GLaDOS run-record hooks

The compiled epilogue asks each run to finalize its run record and save it,
with its step artifacts, to the `glados/ledger` branch before it ends (records
never go on a work branch, so a merge request's diff is the change). That is a
promise an LLM keeps at 90% context — these host-agent hooks are the
mechanical backstop for the three runtimes that have one. All three are
**conditional on the in-flight markers** (written by the compiled preamble at
run start, popped by the compiled epilogue, never committed): they stay silent
unless a run is actually in flight, so ordinary sessions are never disturbed.

- `.glados/runs/current` holds the filename of the innermost run in flight.
- `.glados/runs/stack` lists every run in flight, one filename per line,
  outermost first; its last line equals `current`. Runs nest: build-feature
  runs plan-feature, spec-feature, implement-feature, and verify-feature
  inside itself, run-pipeline runs its built-in stages the same way, and
  run-epic runs build-feature or run-pipeline for each ticket. A nested run
  pushes its record onto the stack and its epilogue pops it, putting the
  enclosing run back into `current`.

The guards check every record the stack lists, with its step artifacts
(`<record-stem>.*`): any such file that is not on the ledger as it is on
disk (compared with the local `glados/ledger` branch and every fetched
remote copy of it) blocks the session end, and the message names it and the
command that saves it, `python .glados/glados.py ledger save` (written
with `python3` where `python3` is what runs the hook, or with the
interpreter's own path where it has another name; in a
plugin-only repo, which has no `.glados/glados.py`, run the plugin's own
`bin/glados.py ledger save`). A marker names a record by its exact file
name: one that differs in case, which still opens the file on Windows and
macOS, blocks and says so. A record is a regular file: a directory under its
name, or a link (on Windows, a junction too) to a directory or to nothing,
blocks and says what it is, whatever the ledger holds under that name. A
link to a file passes that check, but `ledger save` saves no link under
`.glados/runs/` and walks into none, so a record that is a link blocks as
not saved until the file itself replaces it (unless the ledger already
holds, under the record's name, the content it links to). A step
artifact linked to a file blocks the same way; one linked to a directory,
or to what this user cannot reach, counts as no file, as `ledger save`
walks into no link. With `current` set
and no line in `stack` (no stack file, from an install compiled before it
existed or deleted by hand, or an empty one), nothing says which runs
enclose `current`, so they check its files and every file under
`.glados/runs/` that is not saved, as the guards did before records moved to
the ledger.
`current` on its own, even empty, means a run is in flight, and so does a
`stack` with a line in it, so to release a run you have abandoned, delete
both `.glados/runs/current` and `.glados/runs/stack`.

The guards read `.glados/runs/` in the directory the agent runs in. For a
project in a subdirectory of its repository (a monorepo package), run the
agent there: the guards then look for its records on the ledger under that
subdirectory's path, which is where `ledger save` puts them.

The guards read the markers whatever encoding the agent's shell wrote them
in: a UTF-8 byte-order mark is ignored, UTF-16 (Windows PowerShell 5.1
redirection) is decoded. A marker that exists but cannot be read or
decoded (a file half UTF-8, half UTF-16, from `Set-Content` then `>>`,
counts too) hides which runs are in flight, so it blocks the session end
even when every file under `.glados/runs/` is saved, naming the marker and
any unsaved file there, until it is rewritten as text or both markers are
deleted. So does a marker that is not a regular file (a link to nothing, a
FIFO, a device such as `/dev/null`), and so does a
directory that cannot be listed (a permission error), until this user can
read it again: `.glados/runs/` itself, or a directory in it that could hold
a file the guards check (a listed run's `<record-stem>.*`, or any, with
`current` set and no line in `stack`). A file there that the guards cannot
look at, or that git cannot read (one another program holds open, say),
blocks the same way, named as one that "cannot be listed or read". On
Windows the guards and `ledger save` reach a file whose full path is 260
characters or more (a step artifact deep under `<stem>.evidence/`) even
with long paths off, Windows' default: they use its `\\?\` form and run git
with `core.longpaths`.

The guards run on Linux, macOS and Windows alike. The Gemini CLI snippet
below calls `python`, as does the `.agents/hooks.json` the Antigravity
adapter writes; where only `python3` is on the PATH (macOS, or Debian and
Ubuntu without `python-is-python3`), write `python3` there. The Claude Code
snippet picks the interpreter itself, `python` if there is one, else
`python3`, so it runs once on either kind of system. To Claude Code and
Gemini CLI a hook command that cannot start is a non-blocking error, so the
guard would not run and the session would end.

`glados.py install` vendors the guard scripts into `.glados/hooks/` in your
repo, so the wiring snippets below reference stable, repo-local paths. The
Antigravity adapter also writes `.agents/hooks.json` for you (only if that file
does not already exist).

CI `verify-ledger` is the universal backstop that exists on every runtime — the
installer vendors the check templates into `.glados/ci/` and prints the enable
stanza; the project adds the include (GitLab) or copies the workflow file into
`.github/workflows/` (GitHub). That is for a project at the repository root
only: CI enforcement is not supported for a project in a subdirectory of its
repository, where the hooks are the only mechanical check. The hooks below
are per-runtime accelerators where a blocking surface exists.

## Claude Code — Stop hook (blocks session end)

`.claude/settings.json`:

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          { "type": "command", "command": "\"$(command -v python || command -v python3)\" .glados/hooks/claude-stop-hook.py" }
        ]
      }
    ]
  }
}
```

The command is `"$(command -v python || command -v python3)"` followed by
the script: it picks one interpreter, `python` where there is one, else
`python3`, and runs the hook once. Claude Code runs a hook command in a
shell (the POSIX shell; Git Bash on Windows), which is what `command -v`
needs. If you run Claude Code's hooks from PowerShell, use
`python .glados/hooks/claude-stop-hook.py` there. An install that wired
the older `python .glados/hooks/claude-stop-hook.py` keeps working where
`python` exists; change it only on a system that has `python3` alone.

Blocks the stop with a reason (`{"decision":"block"}`) when any run in
flight (the current one, or one enclosing it on the stack) lacks a saved
record, or when a marker or `.glados/runs/` exists but cannot be read, as
above. An event it cannot parse, one that is not a JSON object, or none at
all (the hook started with no stdin) still gets the check, in the process's
working directory. The Gemini/agy guard below does the same.

### Getting past the Stop hook

A session that runs for days with nobody watching must not be held by a hook
that blocks forever (a ledger save that keeps failing, say, because the push
cannot reach the remote). The Claude Code hook can always be got past:

- **`stop_hook_active`.** Claude Code sets it to `true` in the Stop event
  when the session is already continuing because a Stop hook blocked the
  previous stop. The hook never blocks such a stop. It still runs the check,
  so with a run unfinished it lets the stop through *loudly* (below). The
  hook therefore blocks at most once within one stop, and that block is a
  real chance: the agent is told which records are not saved and how to save
  them, or to abandon the run, and keeps working. Only a real JSON `true`
  counts.
- **Bounded attempts.** The hook blocks at most 3 times per session (the
  event's `session_id`). Set `GLADOS_STOP_HOOK_MAX_BLOCKS` to change that: a
  whole number of 0 or more (0 never blocks); a value that is not a number,
  or is negative, means 3. The next stop is let through loudly. This is the
  bound for stops that do not carry `stop_hook_active` (an older Claude Code,
  or a new stop after a scheduler restarts the session). The count is the
  blocks since the last stop that found nothing unsaved, so a later run in
  the same session starts afresh. It lives in a small file in a directory of
  the user's own, never in a shared temp directory (another local user could
  plant a link there) and never in `.glados/runs/` (it would be a file the
  guard finds unsaved, and `ledger save` would carry it): `$XDG_RUNTIME_DIR/
  glados-stop-hook/` when that is set, else `glados/stop-hook` under
  `%LOCALAPPDATA%` on Windows, else `~/.cache/glados/stop-hook/`.
  `GLADOS_STOP_HOOK_STATE_DIR` names another directory, for tests and unusual
  setups. The directory is made with mode 0700, and is used only if it is no
  link, is owned by this user and is not writable by group or others (on
  Windows there is no such owner or mode check; the per-user location and the
  no-link check are what protect it). The count is opened without following
  a link and must be a regular file of this user's, and it is stored by
  writing a new file and moving it over the old one, so no write goes
  through a link. A count not there yet, or holding no number, reads as 0, so
  the hook blocks before the limit, as it always did. A count the hook cannot
  trust (an unsafe directory, or a file that exists but cannot be read, is a
  link, or is not this user's) cannot bound anything, and neither can one
  that cannot be stored, so then the hook does not block (loudly): a guard
  that cannot count must not block forever. An event with no `session_id`
  counts under one shared name for the project. Two assumptions are
  stated, not coded. Claude Code runs a session's Stop hooks one at a
  time, so the count's read then write is not locked: runs of the hook
  that overlap for one session could block more than the limit before
  one lets the stop through. And the state directory's parents are
  trusted: the checks cover the directory itself, so a
  `GLADOS_STOP_HOOK_STATE_DIR` under a directory another user can
  write is not safe.
- **Kill switch.** `GLADOS_STOP_HOOK=off` (also `0`, `false` or `no`, in any
  case) makes the hook exit 0 at once, before it reads the event or runs
  git. Any other value, or none, leaves the hook on. Set it in the
  environment of the process that starts the session, not by the agent.

*Loudly* means the hook lets the stop through and prints
`{"systemMessage": "..."}` on stdout, which Claude Code shows to the user as
a warning, and the same text on stderr. It names the run records that are
not saved and says how to save them or to abandon the run (delete both
`.glados/runs/current` and `.glados/runs/stack`). A run that nobody saves
therefore ends the session with a visible warning, and the ledger check in
CI still reports it.

For a scheduled `/glados:steward` or `/glados:brunch`, the same file also
carries the `Skill(...)` allow rules that let the ceremony start without a
prompt; see
[Running ceremonies unattended](../docs/getting-started/claude-code.md#running-ceremonies-unattended):

```json
{
  "permissions": {
    "allow": ["Skill(glados:steward)", "Skill(glados:brunch)"]
  },
  "hooks": {
    "Stop": [
      {
        "hooks": [
          { "type": "command", "command": "\"$(command -v python || command -v python3)\" .glados/hooks/claude-stop-hook.py" }
        ]
      }
    ]
  }
}
```

## Gemini CLI — AfterAgent guard (retries the turn)

Gemini's SessionEnd cannot block; AfterAgent can (exit 2 retries the turn).
`.gemini/settings.json`:

```json
{
  "hooks": {
    "AfterAgent": [
      {
        "matcher": "",
        "hooks": [
          { "type": "command", "command": "python .glados/hooks/gemini-afteragent-guard.py" }
        ]
      }
    ]
  }
}
```

## Antigravity `agy` — Stop hook (best-effort)

`.agents/hooks.json` (written by the antigravity adapter if absent; otherwise
add the block from `agy-hooks.json` manually):

```json
{
  "hooks": {
    "glados-run-record-guard": {
      "Stop": {
        "matcher": "",
        "hooks": [
          { "type": "command", "command": "python .glados/hooks/gemini-afteragent-guard.py", "timeout": 30 }
        ]
      }
    }
  }
}
```

agy's Stop hook cannot force continuation (undocumented), so this is
best-effort: it surfaces the reason. The Antigravity IDE has no verified hook
surface — rely on CI `verify-ledger` there. Note that agy hook commands may need
**absolute paths** on some setups; adjust the vendored path if a relative one is
ignored.

## pi — extension, not a settings hook

pi has no settings-file hooks. The run-record guard (the pi equivalent of
`claude-stop-hook.py`) is a pi extension; Crux ships it in its `cruxcode` pi
package. It does not yet read `.glados/runs/stack` as the scripts here do.
Without it, rely on CI `verify-ledger`.
