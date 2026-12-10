"""Guard: the production image installs its dependencies from uv.lock only (F053).

Until 2026-09-29 the builder ran `pip install .`, which re-resolved every
dependency at build time: production got whatever PyPI served that minute,
including majors no test had seen (webauthn 3.0.1 appeared 2026-09-25 while
the suite ran 2.7.1), and the Dependabot alerts on uv.lock described the test
venv rather than production. The builder now exports the
lock with hashes and pip installs it with --require-hashes; the project itself
follows with --no-deps. Text checks in the style of the D12 guard in
tests/test_version.py.
"""
from __future__ import annotations

import posixpath
import re
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

Instruction = tuple[str, str]  # (stage name, instruction with continuations joined)

_FROM = re.compile(r"^FROM\s+(\S+)(?:\s+AS\s+(\S+))?", re.IGNORECASE)
_PINNED_UV = re.compile(
    r"^COPY\s+--from=ghcr\.io/astral-sh/uv:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}\s+/uv\s",
    re.IGNORECASE,
)


# Both images install from a uv.lock (app since F053, sidecar since a69 after
# incident 06b045ce). Each entry: (Dockerfile, build context).
IMAGES = {
    "app": (REPO / "Dockerfile", REPO),
    "sidecar": (REPO / "sidecar" / "Dockerfile", REPO / "sidecar"),
}


def _instructions(image: str = "app") -> list[Instruction]:
    stage = ""
    result: list[Instruction] = []
    pending = ""
    for raw in IMAGES[image][0].read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        instruction = " ".join((pending + line).split())
        pending = ""
        match = _FROM.match(instruction)
        if match:
            stage = match.group(2) or match.group(1)
        result.append((stage, instruction))
    assert not pending, "Dockerfile ends inside a line continuation"
    return result


def _run_commands(image: str = "app") -> list[str]:
    """Every shell command of every RUN, split at &&."""
    commands: list[str] = []
    for _, instruction in _instructions(image):
        if instruction.upper().startswith("RUN "):
            commands.extend(part.strip() for part in instruction[4:].split("&&"))
    return commands


_PIP_INSTALL = re.compile(r"\bpip3?\s+install\b")
_PIP_CHECK = re.compile(r"\bpip3?\s+check\b")


def _is_local(target: str) -> bool:
    return target == "." or target.startswith(("./", "/"))


def _unpinned_installs(commands: list[str]) -> list[str]:
    """pip installs that can fetch a package from PyPI without a hash check.

    Allowed are a hashed requirements file (`--require-hashes -r …`) and local
    paths with --no-deps, which resolve nothing. `--no-deps somepkg` still
    downloads somepkg unhashed, so the targets must be local.
    """
    unpinned: list[str] = []
    for command in commands:
        match = _PIP_INSTALL.search(command)
        if not match:
            continue
        args = command[match.end():].split()
        if "--require-hashes" in args and "-r" in args:
            continue
        targets = [arg for arg in args if not arg.startswith("-")]
        if ("--no-deps" in args and "-r" not in args
                and targets and all(_is_local(t) for t in targets)):
            continue
        unpinned.append(command)
    return unpinned


def _dockerignore_excludes(path: str, lines: list[str]) -> bool:
    """Whether .dockerignore `lines` keep the root-level file `path` out of the context.

    Follows Docker's reading: comments only at column 0, patterns cleaned and
    relative to the context root, `**/` matches zero directories too, `!`
    re-includes, and the last matching line wins.
    """
    excluded = False
    for raw in lines:
        if raw.startswith("#") or not raw.strip():
            continue
        line = raw.strip()
        negated = line.startswith("!")
        pattern = posixpath.normpath(line[1:].strip() if negated else line).lstrip("/")
        while pattern.startswith("**/"):
            pattern = pattern[3:]
        if fnmatchcase(path, pattern):
            excluded = not negated
    return excluded


def test_guard_flags_installs_that_bypass_the_lock() -> None:
    bypassing = [
        "pip3 install requests",
        "python -m pip  install requests",
        "pip install --no-deps somepkg",
        "pip install --no-deps -r requirements.txt",
        "pip install --no-deps . somepkg",
    ]
    assert _unpinned_installs(bypassing) == bypassing
    assert _unpinned_installs([
        "pip install --prefix=/install --require-hashes --only-binary=:all: -r req.txt",
        "pip install --prefix=/install --no-deps --no-cache-dir .",
        "pip install --prefix /install --no-deps ./src/pkg",
        "python -m pip check",
    ]) == []


