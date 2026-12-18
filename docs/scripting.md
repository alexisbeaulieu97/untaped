# Scripting

How to combine `untaped` commands in scripts and CI: pipes, structured
output and stderr diagnostics. The reference pages list the
[output records](./reference/records.md), [exit codes](./reference/exit-codes.md)
and [environment variables](./reference/environment.md);
[Versioning](./versioning.md) says what stays stable within a major release.

## Output and pipes

`--format pipe` writes records that another `untaped` command reads with
`--stdin`. Each record keeps all its fields and names its kind, so the
consumer never parses table text.

```bash
untaped github repos list --org acme --format pipe \
  | untaped workspace create acme --stdin
```

`--format json` and `--format yaml` print one document per invocation: an
array for a collection (even when it spans several ids), a mapping for a
single record. `pipe` and `raw` print one line per record. Only a live
stream, where a command offers one, prints json as one object per line (NDJSON).
`--format tree`, where a command offers it, draws the same records for a
person; scripts read json, yaml or pipe.
Text for a person (tables, list and detail views, stderr messages and
relayed logs) shows control characters escaped (`\x1b`) so a value can't
drive the terminal; a relayed log keeps its colours. json, yaml, raw and pipe
keep every value verbatim, and so does a log or document a command prints on
stdout.

### Envelope format

`--format pipe` writes NDJSON: one JSON object per line.

```json
{"untaped": "1", "kind": "github.repo", "record": {"full_name": "acme/api", "...": "..."}}
```

| Field | Meaning |
|---|---|
| `untaped` | Envelope version. Always `"1"`. A consumer rejects other versions. |
| `kind` | Record kind, `<plugin>.<noun>` (root commands use `untaped.<noun>`). May be `null`. |
| `record` | The row, as a JSON object. Values are JSON types; timestamps are UTC strings such as `2026-01-02T03:04:05Z`, with microseconds when the time has them (`2026-01-02T03:04:05.250000Z`). |

Because every line stands alone, `head`, `grep` and `cat a b` keep a stream
valid.

A record that names a concrete filesystem target carries it as an absolute,
non-empty `record.target_path`. A consumer reads this field rather than
another plugin's domain fields.

### How `--stdin` reads input

- The first non-blank line decides the mode. If it is an envelope, every line
  must be one. Otherwise every line is a bare value (a name, an ID, a path).
  Mixing the two is an error.
- A consumer lists the kinds it accepts. A record of another kind exits 2
  (`line N: record kind 'github.user' is not accepted here; expected …`). A
  record whose `kind` is `null` is accepted. A consumer of any kind
  (`recipe apply`, `lint`) refuses a kind no installed plugin
  declares (`line N: no installed plugin declares the kind …`, exit 1).
- Each record is read whole, as its kind's record, before the command acts:
  one missing a field or with a value of the wrong type (an `id` of `"7"`)
  exits 1 naming its line. Pipe what an untaped command printed.
- Kinds ending in `.summary` (`<plugin>.<noun>.summary`) are summary
  rows, not items.
- Empty stdin is an error (`nothing received on stdin`, exit 1), except for
  `workspace run --stdin`, where it selects no repos.
- `--stdin` and positional arguments cannot be combined (exit 2).
- When stdin carries data, confirmation prompts read the terminal
  (`/dev/tty`). With no terminal, pass `--yes` (or `--dry-run`).

### Failed rows: the `error` field

A failed row of an outcome record (`*_outcome` kinds such as
`workspace.repo_outcome`, and per-repo records such as `workspace.repo_status`)
carries an `error` object next to its human `detail`, and counts toward the
exit code. Rows that did not fail have no `error` key.

```json
{"repo": "acme/api", "action": "failed", "detail": "HTTP 503 for https://api.github.com/repos/acme/api", "error": {"category": "unavailable", "system": "github", "retryable": true, "message": "HTTP 503 for https://api.github.com/repos/acme/api", "hint": null, "exit_code": 5, "details": {"status": 503, "url": "https://api.github.com/repos/acme/api"}}}
```

