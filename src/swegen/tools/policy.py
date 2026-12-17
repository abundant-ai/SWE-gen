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

import json
import posixpath
import re
import shlex
import sys
from dataclasses import dataclass, field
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


_FROM_LINE_RE = re.compile(
    r"^\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", re.IGNORECASE
)
_COPY_FROM_RE = re.compile(r"^\s*COPY\s+.*--from=(\S+)\s+(.+)$", re.IGNORECASE)
_ENV_LINE_RE = re.compile(r"^\s*(?:ENV|ARG)\s+(.+)$", re.IGNORECASE)
_WORKDIR_LINE_RE = re.compile(r"^\s*WORKDIR\s+(.+)$", re.IGNORECASE)
_RUN_LINE_RE = re.compile(r"^\s*RUN\s+(?:--\S+\s+)*(.*)$", re.IGNORECASE)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_SHELL_PREFIX_WORDS = frozenset(
    {"if", "then", "elif", "else", "do", "while", "until", "!", "sudo", "command", "env"}
)
_STMT_SEPARATORS = frozenset({";", "&&", "||", "&"})


@dataclass
class _StageState:
    workdir: str = "/"
    env: dict[str, str] = field(default_factory=dict)
    symlinks: dict[str, str] = field(default_factory=dict)
    patch_line: int | None = None
    patched_dir: str | None = None
    removed: bool = False


def _iter_dockerfile_instructions(dockerfile_text: str) -> list[tuple[int, str]]:
    """Return ``(start_line_number, joined_instruction)`` pairs for a Dockerfile.

    Matches Docker's line-continuation behavior: comment and blank lines
    appearing inside a ``\\``-continued instruction are skipped without ending
    the continuation.
    """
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
        while parts[-1].rstrip().endswith("\\"):
            parts[-1] = parts[-1].rstrip()[:-1]
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i].strip().startswith("#")):
                i += 1
            if i >= len(lines):
                break
            parts.append(lines[i].strip())
        instructions.append((start, " ".join(parts)))
        i += 1
    return instructions


def _expand_vars(text: str, env: dict[str, str]) -> str:
    """Expand ``$VAR`` and ``${VAR}`` references known from Dockerfile ``ENV``/``ARG``."""
    return _VAR_REF_RE.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), text)


def _apply_symlinks(path: str, symlinks: dict[str, str] | None) -> str:
    """Resolve known Dockerfile ``ln -s`` directory aliases on *path*."""
    if not symlinks:
        return path
    for _ in range(4):
        changed = False
        for link, target in symlinks.items():
            if path == link:
                path = target
                changed = True
                break
            prefix = link.rstrip("/") + "/"
            if path.startswith(prefix):
                path = posixpath.normpath(posixpath.join(target, path[len(prefix) :]))
                changed = True
                break
        if not changed:
            break
    return path


def _resolve_posix(
    cwd: str,
    target: str,
    env: dict[str, str] | None = None,
    symlinks: dict[str, str] | None = None,
) -> str:
    """Resolve *target* against POSIX *cwd* without touching the host filesystem."""
    cleaned = target.strip().strip("\"'")
    if env:
        cleaned = _expand_vars(cleaned, env)
    if cleaned.startswith("/") or cleaned.startswith("$"):
        resolved = posixpath.normpath(cleaned)
    else:
        resolved = posixpath.normpath(posixpath.join(cwd, cleaned))
    return _apply_symlinks(resolved, symlinks)


def _tokenize_shell(script: str) -> list[str]:
    """Tokenize a shell script, stripping unquoted ``#`` comments."""
    lex = shlex.shlex(script, posix=True, punctuation_chars=";|&<>()")
    lex.commenters = "#"
    lex.whitespace_split = True
    try:
        return list(lex)
    except ValueError:
        # Fallback for unbalanced quotes: strip comments line-by-line and split crudely.
        tokens: list[str] = []
        for raw_line in script.splitlines():
            clean = _strip_comment(raw_line)
            tokens.extend(re.findall(r"&&|\|\||[;|&<>()]|\S+", clean))
        return tokens


