"""test_push_git_coords.py — tests for clagentic_loadout.push.git_coords
(lr-09ca, Wave B slice 3).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from clagentic_loadout.push.errors import RemoteResolutionError
from clagentic_loadout.push.git_coords import (
    current_branch,
    parse_forgejo_coords,
    parse_owner_repo,
    read_remote_url_best_effort,
    remote_naming_repo,
    remote_url,
    tracking_remote,
)


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    )


class TestParseForgejoCoords:
    def test_https_url(self):
        api_base, owner, repo = parse_forgejo_coords("https://git-host.example.com/some-owner/some-repo.git")
        assert api_base == "https://git-host.example.com"
        assert owner == "some-owner"
        assert repo == "some-repo"

    def test_http_url_with_port(self):
        api_base, owner, repo = parse_forgejo_coords("http://git-host.example.com:3000/some-owner/some-repo")
        assert api_base == "http://git-host.example.com:3000"
        assert owner == "some-owner"
        assert repo == "some-repo"

    def test_userinfo_stripped(self):
        api_base, owner, repo = parse_forgejo_coords(
            "http://x-access-token:secret-tok@git-host.example.com:3000/some-owner/some-repo.git"
        )
        assert api_base == "http://git-host.example.com:3000"
        assert "secret-tok" not in api_base

    def test_wrong_scheme_raises(self):
        with pytest.raises(RemoteResolutionError):
            parse_forgejo_coords("git@git-host.example.com:some-owner/some-repo.git")

    def test_wrong_path_shape_raises(self):
        with pytest.raises(RemoteResolutionError):
            parse_forgejo_coords("https://git-host.example.com/only-one-segment")


HOST = "git-host.example.com"
REMOTE_URL_FORMS = [
    "https://git-host.example.com/Some-Owner/Some-Repo.git",
    "https://x-access-token:secret-tok@git-host.example.com/some-owner/some-repo",
    "ssh://git@git-host.example.com:2222/some-owner/some-repo.git",
    "git@git-host.example.com:SOME-OWNER/some-repo.git",
    "git@git-host.example.com:some-owner/some-repo",
]


class TestRemoteNamingRepo:
    def _repo(self, tmp_path, remotes, tracking=None):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(["init", "-b", "feature"], repo)
        for name, url in remotes:
            _git(["remote", "add", name, url], repo)
        if tracking:
            _git(["config", "branch.feature.remote", tracking], repo)
        return repo

    @pytest.mark.parametrize("url", REMOTE_URL_FORMS)
    def test_each_url_form_matches_and_nothing_leaks(self, tmp_path, url):
        repo = self._repo(
            tmp_path,
            [("origin", "https://git-host.example.com/fork/other.git"), ("target", url)],
            tracking="origin",
        )
        assert remote_naming_repo(HOST, "some-owner", "some-repo", "feature", repo) == "target"

    def test_tracking_remote_preferred_when_it_names_the_target(self, tmp_path):
        url = "https://git-host.example.com/some-owner/some-repo.git"
        repo = self._repo(tmp_path, [("a", url), ("b", url)], tracking="b")
        assert remote_naming_repo(HOST, "some-owner", "some-repo", "feature", repo) == "b"

    def test_first_match_in_remote_order_and_tracking_fallback(self, tmp_path):
        url = "https://git-host.example.com/some-owner/some-repo.git"
        repo = self._repo(
            tmp_path,
            [("fork", "https://git-host.example.com/f/x.git"), ("b", url), ("c", url)],
            tracking="fork",
        )
        assert remote_naming_repo(HOST, "some-owner", "some-repo", "feature", repo) == "b"
        assert remote_naming_repo(HOST, "nobody", "none", "feature", repo) == "fork"

    def test_same_owner_repo_on_another_host_does_not_match(self, tmp_path):
        repo = self._repo(
            tmp_path,
            [
                ("fork", "https://git-host.example.com/f/x.git"),
                ("elsewhere", "https://other-host.example.com/some-owner/some-repo.git"),
            ],
            tracking="fork",
        )
        assert remote_naming_repo(HOST, "some-owner", "some-repo", "feature", repo) == "fork"
        assert remote_naming_repo("OTHER-HOST.example.com", "some-owner", "some-repo", "feature", repo) == "elsewhere"


class TestParseOwnerRepo:
    def test_valid(self):
        assert parse_owner_repo("some-owner/some-repo") == ("some-owner", "some-repo")

    def test_malformed_raises(self):
        with pytest.raises(RemoteResolutionError):
            parse_owner_repo("not-a-valid-owner-repo")

    def test_empty_segment_raises(self):
        with pytest.raises(RemoteResolutionError):
            parse_owner_repo("owner/")


class TestGitHelpersAgainstRealRepo:
    def test_current_branch_and_tracking_remote_and_remote_url(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(["init", "-b", "feature"], repo)
        _git(["config", "user.email", "a@example.com"], repo)
        _git(["config", "user.name", "A"], repo)
        (repo / "f.txt").write_text("x\n")
        _git(["add", "f.txt"], repo)
        _git(["commit", "-m", "c"], repo)
        _git(["remote", "add", "origin", "https://git-host.example.com/some-owner/some-repo.git"], repo)

        assert current_branch(repo) == "feature"
        assert tracking_remote("feature", repo) == "origin"
        assert remote_url("origin", repo) == "https://git-host.example.com/some-owner/some-repo.git"

    @pytest.mark.parametrize(
        ("in_the_checkout", "variables"),
        [
            (True, {}),
            (True, {"GIT_CONFIG": os.devnull}),
            (True, {"GIT_CONFIG_PARAMETERS": "'branch.feature.remote=elsewhere'"}),
            (
                True,
                {
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "branch.feature.remote",
                    "GIT_CONFIG_VALUE_0": "elsewhere",
                },
            ),
            (False, {}),
        ],
        ids=[
            "none",
            "config-file-named",
            "entry-of-a-parent-command",
            "counted-entry",
            "users-own-config",
        ],
    )
    def test_the_configured_tracking_remote_is_read(
        self, tmp_path, monkeypatch, in_the_checkout, variables
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(["init", "-b", "feature"], repo)
        if in_the_checkout:
            _git(["config", "branch.feature.remote", "upstream"], repo)
        else:
            (tmp_path / ".gitconfig").write_text('[branch "feature"]\n\tremote = upstream\n')
            monkeypatch.setenv("HOME", str(tmp_path))
        for name, value in variables.items():
            monkeypatch.setenv(name, value)

        assert tracking_remote("feature", repo) == "upstream"

    def test_remote_url_raises_on_missing_remote(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(["init", "-b", "main"], repo)
        with pytest.raises(RemoteResolutionError):
            remote_url("origin", repo)

    def test_read_remote_url_best_effort_returns_empty_on_failure(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        not_a_repo = tmp_path / "not_a_repo"
        not_a_repo.mkdir()
        assert read_remote_url_best_effort(not_a_repo) == ""

    def test_read_remote_url_best_effort_returns_url_on_success(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(["init", "-b", "main"], repo)
        _git(["config", "user.email", "a@example.com"], repo)
        _git(["config", "user.name", "A"], repo)
        (repo / "f.txt").write_text("x\n")
        _git(["add", "f.txt"], repo)
        _git(["commit", "-m", "c"], repo)
        _git(["remote", "add", "origin", "https://git-host.example.com/some-owner/some-repo.git"], repo)

        assert read_remote_url_best_effort(repo) == "https://git-host.example.com/some-owner/some-repo.git"
