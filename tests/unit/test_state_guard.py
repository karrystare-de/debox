import subprocess

import pytest

from debox.runtime import HandlerError
from debox.state.guard import ensure_outside_worktree, worktree_root


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], check=True)
    return tmp_path / "repo"


def test_paths_inside_a_worktree_are_refused(repo):
    with pytest.raises(HandlerError) as exc:
        ensure_outside_worktree(repo / "nested" / "out")
    assert exc.value.code == "PATH_IN_SOURCE_TREE"
    assert worktree_root(repo / "nested") == repo.resolve()


def test_a_git_file_marks_a_linked_worktree(tmp_path):
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / ".git").write_text("gitdir: /elsewhere\n")
    with pytest.raises(HandlerError):
        ensure_outside_worktree(tmp_path / "wt" / "x")


def test_paths_outside_any_worktree_are_returned_resolved(tmp_path):
    assert ensure_outside_worktree(tmp_path / "a" / ".." / "b") == (tmp_path / "b").resolve()