def _parse_run_statements(run_body: str) -> list[list[list[str]]]:
    """Parse a Dockerfile RUN body (shell or JSON exec form) into statements of pipelines.

    Returns a list of statements, where each statement is a list of pipeline
    commands (each command is an argv ``list[str]``). Preserves ``(`` / ``)``
    as single-token markers so subshell ``cd`` calls stay scoped.
    """
    stripped = run_body.strip()
    if stripped.startswith("["):
        try:
            argv = json.loads(stripped)
        except json.JSONDecodeError:
            argv = None
        if isinstance(argv, list) and all(isinstance(x, str) for x in argv):
            if (
                len(argv) >= 3
                and posixpath.basename(argv[0]) in ("sh", "bash", "dash")
                and argv[1] in ("-c", "-lc", "-ec")
            ):
                return _parse_run_statements(argv[2])
            return [[argv]] if argv else []

    tokens = _tokenize_shell(run_body)
    statements: list[list[list[str]]] = []
    pipeline: list[list[str]] = []
    cmd: list[str] = []

    def flush_cmd() -> None:
        nonlocal cmd
        while cmd and (cmd[0] in _SHELL_PREFIX_WORDS or _ENV_ASSIGN_RE.match(cmd[0])):
            cmd = cmd[1:]
        if cmd:
            pipeline.append(cmd)
            cmd = []

    def flush_stmt() -> None:
        nonlocal pipeline
        flush_cmd()
        if pipeline:
            statements.append(pipeline)
            pipeline = []

    for tok in tokens:
        if tok in ("(", ")"):
            flush_stmt()
            statements.append([[tok]])
        elif tok in _STMT_SEPARATORS:
            flush_stmt()
        elif tok == "|":
            flush_cmd()
        else:
            cmd.append(tok)
    flush_stmt()

    # Unwrap inline `sh -c '...'` / `bash -c '...'` statements.
    expanded: list[list[list[str]]] = []
    for stmt in statements:
        if (
            len(stmt) == 1
            and len(stmt[0]) >= 3
            and posixpath.basename(stmt[0][0]) in ("sh", "bash", "dash")
            and stmt[0][1] in ("-c", "-lc", "-ec")
        ):
            expanded.extend(_parse_run_statements(stmt[0][2]))
        else:
            expanded.append(stmt)
    return expanded


def _has_recursive_rm_flag(args: list[str]) -> bool:
    """Return True if *args* (after ``rm``) includes ``-r``, ``-R``, or ``--recursive``."""
    for tok in args:
        if tok == "--":
            break
        if tok == "--recursive":
            return True
        if tok.startswith("-") and not tok.startswith("--") and ("r" in tok[1:] or "R" in tok[1:]):
            return True
    return False


def _rm_targets(args: list[str]) -> list[str]:
    """Return positional path arguments passed to ``rm``."""
    targets: list[str] = []
    after_double_dash = False
    for tok in args:
        if not after_double_dash and tok == "--":
            after_double_dash = True
            continue
        if not after_double_dash and tok.startswith("-"):
            continue
        targets.append(tok)
    return targets


def _command_applies_bug_patch(
    pipeline: list[list[str]], cwd: str, env: dict[str, str]
) -> str | None:
    """If *pipeline* applies ``bug.patch``, return the target repo directory; else None."""
    mentions_bug_patch = any("bug.patch" in tok for cmd in pipeline for tok in cmd)
    if not mentions_bug_patch:
        return None

    for cmd in pipeline:
        exe = posixpath.basename(cmd[0])
        if exe == "patch":
            # Support `patch -d <dir> ...` / `patch --directory=<dir> ...`.
            for idx, tok in enumerate(cmd[1:], start=1):
                if tok in ("-d", "--directory") and idx + 1 < len(cmd):
                    return _resolve_posix(cwd, cmd[idx + 1], env)
                if tok.startswith("--directory="):
                    return _resolve_posix(cwd, tok.split("=", 1)[1], env)
            return cwd
        if exe == "git" and "apply" in cmd[1:]:
            for idx, tok in enumerate(cmd[1:], start=1):
                if tok == "-C" and idx + 1 < len(cmd):
                    return _resolve_posix(cwd, cmd[idx + 1], env)
            return cwd
    return None


