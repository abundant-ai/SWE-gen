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
        "COPY bug.patch /tmp/bug.patch\n"
        "RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch\n"
    )
    assert len(find_git_history_violations(task_dir)) == 1
    assert _main([str(task_dir)]) == 1

    (task_dir / "environment" / "Dockerfile").write_text(
        "FROM ubuntu:24.04\n"
        "COPY bug.patch /tmp/bug.patch\n"
        "RUN patch -p1 < /tmp/bug.patch && rm /tmp/bug.patch\n"
        "RUN rm -rf /app/src/.git\n"
    )
    assert find_git_history_violations(task_dir) == []
    assert _main([str(task_dir)]) == 0
