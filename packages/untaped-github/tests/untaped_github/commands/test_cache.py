"""End-to-end CLI tests for ``untaped github cache`` against real local Git repos."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import respx

from github_test_support import Result, Settings, run
from untaped.sdk import home
from untaped.sdk.testing import ScriptedTerminal, invoke_root
from untaped_git.api import RepoStore
from untaped_github.errors import GitCorpusError

pytestmark = pytest.mark.usefixtures("composed")

SourceRepo = Callable[[str, dict[str, str | bytes]], Path]
#: ``github.caches.sweep.max_age_seconds: 0``: every run checks every repo.
_NO_MAX_AGE = ("UNTAPED_GITHUB__CACHES__SWEEP__MAX_AGE_SECONDS", "0")


def _repo(full_name: str, source: Path, *, archived: bool = False) -> dict[str, object]:
    return {
        "full_name": full_name,
        "name": full_name.rsplit("/", 1)[1],
        "html_url": f"https://github.com/{full_name}",
        "clone_url": source.as_uri(),
        "default_branch": "main",
        "archived": archived,
        "pushed_at": "2026-07-01T00:00:00Z",
    }


def _cache(args: list[str], *, org: dict[str, list[dict[str, object]]] | None = None) -> Result:
    """Run ``<args>``; ``org`` maps an org name to its ``/orgs/<org>/repos`` listing."""
    with respx.mock(base_url="https://api.github.com", assert_all_called=False) as mock:
        for name, repos in (org or {}).items():
            mock.get(f"/orgs/{name}/repos").mock(return_value=httpx.Response(200, json=repos))
        return run(args)


def _rows(result: Result, key: str = "full_name") -> list[str]:
    """The repos of a json result: ``full_name`` of corpus rows, ``repo`` of sync outcomes."""
    assert result.exit_code == 0, result.output
    return [row[key] for row in json.loads(result.stdout)]


def _cached() -> list[str]:
    return _rows(run(["cache", "status", "--format", "json"]))


def _populate(source_repo: SourceRepo, *full_names: str) -> dict[str, dict[str, object]]:
    listings: dict[str, dict[str, object]] = {}
    for full_name in full_names:
        org, name = full_name.split("/")
        listings[full_name] = _repo(full_name, source_repo(name, {"README.md": "hello\n"}))
        sync = ["cache", "sync", "--org", org, "--format", "json"]
        assert _rows(_cache(sync, org={org: [listings[full_name]]}), "repo") == [full_name]
    return listings


def test_cache_status_reports_profile_size_and_freshness(source_repo: SourceRepo) -> None:
    _populate(source_repo, "acme/api")

    as_json = run(["cache", "status", "--format", "json"])
    table = run(["cache", "status"])

    [row] = json.loads(as_json.stdout)
    assert (row["full_name"], row["profile"]) == ("acme/api", "default")
    assert row["disk_bytes"] > 0
    assert re.search(
        r"Cache: 1 repo, [0-9.]+ KiB, oldest \d+ s ago, newest \d+ s ago", table.stderr
    )
    assert "KiB" in table.stdout
    assert " s ago" in table.stdout


def test_an_empty_cache_names_the_command_that_fills_it() -> None:
    table = run(["cache", "status"])
    as_json = run(["cache", "status", "--format", "json"])

    assert (table.exit_code, table.stdout) == (0, "")
    assert table.stderr == (
        "No repositories cached yet. Cache some with `untaped github cache sync --org ORG`.\n"
    )
    assert (json.loads(as_json.stdout), as_json.exit_code) == ([], 0)
    assert "Cache:" not in as_json.stderr and "No repositories" not in as_json.stderr


def test_cache_sync_warms_the_corpus_without_a_query(source_repo: SourceRepo) -> None:
    listed = [_repo("acme/api", source_repo("api", {"README.md": "hello\n"}))]

    def sync(*extra: str) -> dict[str, object]:
        result = _cache(
            ["cache", "sync", "--org", "acme", "--format", "json", *extra], org={"acme": listed}
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stderr.splitlines()[-1])["message"].startswith("sync: 1 ")
        [row] = json.loads(result.stdout)
        return dict(row)

    first, second, forced = sync(), sync(), sync("--refresh")

    assert list(first) == ["repo", "action", "fetched_at", "detail"]
    assert (first["repo"], first["action"]) == ("acme/api", "synced")
    assert second["action"] == "skipped"
    assert forced["action"] == "synced"
    assert _cached() == ["acme/api"]


def test_cache_sync_quiet_prints_no_summary(source_repo: SourceRepo) -> None:
    """-q mutes the sync summary, a line nobody asked for and nobody acts on."""
    listed = [_repo("acme/api", source_repo("api", {"README.md": "hello\n"}))]

    with respx.mock(base_url="https://api.github.com", assert_all_called=False) as mock:
        mock.get("/orgs/acme/repos").mock(return_value=httpx.Response(200, json=listed))
        result = invoke_root(["-q", "github", "cache", "sync", "--org", "acme", "-f", "json"])

    assert _rows(result, "repo") == ["acme/api"]
    assert "sync:" not in result.stderr


def test_cache_sync_refuses_cached() -> None:
    result = _cache(["cache", "sync", "--org", "acme", "--cached"])

    assert result.exit_code == 2, result.output
    assert "cache sync fetches repos: drop --cached" in result.stderr


def test_cache_sync_skips_fetch_when_github_reports_no_push(
    monkeypatch: pytest.MonkeyPatch, source_repo: SourceRepo
) -> None:
    monkeypatch.setenv(*_NO_MAX_AGE)
    listed = [_repo("acme/api", source_repo("api", {"README.md": "hello\n"}))]
    args = ["cache", "sync", "--org", "acme", "-f", "json"]

    actions = [json.loads(_cache(args, org={"acme": listed}).stdout)[0]["action"] for _ in range(2)]

    assert actions == ["synced", "unchanged"]


def test_cache_sync_of_piped_repos_list_skips_fetch_when_github_reports_no_push(
    monkeypatch: pytest.MonkeyPatch, source_repo: SourceRepo
) -> None:
    monkeypatch.setenv(*_NO_MAX_AGE)
    listed = [_repo("acme/api", source_repo("api", {"README.md": "hello\n"}))]
    piped = _cache(["repos", "list", "--org", "acme", "-f", "pipe"], org={"acme": listed})
    args = ["cache", "sync", "--stdin", "-f", "json"]

    # The first fetch stores GitHub's own pushed_at; piped records must match it.
    synced = _cache(["cache", "sync", "--org", "acme", "-f", "json"], org={"acme": listed})
    actions = [json.loads(run(args, input=piped.stdout).stdout)[0]["action"] for _ in range(2)]

    assert '"pushed_at": "2026-07-01T00:00:00Z"' in piped.stdout
    assert json.loads(synced.stdout)[0]["action"] == "synced"
    assert actions == ["unchanged", "unchanged"]


def test_cache_sync_sends_the_token_only_to_the_enterprise_git_host(
    settings: Settings,
    source_repo: SourceRepo,
    rewrite_to: Callable[..., None],
    store_auth: dict[str, list[str | None]],
) -> None:
    settings["server"] = {"url": "https://ghe.example/api/v3"}
    origin = source_repo("origin", {"README.md": "hello\n"})
    rewrite_to(origin, "https://ghe.example/acme/api.git", "https://other.example/acme/web.git")
    records = [
        {"untaped": "1", "kind": "github.repo", "record": {**row, "default_branch": "main"}}
        for row in (
            {"full_name": "acme/api", "clone_url": "https://ghe.example/acme/api.git"},
            {"full_name": "acme/web", "clone_url": "https://other.example/acme/web.git"},
        )
    ]

    result = run(
        ["cache", "sync", "--stdin", "-f", "json"],
        input="".join(f"{json.dumps(record)}\n" for record in records),
    )

    assert result.exit_code == 0, result.output
    assert [row["action"] for row in json.loads(result.stdout)] == ["synced", "synced"]
    [header, *_] = store_auth["https://ghe.example/acme/api.git"]
    assert header is not None
    assert base64.b64decode(header.rpartition(" ")[2]) == b"x-access-token:ghp_test"
    assert set(store_auth["https://other.example/acme/web.git"]) == {None}


def test_cache_sync_failure_exits_1_and_names_the_repo(tmp_path: Path) -> None:
    listed = [_repo("acme/gone", tmp_path / "missing")]

    result = _cache(["cache", "sync", "--org", "acme", "-f", "json"], org={"acme": listed})

    assert result.exit_code == 1, result.output
    [row] = json.loads(result.stdout)
    assert row["action"] == "failed"
    assert row["error"]["message"] == row["detail"]
    assert (row["error"]["category"], row["error"]["system"]) == ("failed", "git")
    failure, done = (json.loads(line) for line in result.stderr.splitlines())
    assert (failure["item"], failure["message"]) == ("acme/gone", row["detail"])
    assert done["message"] == "sync: 1 failed"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            ["sync"],
            "cache sync requires --org, --team, --repo, --stdin, or a github.default_org setting",
        ),
        (["delete"], "cache delete requires REPO arguments or --all"),
        (["delete", "acme/api", "--all", "--yes"], "pass REPO arguments or --all, not both"),
        (["prune", "--yes"], "cache prune requires --org"),
        (["prune", "--team", "acme/backend", "--yes"], "--team"),
        (["clean", "--all", "--yes"], "clean"),
        (["sync", "--org", "acme", "--archived"], "--archived"),
        (["sync", "--org", "acme", "--depth", "1"], "--depth"),
    ],
)
def test_cache_selection_usage_errors_exit_2(args: list[str], message: str) -> None:
    result = run(["cache", *args])

    assert result.exit_code == 2, result.output
    assert message in result.output


@pytest.mark.parametrize(
    ("args", "deleted", "remaining"),
    [
        (["--all", "--org", "ACME"], ["acme/api"], ["other/tool"]),
        (["ACME/Api"], ["acme/api"], ["other/tool"]),
        (["--all"], ["acme/api", "other/tool"], []),
        (["--all", "--dry-run"], ["acme/api", "other/tool"], ["acme/api", "other/tool"]),
    ],
    ids=["all-in-org", "case-insensitive", "all", "dry-run"],
)
def test_cache_delete_selects_cached_repos(
    source_repo: SourceRepo, args: list[str], deleted: list[str], remaining: list[str]
) -> None:
    _populate(source_repo, "acme/api", "other/tool")

    result = run(["cache", "delete", *args, "--yes", "--format", "json"])

    assert _rows(result) == deleted
    assert _cached() == remaining


@pytest.mark.parametrize(
    ("args", "missing"),
    [
        (["acme/typo"], "acme/typo"),
        (["acme/api", "acme/typo"], "acme/typo"),
        (["acme/api", "--org", "other"], "acme/api"),
    ],
    ids=["typo", "mixed", "outside-org"],
)
def test_cache_delete_of_an_uncached_repo_fails_before_deleting(
    source_repo: SourceRepo, args: list[str], missing: str
) -> None:
    _populate(source_repo, "acme/api")

    result = run(["cache", "delete", *args, "--yes", "--format", "json"])

    assert result.exit_code == 1, result.output
    assert json.loads(result.stderr)["message"] == f"cached repo not found: '{missing}'"
    assert result.stdout == ""
    assert _cached() == ["acme/api"]


def test_cache_delete_repo_asks_first_and_keeps_the_repo_when_declined(
    source_repo: SourceRepo, terminal: ScriptedTerminal
) -> None:
    _populate(source_repo, "acme/api")

    piped = run(["cache", "delete", "acme/api", "--format", "json"])

    assert piped.exit_code == 2, piped.output
    assert "requires --yes" in piped.output
    assert _cached() == ["acme/api"]

    terminal.answers(False)
    declined = run(["cache", "delete", "acme/api", "--format", "json"])

    assert declined.exit_code == 1, declined.output
    assert "cancelled; no changes made" in declined.output
    assert [kind for kind, _ in terminal.asked] == ["confirm"]
    assert _cached() == ["acme/api"]


@pytest.mark.parametrize("command", ["delete", "prune"])
def test_cache_delete_and_prune_refuse_an_unknown_column_before_deleting(
    source_repo: SourceRepo, command: str
) -> None:
    listings = _populate(source_repo, "acme/old")
    target = ["acme/old"] if command == "delete" else ["--org", "acme"]

    result = _cache(
        ["cache", command, *target, "--yes", "--format", "json", "-c", "full_name,nope"],
        org={"acme": [{**listings["acme/old"], "archived": True}]},
    )

    assert result.exit_code == 2, result.output
    assert "unknown column 'nope'" in result.stderr
    assert result.stdout == ""
    assert _cached() == ["acme/old"]


def test_cache_prune_deletes_departed_and_archived_repos(source_repo: SourceRepo) -> None:
    listings = _populate(source_repo, "acme/api", "acme/old", "acme/worker")
    live = {"acme": [listings["acme/api"], {**listings["acme/old"], "archived": True}]}
    args = ["cache", "prune", "--org", "acme", "--format", "json"]

    refused = _cache(args, org=live)
    kept = _cached()
    pruned = _cache([*args, "--yes"], org=live)

    assert refused.exit_code == 2
    assert "requires --yes" in refused.stderr
    assert kept == ["acme/api", "acme/old", "acme/worker"]
    assert _rows(pruned) == ["acme/old", "acme/worker"]
    assert _cached() == ["acme/api"]


@pytest.mark.usefixtures("default_org")
def test_cache_prune_falls_back_to_github_default_org(source_repo: SourceRepo) -> None:
    listings = _populate(source_repo, "acme/api", "acme/old")

    pruned = _cache(
        ["cache", "prune", "--yes", "--format", "json"], org={"acme": [listings["acme/api"]]}
    )

    assert _rows(pruned) == ["acme/old"]


@pytest.mark.parametrize(
    ("args", "synced"),
    [
        ([], ["acme/api"]),
        (["--archived", "only"], ["acme/old"]),
        (["--archived", "include"], ["acme/api", "acme/old"]),
    ],
    ids=["default-excludes", "only", "include"],
)
@pytest.mark.usefixtures("default_org")
def test_cache_sync_archived_modes_and_default_org(
    source_repo: SourceRepo, args: list[str], synced: list[str]
) -> None:
    listing = [
        _repo("acme/api", source_repo("api", {"README.md": "x\n"})),
        _repo("acme/old", source_repo("old", {"README.md": "x\n"}), archived=True),
    ]

    result = _cache(["cache", "sync", *args, "--format", "json"], org={"acme": listing})

    assert _rows(result, "repo") == synced


def test_cache_worktree_materializes_cached_ref(source_repo: SourceRepo) -> None:
    _populate(source_repo, "acme/api")

    result = run(["cache", "worktree", "acme/api", "--format", "json"])

    assert result.exit_code == 0, result.output
    row = json.loads(result.stdout)
    assert row["repo"] == "acme/api"
    assert (Path(row["path"]) / "README.md").is_file()
    worktrees = (home() / "plugins" / "github" / "worktrees").expanduser()
    assert Path(row["path"]).is_relative_to(worktrees)
    assert next(iter(row)) == "target_path" and row["target_path"] == row["path"]


def test_cache_worktree_refuses_an_unknown_column_before_materializing(
    source_repo: SourceRepo,
) -> None:
    _populate(source_repo, "acme/api")

    result = run(["cache", "worktree", "acme/api", "--format", "json", "-c", "path,nope"])

    assert result.exit_code == 2, result.output
    assert "unknown column 'nope'" in result.stderr
    assert not ((home() / "plugins" / "github" / "worktrees").expanduser()).exists()


def test_cache_worktree_raw_format_prints_just_the_path(source_repo: SourceRepo) -> None:
    _populate(source_repo, "acme/api")

    result = run(["cache", "worktree", "acme/api", "--format", "raw"])

    assert result.exit_code == 0, result.output
    assert result.stdout.count("\n") == 1 and "\t" not in result.stdout
    assert Path(result.stdout.strip()).is_absolute()
    assert (Path(result.stdout.strip()) / "README.md").is_file()


@pytest.mark.parametrize(
    ("repo", "message"),
    [
        ("acme/missing", "cached repo not found: 'acme/missing'"),
        ("acme", "repository must be owner/name: 'acme'"),
    ],
)
def test_cache_worktree_rejects_repos_it_cannot_materialize(repo: str, message: str) -> None:
    result = run(["cache", "worktree", repo])

    assert result.exit_code == 1, result.output
    assert message in result.stderr


def _status_bytes() -> int:
    [row] = json.loads(run(["cache", "status", "--format", "json"]).stdout)
    return int(row["disk_bytes"])


@pytest.mark.parametrize("dry_run", [False, True], ids=["delete", "dry-run"])
def test_cache_delete_reports_the_size_it_frees(source_repo: SourceRepo, dry_run: bool) -> None:
    _populate(source_repo, "acme/api")
    size = _status_bytes()
    args = ["cache", "delete", "acme/api", "--yes", "--format", "json"]

    result = run([*args, "--dry-run"] if dry_run else args)

    assert result.exit_code == 0, result.output
    [row] = json.loads(result.stdout)
    assert size > 0
    if dry_run:
        assert (row["action"], row["disk_bytes"]) == ("planned", size)
    else:
        # Measured after github's refs and file go, just before the directory does.
        assert row["action"] == "deleted"
        assert 0 < row["disk_bytes"] <= size
        assert not Path(row["path"]).exists()


def _git_dir(store: RepoStore, *args: str) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(store.path), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_cache_delete_leaves_a_repo_other_plugins_still_use(
    source_repo: SourceRepo, tmp_path: Path
) -> None:
    """S25: github lets go of a repo almanac and workspace share; theirs stays intact."""
    url = str(_populate(source_repo, "acme/api")["acme/api"]["clone_url"])
    RepoStore.for_url(url, plugin="almanac", error=GitCorpusError).fetch(branches=["main"])
    workspace = RepoStore.for_url(url, plugin="workspace", error=GitCorpusError, plain_clone=True)
    workspace.fetch(branches=["main"])
    trees = [tmp_path / "ws" / "one", tmp_path / "ws" / "two"]
    for tree in trees:
        workspace.worktree_add(tree, "refs/remotes/origin/main")
    github = RepoStore.for_url(url, plugin="github", error=GitCorpusError)
    assert github.private_file.is_file()

    result = run(["cache", "delete", "acme/api", "--yes", "--format", "json"])

    assert result.exit_code == 0, result.output
    [row] = json.loads(result.stdout)
    assert (row["action"], row["kept"], row["disk_bytes"]) == (
        "released",
        "almanac, workspace (2 worktrees)",
        0,
    )
    assert not github.private_file.exists()
    assert _git_dir(github, "for-each-ref", "refs/untaped/github/") == ""
    assert _git_dir(github, "for-each-ref", "--format=%(refname)", "refs/untaped/almanac/") != ""
    assert all((tree / "README.md").read_text() == "hello\n" for tree in trees)
    assert _cached() == []


def test_cache_delete_names_a_worktree_added_by_hand(
    source_repo: SourceRepo, tmp_path: Path
) -> None:
    url = str(_populate(source_repo, "acme/api")["acme/api"]["clone_url"])
    github = RepoStore.for_url(url, plugin="github", error=GitCorpusError)
    by_hand = tmp_path / "scratch"
    _git_dir(
        github,
        "worktree",
        "add",
        "--quiet",
        "--detach",
        str(by_hand),
        "refs/untaped/github/heads/main",
    )

    table = run(["cache", "delete", "acme/api", "--yes"])

    assert table.exit_code == 0, table.output
    assert "released" in table.stdout
    assert f"1 worktree not untaped's ({by_hand})" in table.stdout
    assert (by_hand / "README.md").is_file()


def test_cache_delete_table_shows_what_it_freed(source_repo: SourceRepo) -> None:
    _populate(source_repo, "acme/api")

    table = run(["cache", "delete", "acme/api", "--yes"])

    assert table.exit_code == 0, table.output
    assert re.search(r"acme/api\W+main\W+deleted\W+[0-9.]+ KiB", table.stdout), table.stdout


def test_cache_size_counts_links_not_what_they_point_at(
    source_repo: SourceRepo, tmp_path: Path
) -> None:
    _populate(source_repo, "acme/api")
    size = _status_bytes()
    [row] = json.loads(run(["cache", "status", "--format", "json"]).stdout)
    bare = Path(row["path"])
    outside = tmp_path / "large.bin"
    outside.write_bytes(b"x" * 1_000_000)
    (bare / "link.bin").symlink_to(outside)

    assert _status_bytes() < size + 1_000_000


def test_cache_size_skips_a_file_that_vanishes_while_measured(
    source_repo: SourceRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    _populate(source_repo, "acme/api", "acme/web")
    real_lstat = os.lstat

    def flaky_lstat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if str(path).endswith("HEAD"):
            raise FileNotFoundError(path)
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "lstat", flaky_lstat)
    result = run(["cache", "delete", "--all", "--yes", "--format", "json"])

    assert _rows(result) == ["acme/api", "acme/web"]


def test_cache_sync_table_shows_repo_action_and_detail(source_repo: SourceRepo) -> None:
    listed = [_repo("acme/api", source_repo("api", {"README.md": "hello\n"}))]

    result = _cache(["cache", "sync", "--org", "acme", "--columns", "?"], org={"acme": listed})

    assert result.exit_code == 0, result.output
    starred = {line.split()[0] for line in result.stderr.splitlines() if line.endswith(" *")}
    assert starred == {"repo", "action", "detail"}


def test_cache_delete_dry_run_table_shows_what_each_repo_would_free(
    source_repo: SourceRepo,
) -> None:
    _populate(source_repo, "acme/api")

    result = run(["cache", "delete", "acme/api", "--dry-run", "--yes"])

    assert result.exit_code == 0, result.output
    assert "disk_bytes" in result.stdout.splitlines()[1]


def test_cache_delete_says_which_release_failed_in_its_row(
    source_repo: SourceRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    _populate(source_repo, "acme/api")

    def busy(self: RepoStore) -> object:
        raise GitCorpusError("could not lock the repo store", category="unavailable")

    monkeypatch.setattr(RepoStore, "release", busy)
    result = run(["cache", "delete", "acme/api", "--yes", "--format", "json"])

    assert result.exit_code == 5, result.output
    [row] = json.loads(result.stdout)
    assert (row["action"], row["error"]["category"]) == ("failed", "unavailable")
    assert _cached() == ["acme/api"]  # a failed release keeps the copy
