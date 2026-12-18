# Troubleshooting

Start with `untaped doctor` (add `--online` to authenticate against each
configured service) and the exit code: each failure's category says who must
act. `untaped doctor fix` applies every automatic fix it names
(`--dry-run` to preview). This page maps common symptoms to the section that
explains them.

| Symptom | Where to look |
|---|---|
| Exit 4 (`config`, `auth` or `permission`) | The environment needs fixing, not your command: [categories](./reference/exit-codes.md#categories). |
| Exit 5 (`unavailable`) | Temporary; retry later: [exit codes](./reference/exit-codes.md). |
| A token is rejected (HTTP 401) or not found | Where tokens come from and in what order: [Tokens](./configuration.md#tokens). |
| `no password store works on this machine` | The error lists what remains (`pass init <gpg-id>`, a token command, the plugin's variable): [Tokens](./configuration.md#tokens). |
| `cannot reach the … server` or `… did not answer` | The hint names the setting holding its URL; the failure's own text is in the error's `details.cause` and under `--verbose`. |
| `the … server's certificate is not trusted` | Its CA's file in the server's own `verify_tls`, or a CA bundle, rather than disabling checks: [TLS](./configuration.md#tls-and-shared-ui-settings). |
| `config.yml` or a `state.yml` is refused as newer or as 11.x | Written by another `untaped`: [File format](./configuration.md#file-format). |
| `KEY can't be set in profile NAME`, or `doctor` shows `untaped.home-only` | Only the base sets that setting; the hint's `config unset` fixes it: [Profiles](./configuration.md#profiles). |
| A setting is ignored, or `doctor` shows `untaped.unknown-keys` | A section at the wrong level: [File and layout](./configuration.md#file-and-layout). |
| After upgrading, recipe lists no installed packs | 12.0 moves no older data: for 10.x data run 11.1's `setup migrate-dirs` before upgrading, as the [changelog](../CHANGELOG.md)'s 12.0 Upgrading section says. |
| `doctor` warns about an install that is not reachable or a folder of a plugin not installed here | `untaped setup prune --dry-run` lists what it would remove: [Who holds a layout, and cleanup](./caches.md#who-holds-a-layout-and-cleanup). |
| A warning that a plugin is quarantined | `untaped plugin list` and `untaped doctor` name the reason: [How composition works](./composition.md). |
| A warning that installed skills are out of date | [Keep installed skills up to date](./skills.md#keep-installed-skills-up-to-date). |
| A script cannot parse an error | Use the JSON diagnostics on stderr: [stderr diagnostics](./scripting.md#stderr-diagnostics). |

To see what a command actually sent and ran, add `--verbose`: see
[Debug logs](./configuration.md#debug-logs). Plugin-specific failures
(cloning private repos, a dotfiles step that keeps failing, a recipe hook
that fails) are on each plugin's pages: `untaped docs <plugin>` and the
guides it lists.
