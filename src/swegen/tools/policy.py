"""Static task-policy checks.

Enforces two build/runtime safety policies:

1. *Offline tests* (``tests/test.sh``):
   ``tests/test.sh`` must NOT install dependencies or access the network.
   All dependencies, tools, and builds belong in the Dockerfile, where the
   internet is available at build time. The verifier/test container runs with
   no network (task.toml sets [environment].network_mode = "no-network"), so any
   live install in test.sh would fail at runtime anyway. This check catches it
   statically at generation/validation time with a clear message.

2. *No ``.git`` solution leak* (``environment/Dockerfile``):
   Tasks check out the fixed HEAD commit and apply ``bug.patch`` to revert to
   BASE. If the Dockerfile leaves ``.git`` intact after applying ``bug.patch``,
   an agent can recover the entire golden fix with ``git diff`` or
   ``git checkout -- .``. Every Dockerfile that applies ``bug.patch`` must
   remove ``.git`` afterwards (and if a build/test tool requires a ``.git``
   directory, re-initialize a fresh single-commit repo from the patched BASE).

The offline-tests check is intentionally conservative to avoid false positives
on legitimate test runners (``bundle exec rspec``, ``go test``, ``cargo test``,
``npx jest``, ``mvn test`` …): it flags explicit installers and network-fetch
commands only, and exempts lines that opt into a clearly-offline mode
(``--no-index`` / ``--offline``).
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

# Tokens that make an otherwise-flagged install run without network access.
# If present on a line, the line is not considered a violation.
_OFFLINE_MARKERS = ("--no-index", "--offline")

# (compiled regex, human-readable label). Patterns match against a shell line
# with inline comments stripped. Kept deliberately narrow: the *verb* must be an
# install/fetch, so test *runners* (go test, cargo test, mvn test, npx <runner>,
# bundle exec) are not matched.
_VIOLATION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bapt(?:-get)?\s+(?:-\S+\s+)*install\b"), "apt install"),
    (re.compile(r"\badd-apt-repository\b"), "add-apt-repository"),
    (re.compile(r"\bapk\s+add\b"), "apk add"),
    (re.compile(r"\byum\s+install\b"), "yum install"),
    (re.compile(r"\bdnf\s+install\b"), "dnf install"),
    (re.compile(r"\bpip[0-9.]*\s+install\b"), "pip install"),
    (re.compile(r"\bpython[0-9.]*\s+-m\s+pip\s+install\b"), "python -m pip install"),
    (re.compile(r"\bpip[0-9.]*\s+download\b"), "pip download"),
    (re.compile(r"\buv\s+pip\s+install\b"), "uv pip install"),
    (re.compile(r"\buv\s+(?:add|sync)\b"), "uv add/sync"),
    (re.compile(r"\bpoetry\s+(?:add|install|lock)\b"), "poetry add/install"),
    (re.compile(r"\bpipenv\s+(?:install|sync)\b"), "pipenv install"),
    (re.compile(r"\b(?:conda|mamba)\s+install\b"), "conda install"),
    (re.compile(r"\bnpm\s+(?:i|ci|install|add)\b"), "npm install"),
    (re.compile(r"\byarn\s+(?:add|install)\b"), "yarn add/install"),
    (re.compile(r"\bpnpm\s+(?:i|add|install)\b"), "pnpm install"),
    (re.compile(r"\bbun\s+(?:add|install)\b"), "bun add/install"),
    (re.compile(r"\bcorepack\s+prepare\b"), "corepack prepare (downloads)"),
    (re.compile(r"\bgo\s+(?:get|install)\b"), "go get/install"),
    (re.compile(r"\bgo\s+mod\s+download\b"), "go mod download"),
    (re.compile(r"\bcargo\s+(?:fetch|install|add|update)\b"), "cargo fetch/install/add"),
    (re.compile(r"\bgem\s+install\b"), "gem install"),
    (re.compile(r"\bbundle\s+(?:install|update)\b"), "bundle install/update"),
    (re.compile(r"\bmvn\b.*(?:dependency:|(?<!-)\binstall\b)"), "maven dependency resolution"),
    (re.compile(r"\bgradle\b.*(?:--refresh-dependencies|\bdependencies\b)"), "gradle dependency resolution"),
    (re.compile(r"\bcurl\b"), "curl (network fetch)"),
    (re.compile(r"\bwget\b"), "wget (network fetch)"),
    (re.compile(r"\bgit\s+(?:clone|fetch|pull)\b"), "git clone/fetch/pull"),
]

_COMMENT_RE = re.compile(r"(?<!\S)#.*$")


@dataclass(frozen=True)
class TestNetworkViolation:
    """A single offending line in tests/test.sh."""

    line_number: int
    line: str
    label: str

    def __str__(self) -> str:
        return f"  line {self.line_number}: {self.label}  ->  {self.line.strip()}"


def _strip_comment(line: str) -> str:
    """Remove an inline shell comment (a ``#`` at line start or after whitespace)."""
    return _COMMENT_RE.sub("", line)


# Shell command separators, used to break a line into individual commands so an
# offline marker (e.g. --no-index) only exempts the command it belongs to.
_SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\|")


def scan_test_script(script_text: str) -> list[TestNetworkViolation]:
    """Scan the text of a test.sh for install/network commands.

    Pure function over the script contents so it is easy to unit-test.
    """
    violations: list[TestNetworkViolation] = []
    for i, raw in enumerate(script_text.splitlines(), start=1):
        code = _strip_comment(raw)
        if not code.strip():
            continue
        # Split into individual command segments so an offline marker only exempts the command
        # it applies to — other install/network commands chained on the same line are still checked.
        for segment in _SEGMENT_SPLIT.split(code):
            seg = segment.strip()
            if not seg:
                continue
            if any(marker in seg for marker in _OFFLINE_MARKERS):
                continue
            for pattern, label in _VIOLATION_PATTERNS:
                if pattern.search(seg):
                    violations.append(TestNetworkViolation(i, seg, label))
                    break  # one violation per segment is enough
    return violations


def find_test_network_violations(task_dir: Path) -> list[TestNetworkViolation]:
    """Scan a task's ``tests/test.sh`` for offline-policy violations.

    Returns an empty list if the file does not exist (nothing to check) or is
    clean.
    """
    test_sh = Path(task_dir) / "tests" / "test.sh"
    if not test_sh.exists():
        return []
    text = test_sh.read_text(encoding="utf-8", errors="ignore")
    return scan_test_script(text)


def format_violations(task_dir: Path, violations: list[TestNetworkViolation]) -> str:
    """Human-readable multi-line message describing violations."""
    header = (
        f"tests/test.sh in '{Path(task_dir).name}' installs dependencies or accesses "
        "the network at test time. This is forbidden by the offline-tests policy: "
        "all dependencies/tools/builds must be in the Dockerfile (build time), and the "
        "verifier runs with no network (network_mode=no-network)."
    )
    body = "\n".join(str(v) for v in violations)
    return f"{header}\n{body}"


@dataclass(frozen=True)
class DockerfileGitLeakViolation:
    """A Dockerfile that applies bug.patch without removing .git afterwards."""

    line_number: int
    reason: str

    def __str__(self) -> str:
        return f"  line {self.line_number}: {self.reason}"


_RUN_LINE_RE = re.compile(r"^\s*RUN\b(.*)$", re.IGNORECASE)
_BUG_PATCH_APPLY_RE = re.compile(r"\b(?:patch|git\s+apply)\b[^\n]*bug\.patch")
_RM_GIT_RE = re.compile(
    r"(?:\brm\s+(?:-[a-zA-Z]*[rf][a-zA-Z]*\s+)*[^\n;|&]*\.git(?:\b|/|\s|$)"
    r"|\bfind\b[^\n]*-name\s+['\"]?\.git['\"]?[^\n]*(?:-delete|-exec\s+rm\b))"
)


def _iter_dockerfile_instructions(dockerfile_text: str) -> list[tuple[int, str]]:
    """Return ``(start_line_number, joined_instruction)`` pairs for a Dockerfile."""
    instructions: list[tuple[int, str]] = []
    lines = dockerfile_text.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        start = i + 1
        parts = [raw]
        while parts[-1].rstrip().endswith("\\") and i + 1 < len(lines):
            parts[-1] = parts[-1].rstrip()[:-1]
            i += 1
            next_line = lines[i]
            if next_line.strip().startswith("#"):
                continue
            parts.append(next_line.strip())
        instructions.append((start, " ".join(parts)))
        i += 1
    return instructions


def scan_dockerfile_git_leak(dockerfile_text: str) -> list[DockerfileGitLeakViolation]:
    """Check that any Dockerfile applying ``bug.patch`` deletes ``.git`` afterwards.

    Because tasks clone HEAD (with the fix applied) and revert via ``bug.patch``,
    retaining ``.git`` exposes the golden solution via ``git diff`` or
    ``git checkout -- .``. If a build or test tool needs a ``.git`` directory,
    the Dockerfile must delete ``.git`` first and re-init a clean commit from
    the patched BASE state.
    """
    last_patch_line: int | None = None
    removed_after_patch = False

    for line_no, instr in _iter_dockerfile_instructions(dockerfile_text):
        m = _RUN_LINE_RE.match(instr)
        if not m:
            continue
        body = m.group(1)
        patch_match = _BUG_PATCH_APPLY_RE.search(body)
        if patch_match:
            last_patch_line = line_no
            # Allow `rm -rf .git` in the same RUN layer if it follows bug.patch.
            removed_after_patch = bool(_RM_GIT_RE.search(body[patch_match.end() :]))
        elif last_patch_line is not None and _RM_GIT_RE.search(body):
            removed_after_patch = True

    if last_patch_line is not None and not removed_after_patch:
        return [
            DockerfileGitLeakViolation(
                line_number=last_patch_line,
                reason=(
                    "bug.patch is applied without removing .git afterwards "
                    "(golden HEAD fix remains recoverable via `git diff` / `git checkout -- .`)"
                ),
            )
        ]
    return []


def find_git_history_violations(task_dir: Path) -> list[DockerfileGitLeakViolation]:
    """Scan a task's ``environment/Dockerfile`` for retained ``.git`` history."""
    dockerfile = Path(task_dir) / "environment" / "Dockerfile"
    if not dockerfile.exists():
        return []
    text = dockerfile.read_text(encoding="utf-8", errors="ignore")
    return scan_dockerfile_git_leak(text)


def format_git_leak_violations(
    task_dir: Path, violations: list[DockerfileGitLeakViolation]
) -> str:
    """Human-readable multi-line message describing Dockerfile .git leaks."""
    header = (
        f"environment/Dockerfile in '{Path(task_dir).name}' keeps .git after applying "
        "bug.patch. Remove .git (e.g. `RUN rm -rf /app/src/.git`) after patching; if a "
        "build/test tool requires a .git directory, delete .git first and re-init a "
        "fresh single-commit repo from the patched BASE state."
    )
    body = "\n".join(str(v) for v in violations)
    return f"{header}\n{body}"


def _main(argv: list[str]) -> int:
    """CLI/pre-commit entry: scan task dir(s) or a dataset root; exit 1 on violations."""
    if not argv:
        print("usage: python -m swegen.tools.policy <task_dir | dataset_dir> ...", file=sys.stderr)
        return 2

    # Expand each argument: a task dir (has tests/test.sh) is checked directly;
    # otherwise treat it as a dataset root and check each task subdirectory.
    task_dirs: list[Path] = []
    for arg in argv:
        p = Path(arg)
        if (p / "tests" / "test.sh").exists():
            task_dirs.append(p)
        elif p.is_dir():
            task_dirs.extend(
                d for d in sorted(p.iterdir()) if (d / "tests" / "test.sh").exists()
            )

    # No resolvable tasks almost always means a wrong/empty path argument; exit non-zero
    # (distinct from the violation code) so pre-commit/CI don't treat it as a passing scan.
    if not task_dirs:
        print(
            "policy: no tasks with tests/test.sh found in given paths (check the path)",
            file=sys.stderr,
        )
        return 2

    had_violation = False
    for task_dir in task_dirs:
        violations = find_test_network_violations(task_dir)
        if violations:
            had_violation = True
            print(format_violations(task_dir, violations), file=sys.stderr)
        git_violations = find_git_history_violations(task_dir)
        if git_violations:
            had_violation = True
            print(format_git_leak_violations(task_dir, git_violations), file=sys.stderr)
    return 1 if had_violation else 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