def test_guard_reads_dockerignore_like_docker() -> None:
    assert _dockerignore_excludes("uv.lock", ["*.lock"])
    assert _dockerignore_excludes("uv.lock", ["**/*.lock"])
    assert _dockerignore_excludes("uv.lock", ["/uv.lock"])
    assert _dockerignore_excludes("uv.lock", ["./uv.lock"])
    assert _dockerignore_excludes("uv.lock", ["!uv.lock", "*.lock"])  # last match wins
    assert not _dockerignore_excludes("uv.lock", ["*.lock", "!uv.lock"])
    assert not _dockerignore_excludes("uv.lock", ["# uv.lock", "sidecar/uv.lock", "*.lockx"])


@pytest.mark.parametrize("image", IMAGES)
def test_dependencies_come_from_the_lock_with_hashes(image: str) -> None:
    commands = _run_commands(image)
    exports = [c for c in commands if c.startswith("uv export")]
    assert len(exports) == 1, f"expected one `uv export`, got {exports}"
    for flag in ("--locked", "--no-dev", "--no-emit-project"):
        assert flag in exports[0].split(), f"`uv export` lacks {flag}: {exports[0]}"
    # --frozen exports a lock that no longer matches pyproject without a word:
    # a stale lock (main on 2026-09-29, still 2.0.0a19) built green and shipped
    # anyio 4.13.0 and cryptography 48.0.0. --locked stops the build instead.
    assert "--frozen" not in exports[0].split(), f"`uv export` must not use --frozen: {exports[0]}"

    installs = [c for c in commands if _PIP_INSTALL.search(c)]
    hashed = [c for c in installs if "--require-hashes" in c.split() and " -r " in f" {c} "]
    assert hashed, f"no `pip install --require-hashes -r …` in {installs}"
    # An sdist fallback would build with setuptools & co. fetched without a hash.
    wheel_only = [c for c in hashed if "--only-binary=:all:" in c.split()]
    assert wheel_only, f"lock install must be wheel-only (--only-binary=:all:): {hashed}"
    unguarded = _unpinned_installs(commands)
    assert not unguarded, (
        f"pip install without --require-hashes or --no-deps resolves from PyPI: {unguarded}"
    )


@pytest.mark.parametrize("image", IMAGES)
def test_builder_checks_the_installed_requirements(image: str) -> None:
    """`pip check` over /install after the last install, still in the builder.

    --no-deps installs ocellio without looking at its requirements; pip check
    is the step that compares them with what the lock put into /install.
    """
    instructions = _instructions(image)
    runtime = [stage for stage, text in instructions if _FROM.match(text)][-1]
    commands = [
        part.strip()
        for stage, text in instructions
        if stage != runtime and text.upper().startswith("RUN ")
        for part in text[4:].split("&&")
    ]
    installs = [i for i, c in enumerate(commands) if _PIP_INSTALL.search(c)]
    checks = [
        i for i, c in enumerate(commands)
        if _PIP_CHECK.search(c) and "/install/" in c
    ]
    assert installs, "no pip install in the builder"
    assert checks and max(checks) > max(installs), (
        f"no `pip check` against /install after the last install: {commands}"
    )


@pytest.mark.parametrize("image", IMAGES)
def test_uv_is_pinned_by_digest_and_stays_out_of_runtime(image: str) -> None:
    instructions = _instructions(image)
    stages = [stage for stage, text in instructions if _FROM.match(text)]
    runtime = stages[-1]
    assert any(
        _PINNED_UV.match(text) for stage, text in instructions if stage != runtime
    ), "uv must come from ghcr.io/astral-sh/uv:<version>@sha256:<digest> in the builder"
    leaked = [text for stage, text in instructions
              if stage == runtime and re.search(r"\buv\b", text)]
    assert not leaked, f"uv referenced in the runtime stage: {leaked}"


@pytest.mark.parametrize("image", IMAGES)
def test_lock_reaches_the_build_context(image: str) -> None:
    copies = [text for _, text in _instructions(image) if text.upper().startswith("COPY ")]
    assert any("uv.lock" in text.split() for text in copies), "uv.lock is never copied"
    context = IMAGES[image][1]
    assert (context / "uv.lock").is_file(), f"{context}/uv.lock is missing"
    ignore = context / ".dockerignore"
    lines = ignore.read_text().splitlines() if ignore.is_file() else []
    assert not _dockerignore_excludes("uv.lock", lines), f"{ignore} drops uv.lock"