def _is_same_or_ancestor(root: str, target: str) -> bool:
    return root == target or target.startswith(root.rstrip("/") + "/")


def _pipeline_removes_repo_git(
    pipeline: list[list[str]],
    cwd: str,
    patched_dir: str,
    env: dict[str, str],
    symlinks: dict[str, str],
) -> bool:
    """Return True iff *pipeline* recursively removes ``<patched_dir>/.git``."""
    repo_git = posixpath.normpath(posixpath.join(_apply_symlinks(patched_dir, symlinks), ".git"))

    for idx, cmd in enumerate(pipeline):
        exe = posixpath.basename(cmd[0])
        if exe == "rm":
            args = cmd[1:]
            if not _has_recursive_rm_flag(args):
                continue
            for target in _rm_targets(args):
                if _resolve_posix(cwd, target, env, symlinks) == repo_git:
                    return True

        elif exe == "find":
            args = cmd[1:]
            # Collect search root paths (everything before first option/predicate).
            roots: list[str] = []
            pred_start = 0
            for j, tok in enumerate(args):
                if tok.startswith("-") or tok in ("!", "(", ")"):
                    pred_start = j
                    break
                roots.append(_resolve_posix(cwd, tok, env, symlinks))
            else:
                pred_start = len(args)
            if not roots:
                roots = [cwd]
            if not any(_is_same_or_ancestor(r, patched_dir) for r in roots):
                continue

            preds = args[pred_start:]
            # Must match `.git` and not exclude directories via `-type f`.
            matches_git_name = any(
                preds[j] in ("-name", "-iname") and j + 1 < len(preds) and preds[j + 1] == ".git"
                for j in range(len(preds))
            )
            excludes_dirs = any(
                (preds[j] == "-type" and j + 1 < len(preds) and preds[j + 1] != "d")
                or (preds[j] == "-maxdepth" and j + 1 < len(preds) and preds[j + 1] == "0")
                for j in range(len(preds))
            )
            if not matches_git_name or excludes_dirs:
                continue

            # Check `-exec rm -rf ...` (note: `-delete` fails on non-empty `.git` directories).
            for j, tok in enumerate(preds):
                if tok in ("-exec", "-execdir") and j + 1 < len(preds):
                    if posixpath.basename(preds[j + 1]) == "rm":
                        exec_args = []
                        for k in range(j + 2, len(preds)):
                            if preds[k] in (";", "+"):
                                break
                            exec_args.append(preds[k])
                        if _has_recursive_rm_flag(exec_args):
                            return True

            # Check `find ... -name .git | xargs ... rm -rf`.
            if idx + 1 < len(pipeline) and posixpath.basename(pipeline[idx + 1][0]) == "xargs":
                xargs_cmd = pipeline[idx + 1][1:]
                for j, tok in enumerate(xargs_cmd):
                    if posixpath.basename(tok) == "rm" and _has_recursive_rm_flag(
                        xargs_cmd[j + 1 :]
                    ):
                        return True

    return False


