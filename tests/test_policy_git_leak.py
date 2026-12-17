"""Unit tests for Dockerfile .git golden-solution leak detection."""

from __future__ import annotations

from pathlib import Path

from swegen.tools.policy import (
    _main,
    find_git_history_violations,
    scan_dockerfile_git_leak,
)


def test_passes_when_rm_rf_git_follows_bug_patch() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
    RUN rm -rf /app/src/.git
    """
    assert scan_dockerfile_git_leak(df) == []


def test_passes_when_rm_git_and_clean_reinit_follow_bug_patch() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
    RUN rm -rf /app/src/.git && \\
        git init -q && git config user.email "bot@example.com" && \\
        git config user.name "bot" && git add -A && git commit -q -m "base"
    """
    assert scan_dockerfile_git_leak(df) == []


def test_passes_when_rm_git_is_chained_in_same_run_layer() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch && rm -rf .git
    """
    assert scan_dockerfile_git_leak(df) == []


def test_passes_with_continuation_comment_inside_run() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && \\
        # remove repo git history after patching
        rm -rf .git && \\
        rm /tmp/bug.patch
    """
    assert scan_dockerfile_git_leak(df) == []


def test_passes_with_exec_form_rm_rf_git() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
    RUN ["rm", "-rf", "/app/src/.git"]
    """
    assert scan_dockerfile_git_leak(df) == []


def test_passes_with_env_var_workdir_and_rm() -> None:
    df = """
    FROM ubuntu:24.04
    ENV GOPATH="/go"
    WORKDIR ${GOPATH}/src/github.com/gin-gonic/gin
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
    RUN rm -rf ${GOPATH}/src/github.com/gin-gonic/gin/.git
    """
    assert scan_dockerfile_git_leak(df) == []


def test_passes_when_rm_uses_symlinked_repo_path() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    RUN mv /app/src /go/src/go.uber.org/zap && ln -s /go/src/go.uber.org/zap /app/src
    WORKDIR /go/src/go.uber.org/zap
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
    RUN rm -rf /app/src/.git
    """
    assert scan_dockerfile_git_leak(df) == []


def test_passes_with_find_exec_rm_rf_git() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
    RUN find /app/src -name .git -exec rm -rf {} +
    """
    assert scan_dockerfile_git_leak(df) == []


def test_fails_when_git_kept_after_bug_patch() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
    # Keep .git so that ENABLE_DRAFTS defaults to ON in test.sh
    RUN cmake -B build && cmake --build build
    """
    violations = scan_dockerfile_git_leak(df)
    assert len(violations) == 1
    assert violations[0].line_number == 5


def test_fails_when_inline_comment_mentions_rm_git() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
    RUN make # todo: rm -rf /app/src/.git
    """
    assert len(scan_dockerfile_git_leak(df)) == 1


def test_fails_when_unrelated_or_subpath_git_is_removed() -> None:
    for bogus_rm in [
        "RUN rm -rf /tmp/other/.git",
        "RUN rm -rf .git/hooks",
        "RUN rm -rf vendor/submodule/.git",
    ]:
        df = f"""
        FROM ubuntu:24.04
        WORKDIR /app/src
        COPY bug.patch /tmp/bug.patch
        RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
        {bogus_rm}
        """
        assert len(scan_dockerfile_git_leak(df)) == 1, bogus_rm


def test_fails_when_rm_is_not_recursive_or_find_uses_delete() -> None:
    for bogus_rm in [
        "RUN rm .git",
        "RUN rm -f /app/src/.git",
        "RUN find /app/src -name .git -delete",
        "RUN find /app/src -name .git -exec rm {} +",
    ]:
        df = f"""
        FROM ubuntu:24.04
        WORKDIR /app/src
        COPY bug.patch /tmp/bug.patch
        RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
        {bogus_rm}
        """
        assert len(scan_dockerfile_git_leak(df)) == 1, bogus_rm


def test_fails_on_pipe_form_patch_without_git_removal() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN cat /tmp/bug.patch | patch -p1 && rm /tmp/bug.patch
    """
    assert len(scan_dockerfile_git_leak(df)) == 1


def test_fails_when_continuation_comment_precedes_bug_patch() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN echo setup && \\
        # now apply the bug patch
        patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
    """
    assert len(scan_dockerfile_git_leak(df)) == 1


def test_fails_when_later_stage_removal_does_not_clean_final_stage() -> None:
    df = """
    FROM ubuntu:24.04 AS patched
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch

    FROM alpine:3.20 AS helper
    RUN rm -rf /app/src/.git

    FROM patched
    WORKDIR /app/src
    """
    assert len(scan_dockerfile_git_leak(df)) == 1


def test_passes_when_final_stage_inherits_and_removes_git() -> None:
    df = """
    FROM ubuntu:24.04 AS patched
    WORKDIR /app/src
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch

    FROM patched
    RUN rm -rf /app/src/.git
    """
    assert scan_dockerfile_git_leak(df) == []


def test_fails_when_rm_git_only_appeared_before_bug_patch() -> None:
    df = """
    FROM ubuntu:24.04
    WORKDIR /app/src
    RUN rm -rf /tmp/other/.git
    COPY bug.patch /tmp/bug.patch
    RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch
    """
    assert len(scan_dockerfile_git_leak(df)) == 1


def test_cli_catches_git_leak_on_task_dir(tmp_path: Path) -> None:
    task_dir = tmp_path / "sample-task"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "tests" / "test.sh").write_text("#!/bin/bash\npytest\n")
    (task_dir / "environment" / "Dockerfile").write_text(
        "FROM ubuntu:24.04\n"
        "WORKDIR /app/src\n"
        "COPY bug.patch /tmp/bug.patch\n"
        "RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch\n"
    )
    assert len(find_git_history_violations(task_dir)) == 1
    assert _main([str(task_dir)]) == 1

    (task_dir / "environment" / "Dockerfile").write_text(
        "FROM ubuntu:24.04\n"
        "WORKDIR /app/src\n"
        "COPY bug.patch /tmp/bug.patch\n"
        "RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch\n"
        "RUN rm -rf /app/src/.git\n"
    )
    assert find_git_history_violations(task_dir) == []
    assert _main([str(task_dir)]) == 0
