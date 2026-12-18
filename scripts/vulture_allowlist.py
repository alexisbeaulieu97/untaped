"""Names ``vulture`` reports as unused that are in fact used.

Decorator-registered code (pydantic validators, fixtures, key bindings) and
fixed framework signatures are ignored by ``[tool.vulture]`` in
pyproject.toml. What's left is listed here as ``Owner.name  # why``. A name
listed here counts as used everywhere, so keep entries specific and remove a
line once its code is gone.
"""

# ruff: noqa

# Output record fields: emitted whole (emit/model_dump) or read by users.
CloneRecord.subscribed_at  # dotfiles state
PlacedRecord.source_commit
PlacedRecord.applied_at
ItemRecord.first_applied_at
StatusSummary.drifted  # dotfiles status.json, read by prompts
StatusSummary.checked_at
StepRecord.checked_at  # dotfiles state
RepoRecord.cloned_at  # dotfiles state
IssueResult.user_login  # github.issue
IssueResult.is_pull_request
ProfileOutcome.previous_name  # profile rename/copy rows
ProfileOutcome.copied_from
Pack.manifest_name  # recipe.pack
GitHostRecord.helpers_first  # git.host rows

# The git plugin's repo store API with no first-party caller yet (lock_worktree and
# repair_worktree too, kept by their same-named helpers).
AnchorId.ino  # compared whole: a folder's filesystem identity
RepoStore.delete_refs
RepoStore.worktrees_under  # workspace releases a missing project's worktrees

# untaped_git.testing: fixtures for plugins that test against the repo store.
GitRemote.delete_branch
GitRemote.refuse_by_oid
GitRemote.drop_pack
GitRemote.packs_requested

# Public API for recipe hook authors.
HookHelpers.pass_
YamlDumpOptions.block_seq_indent  # TypedDict keys
YamlDumpOptions.explicit_start
YamlDumpOptions.explicit_end
_plain_mapping_options_are_supported  # TYPE_CHECKING type probes
_typed_options_are_supported

# SDK and repo checks that only tests call.
StateRows.per_project  # documented SDK
_.parent_app  # cyclopts' resolve() signature, overridden by the lazy plugin mount
DataFile.copy_to  # documented SDK
HttpClient.get_json  # documented SDK
HttpClient.get_json_list
TreeGraph.cycle_edges  # documented SDK: the edges a tree draws as cycles
HttpClient.download  # documented SDK, experimental: no first-party plugin moves files yet
HttpClient.upload
File.yaml_documents  # untaped_lint.api: a repository's rule module calls it
YamlDocument.line_of
_clear_for_tests  # test hook for the composed root
ScreenRun.commands_run  # read by tests that drive screens
Ran.rows_as  # untaped.sdk.testing: a test reads its rows typed
ScriptedTerminal.screens  # untaped.sdk.testing: a test scripts its terminal
ScriptedTerminal.selects
ScriptedTerminal.interrupts
CliResult.exception  # untaped.sdk.testing: a test reads what a command raised
open_tasks  # tests check that no progress task is left open
drop_tasks  # the root conftest's cleanup of a leaked progress task

# Wire fields read by stderr's JSON readers, never by untaped itself.
Stale.age_seconds

# Wire fields required so an answer reads as the vendor's, never read by name.
ApiRoot.current_user_url  # github detection: GitHub's API root

# Data file fields kept for the record and shown by `backups get`, never read by name.
BackupEntry.before_hash

# Error systems the SDK names, which plugins still spell as strings.
System.LOCAL
System.GIT
System.HTTP

# Blocks on a plugin class: composition reads them from the class, never by name.
Core.config_permissions
Core.unknown_keys
Core.token_store
Dotfiles.cloned
Dotfiles.clones
Dotfiles.step_kinds
Git.repo_store
Git.earlier_store
WorkspacePlugin.workspaces
WorkspacePlugin.checkouts
RecipePlugin.uv
LintPlugin.ignore_ids

# Enum members read by value from manifests and the state file.
Policy.SYNC  # dotfiles: `policy: sync`
Policy.ONCE  # dotfiles: `policy: once`

# The contract answers' views: SDK API, read by the shelf example and third-party owners.
Answers.errored

# A contract method providers fill; github fills it with its selector.
RepoSource.to_selector

# Guide fields: an option-less bundle a command takes so its docstring is the command's guide.
WorkspaceCommand.lifecycle  # untaped docs workspace guides lifecycle
Archive.archiving  # untaped docs workspace guides archiving
Remove.removing
Provisions.checkout
