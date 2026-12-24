from __future__ import annotations

from pathlib import Path

import pytest

from swegen.tools import validate as validate_module
from swegen.tools.validate import ValidateArgs, run_validate


def _make_task(tmp_path: Path) -> Path:
    task_dir = tmp_path / "owner__repo-1"
    tests_dir = task_dir / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test.sh").write_text("#!/bin/bash\npytest\n")
    return task_dir


@pytest.mark.parametrize(
    ("agent", "rewards", "expected_lines"),
    [
        ("nop", (0, None), ["PASSED", "NOP: reward=0 ✓"]),
        ("oracle", (None, 1), ["PASSED", "ORACLE: reward=1 ✓"]),
        ("both", (0, 1), ["PASSED", "NOP: reward=0 ✓", "ORACLE: reward=1 ✓"]),
    ],
)
def test_single_mode_agent_passes_when_reward_matches(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    agent: str,
    rewards: tuple[int | None, int | None],
    expected_lines: list[str],
) -> None:
    task_dir = _make_task(tmp_path)
    monkeypatch.setattr(validate_module, "_run_agents", lambda *args, **kwargs: rewards)

    run_validate(
        ValidateArgs(
            path=task_dir,
            task=None,
            jobs_dir=tmp_path / "jobs",
            agent=agent,
            enforce_offline_tests=False,
        )
    )

    output = capsys.readouterr().out
    for line in expected_lines:
        assert line in output
    if agent != "both":
        other_agent = "ORACLE" if agent == "nop" else "NOP"
        assert other_agent not in output


@pytest.mark.parametrize(
    ("agent", "rewards", "expected_lines", "unexpected_line"),
    [
        (
            "nop",
            (1, None),
            ["FAILED", "NOP: expected reward=0, got reward=1"],
            "ORACLE",
        ),
        (
            "oracle",
            (None, 0),
            ["FAILED", "ORACLE: expected reward=1, got reward=0"],
            "NOP",
        ),
        (
            "both",
            (0, 0),
            [
                "FAILED",
                "NOP: expected reward=0, got reward=0",
                "ORACLE: expected reward=1, got reward=0",
            ],
            None,
        ),
    ],
)
def test_single_mode_agent_fails_when_reward_does_not_match(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    agent: str,
    rewards: tuple[int | None, int | None],
    expected_lines: list[str],
    unexpected_line: str | None,
) -> None:
    task_dir = _make_task(tmp_path)
    monkeypatch.setattr(validate_module, "_run_agents", lambda *args, **kwargs: rewards)

    with pytest.raises(SystemExit) as exc_info:
        run_validate(
            ValidateArgs(
                path=task_dir,
                task=None,
                jobs_dir=tmp_path / "jobs",
                agent=agent,
                enforce_offline_tests=False,
            )
        )

    assert exc_info.value.code == 1
    output = capsys.readouterr().out
    for line in expected_lines:
        assert line in output
    if unexpected_line:
        assert unexpected_line not in output