| Field | Meaning |
|---|---|
| `category` | What kind of failure it is; it selects the exit code. See [categories](./reference/exit-codes.md#categories). |
| `system` | Who is responsible; see [categories](./reference/exit-codes.md#categories). |
| `retryable` | `true` only for `unavailable` failures. |
| `message` | The failure, as `detail` shows it. |
| `hint` | A follow-up such as ``run `untaped auth login github` ``, or `null`. |
| `exit_code` | The exit code this failure alone selects. |
| `details` | Machine context such as `status` and `url` (`{}` when there is none). |

Tables leave `error` out (the `detail` column says the same); ask for it with
`--columns error` or use `json`, `yaml` or `pipe`.

URL passwords are masked in every message, detail and record. `error` is a
reserved record field.

### stderr diagnostics

stdout carries data only. With `--format json`, `yaml` or `pipe`, stderr
carries JSON Lines: one object per error, per-item error, warning, hint or
info message. Progress is an `untaped.progress` line at the same cadence as
text progress on a pipe: nothing for 2 s, then a line per phase, per 10 %
and every 30 s while a step waits, and one `done` or `failed` line if a
line printed; `--verbose` prints every update and `--quiet` none.

- The format counts whether it comes from the flag, `UNTAPED_FORMAT` or
  `untaped.ui.format`. A command's own default, such as `export`'s YAML, does not.
- `UNTAPED_FORMAT` and `untaped.ui.format` only set the format of a command
  whose `--format` defaults to `table` and offers every core format. A
  command with another default (`profile show`, YAML) keeps text on stderr
  unless `--format` is given on the command line, and one with no
  `--format` (`config edit`) keeps text.
- `UNTAPED_DIAGNOSTICS=json` turns JSON Lines on for any format;
  `UNTAPED_DIAGNOSTICS=text` keeps text lines.
- The format is decided before the first line, so a warning about a
  quarantined provider, a deprecated command's notice and a parse error
  follow it too. A line naming no command (root `--help` or `--version`, bare
  `untaped`, an unknown command, a group's help) takes `--format` from the
  line, then `UNTAPED_FORMAT`, then `untaped.ui.format`. An error in a root
  option (a malformed `--profile`, `-v -q`) comes before any of that is read:
  only a `--format` on the command line or `UNTAPED_FORMAT` switches it.

```json
{"level": "error", "kind": "untaped.failure", "category": "auth", "system": "github", "retryable": false, "message": "GitHub rejected the token (HTTP 401)", "hint": "run `untaped auth login github`", "exit_code": 4, "details": {"status": 401, "url": "https://api.github.com/user", "attempts": 1, "request": "GET /user"}}
{"level": "error", "kind": "untaped.failure", "item": "acme/api", "category": "unavailable", "system": "github", "retryable": true, "message": "HTTP 503 for https://api.github.com/repos/acme/api", "hint": null, "exit_code": 5, "details": {"status": 503, "url": "https://api.github.com/repos/acme/api", "attempts": 3, "request": "GET /repos/acme/api"}}
{"level": "warning", "kind": "untaped.message", "message": "--parallel 64 clamped to 16 (this command's cap)"}
{"level": "warning", "kind": "untaped.deprecation", "id": "cli untaped acme me -> untaped acme whoami", "removed_in": 3, "distribution": "untaped-acme", "replacement": "untaped acme whoami", "hint": null, "plugin": null, "message": "`untaped acme me` is deprecated and will be removed in untaped-acme 3.0; use `untaped acme whoami`"}
{"level": "warning", "kind": "untaped.stale", "plugin": "library", "cache": "shelf.book_source_books", "key": "library:library.volume:3f2a…", "refreshed_at": "2026-10-09T10:00:00Z", "age_seconds": 93600.0, "max_age_seconds": 3600, "partial": false, "outdated": false, "attempted_at": "2026-10-10T12:00:00Z", "retry_at": "2026-10-10T12:05:00Z", "error": {"category": "unavailable", "system": "library", "retryable": true, "message": "HTTP 503", "hint": null, "exit_code": 5, "details": {}}, "message": "library: refresh failed (HTTP 503); using data from 2026-10-09 10:00 UTC, 26 h old; next check after 12:05 UTC"}
{"level": "progress", "kind": "untaped.progress", "label": "Syncing repositories", "phase": "syncing", "done": 312, "total": 780, "elapsed": 9.0, "state": "running", "message": "Syncing repositories \u00b7 syncing 312/780 (9s)"}
{"level": "hint", "kind": "untaped.message", "message": "run `untaped skills install`"}
{"level": "info", "kind": "untaped.message", "message": "sync: 2 cloned, 1 failed"}
```

Every line has a `level` and a `kind`; `untaped plugin schema <kind>` prints
a kind's fields, and a plugin may add kinds of its own. Ignore a `level` or
`kind` you do not know.

| Kind | Level | What it is |
|---|---|---|
| `untaped.message` | `info`, `success`, `warning`, `hint` | A plain message |
| `untaped.failure` | `error` | A failure; it counts toward the exit code |
| `untaped.stale` | `warning` | Cached data served past its freshness, and why (never counted) |
| `untaped.deprecation` | `warning` | Something deprecated was used, and the release that removes it (never counted) |
| `untaped.debug` | `debug` | A log line, with `--verbose` only |
| `untaped.progress` | `progress` | A step of a long operation; never counted |
| `untaped.pruned` | `info` | A store layout nobody held was removed (`plugin`, `store`, `layout`, `path`, `bytes`); `--quiet` keeps it |

| Field | On | Meaning |
|---|---|---|
| `level` | every line | `error`, `warning`, `hint`, `info`, `success`, `progress`, or `debug` (with `--verbose`) |
| `kind` | every line | The line's type, as in the table above |
| `message` | every line | The text the line would show, without its `error:`/`warning:`/`hint:` prefix |
| `item` | per-item errors | The item that failed (a name, an ID) |
| `label`, `phase`, `done`, `total`, `elapsed`, `state` | progress | The operation, its current phase, its counts (`null` when unknown), seconds since it began, and `running`, `done` or `failed` |
| `category`, `system`, `retryable`, `hint`, `exit_code`, `details` | errors | As in the `error` field above; `exit_code` is the code this failure alone selects, and `details` holds machine context such as `status`, `url`, `attempts` and `request` (the method and path a server answered with an error), and `cause` (the failure's own text) when a server gave no response |
| `outdated` | stale | `true` when the data was made by another version of the plugin that keeps it (refreshed on the next read that may check) |
| `id`, `removed_in`, `distribution`, `replacement`, `plugin` | deprecation | The thing's line in the public surface (allow-list exactly what you reviewed), the major that removes it (`null` when undated), whose major that is (`null` for untaped's own), what to use instead, and the plugin that uses it (`null` for a command line or config key) |

A plain `error: …` line (one that does not come from a raised failure) is an
`untaped.failure` too, with category `failed`, and it counts: a command that
prints one exits non-zero even when it finishes. The exit code follows the
rules in [exit codes](./reference/exit-codes.md#precedence).

## In another directory

`-C DIR` runs any command as if untaped had been started in `DIR`, as `cd DIR`
first would, so a script or an agent names the folder on the command it runs:

```bash
untaped -C ~/work/PROJ-123 lint
```

The project is the one found from `DIR`, a relative path the command is given
is read from there, and a child process starts there. A second `-C` is read
from the first. It is a global option, written apart from other short flags
(`-v -C DIR`).

## In CI

The [commands that exit 3](./reference/exit-codes.md#commands-that-exit-3)
let a CI step tell "the check found something" (3) apart from "the tool
failed" (1), "fix the setup" (4) and "try again later" (5):

```bash
untaped github sweep --org acme --grep 'log4j' --fail-on-match --format raw --columns full_name
case $? in
  0) echo "clean" ;;
  3) echo "banned pattern found" ;;
  4) echo "fix the token or config" ;;
  5) echo "GitHub unavailable; retry later" ;;
  *) echo "sweep failed" ;;
esac
```

## See also

- [Output records](./reference/conventions.md#output-records) and
  [Piping](./reference/conventions.md#piping): record field rules and the
  pipe helpers for plugin authors.