def scan_dockerfile_git_leak(dockerfile_text: str) -> list[DockerfileGitLeakViolation]:
    """Check that any Dockerfile stage applying ``bug.patch`` deletes its ``.git``.

    Because tasks clone HEAD (with the fix applied) and revert via ``bug.patch``,
    retaining ``.git`` exposes the golden solution via ``git diff`` or
    ``git checkout -- .``. If a build or test tool needs a ``.git`` directory,
    the Dockerfile must delete ``.git`` first and re-init a clean commit from
    the patched BASE state.
    """
    stages_by_alias: dict[str, _StageState] = {}
    stage = _StageState()
    stage_idx = 0

    for line_no, instr in _iter_dockerfile_instructions(dockerfile_text):
        from_match = _FROM_LINE_RE.match(instr)
        if from_match:
            base_image = from_match.group(1).lower()
            alias = from_match.group(2).lower() if from_match.group(2) else None
            if base_image in stages_by_alias:
                parent = stages_by_alias[base_image]
                stage = _StageState(
                    workdir=parent.workdir,
                    env=dict(parent.env),
                    symlinks=dict(parent.symlinks),
                    patch_line=parent.patch_line,
                    patched_dir=parent.patched_dir,
                    removed=parent.removed,
                )
            else:
                stage = _StageState()
            stages_by_alias[str(stage_idx)] = stage
            stage_idx += 1
            if alias:
                stages_by_alias[alias] = stage
            continue

        env_match = _ENV_LINE_RE.match(instr)
        if env_match:
            env_tokens = _tokenize_shell(env_match.group(1))
            if any("=" in t for t in env_tokens):
                for tok in env_tokens:
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        stage.env[k] = _expand_vars(v, stage.env)
            elif len(env_tokens) >= 2:
                stage.env[env_tokens[0]] = _expand_vars(" ".join(env_tokens[1:]), stage.env)
            continue

        copy_from_match = _COPY_FROM_RE.match(instr)
        if copy_from_match:
            src_stage = stages_by_alias.get(copy_from_match.group(1).lower())
            if (
                src_stage is not None
                and src_stage.patch_line is not None
                and src_stage.patched_dir is not None
                and not src_stage.removed
            ):
                # Propagate leak if COPY --from copies the patched repo directory into this stage.
                rest = [t for t in _tokenize_shell(copy_from_match.group(2)) if not t.startswith("-")]
                if len(rest) >= 2:
                    dst = _resolve_posix(stage.workdir, rest[-1], stage.env)
                    for src in rest[:-1]:
                        src_norm = _resolve_posix("/", src, src_stage.env)
                        if _is_same_or_ancestor(src_norm, src_stage.patched_dir):
                            rel = posixpath.relpath(src_stage.patched_dir, src_norm)
                            mapped = dst if rel == "." else _resolve_posix(dst, rel, stage.env)
                            stage.patch_line = src_stage.patch_line
                            stage.patched_dir = mapped
                            stage.removed = False
                            break
            continue

        wd_match = _WORKDIR_LINE_RE.match(instr)
        if wd_match:
            stage.workdir = _resolve_posix(
                stage.workdir, wd_match.group(1), stage.env, stage.symlinks
            )
            continue

        run_match = _RUN_LINE_RE.match(instr)
        if not run_match:
            continue

        cwd = stage.workdir
        cwd_stack: list[str] = []
        for stmt in _parse_run_statements(run_match.group(1)):
            if stmt == [["("]]:
                cwd_stack.append(cwd)
                continue
            if stmt == [[")"]]:
                if cwd_stack:
                    cwd = cwd_stack.pop()
                continue

            # Track sequential `cd <dir>` within the RUN instruction.
            if len(stmt) == 1 and stmt[0][0] == "cd" and len(stmt[0]) >= 2:
                dest = _expand_vars(stmt[0][1], stage.env)
                if not dest.startswith("$"):
                    cwd = _resolve_posix(cwd, dest, stage.env, stage.symlinks)
                continue

            # Track `ln -s <target> <link>` aliases (e.g. GOPATH repo symlinked to /app/src).
            if len(stmt) == 1 and posixpath.basename(stmt[0][0]) == "ln":
                ln_args = stmt[0][1:]
                is_symlink = any(
                    t == "--symbolic" or (t.startswith("-") and not t.startswith("--") and "s" in t[1:])
                    for t in ln_args
                )
                pos = [t for t in ln_args if not t.startswith("-")]
                if is_symlink and len(pos) == 2:
                    target = _resolve_posix(cwd, pos[0], stage.env, stage.symlinks)
                    link = _resolve_posix(cwd, pos[1], stage.env)
                    stage.symlinks[link] = target
                continue

            patched_dir = _command_applies_bug_patch(stmt, cwd, stage.env)
            if patched_dir is not None:
                stage.patch_line = line_no
                stage.patched_dir = _apply_symlinks(patched_dir, stage.symlinks)
                stage.removed = False
                continue

            if (
                stage.patch_line is not None
                and stage.patched_dir is not None
                and _pipeline_removes_repo_git(
                    stmt, cwd, stage.patched_dir, stage.env, stage.symlinks
                )
            ):
                stage.removed = True

    if stage.patch_line is not None and not stage.removed:
        return [
            DockerfileGitLeakViolation(
                line_number=stage.patch_line,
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
