"""Approval-gated validation and rollback for model-proposed source patches."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from uuid import uuid4

MAX_PATCH_BYTES = 256 * 1024
MAX_PATCH_FILES = 20
MAX_COMMAND_OUTPUT = 2_000
DEFAULT_TIMEOUT_SECONDS = 120
_ALLOWED_SUFFIXES = frozenset({".py", ".md"})
_PROTECTED_FILES = frozenset(
    {
        "audit.py",
        "avatar_control.py",
        "avatar_protocol.py",
        "diagnostics.py",
        "diagnostic_analyzer.py",
        "egress.py",
        "identity.py",
        "llama_cpp.py",
        "network_access.py",
        "permissions.py",
        "registry.py",
        "storage.py",
    }
)
_PROTECTED_DIRECTORIES = frozenset(
    {
        ".github",
        ".git",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
        "packaging",
        "venv",
    }
)
_DIFF_HEADER = re.compile(r"^diff --git a/(.+) b/(.+)$")
_PROPOSAL_ID = re.compile(r"^[0-9a-f]{32}$")


class RepairError(RuntimeError):
    """Raised when a proposed patch cannot be safely inspected or validated."""


@dataclass(frozen=True, slots=True)
class RepairCheck:
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True, slots=True)
class RepairProposal:
    proposal_id: str
    base_commit: str
    changed_files: tuple[str, ...]
    patch_sha256: str
    checks: tuple[RepairCheck, ...]
    ready_for_review: bool
    tests_pending: bool = True


@dataclass(frozen=True, slots=True)
class RepairApplyResult:
    applied: bool
    changed_files: tuple[str, ...]
    checks: tuple[RepairCheck, ...]
    message: str


def _safe_patch_path(raw: str) -> str:
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw) > 240
        or "\\" in raw
        or "\x00" in raw
        or raw.startswith(("/", "~"))
        or ":" in raw
    ):
        raise RepairError("Patch contains an unsafe file path")
    path = PurePosixPath(raw)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in raw.split("/")):
        raise RepairError("Patch contains a path traversal")
    if any(ord(char) < 32 for char in raw):
        raise RepairError("Patch path contains control characters")
    if any(part.endswith((".", " ")) for part in path.parts):
        raise RepairError("Patch path is not valid on Windows")
    if any(
        re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", part, re.IGNORECASE)
        for part in path.parts
    ):
        raise RepairError("Patch path uses a reserved Windows device name")
    if any(part.casefold() in _PROTECTED_DIRECTORIES for part in path.parts):
        raise RepairError("Patch targets a protected directory")
    if path.suffix.casefold() not in _ALLOWED_SUFFIXES:
        raise RepairError("Only existing Python and Markdown files may be patched")
    if path.name.casefold() in _PROTECTED_FILES:
        raise RepairError("Patch targets a protected security file")
    return path.as_posix()


def _safe_tracked_path(raw: str) -> str:
    """Validate a trusted Git path for copying; do not apply patch allowlist rules."""
    if (
        not raw
        or raw.startswith("/")
        or "\\" in raw
        or "\x00" in raw
        or ":" in raw
        or any(part in {"", ".", ".."} for part in raw.split("/"))
    ):
        raise RepairError("Git returned an unsafe tracked file path")
    parts = PurePosixPath(raw).parts
    if any(part.endswith((".", " ")) for part in parts):
        raise RepairError("Tracked path is not valid on Windows")
    if any(
        re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", part, re.IGNORECASE)
        for part in parts
    ):
        raise RepairError("Tracked path uses a reserved Windows device name")
    return PurePosixPath(raw).as_posix()


def validate_patch(patch: str, project_root: Path) -> tuple[str, ...]:
    """Validate a text-only patch against the project's existing safe file set."""
    if not isinstance(patch, str) or not patch.strip():
        raise RepairError("Patch text is required")
    try:
        patch_size = len(patch.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise RepairError("Patch is not valid UTF-8 text") from exc
    if patch_size > MAX_PATCH_BYTES or "\x00" in patch:
        raise RepairError("Patch exceeds the size limit or contains binary data")
    forbidden_markers = (
        "GIT binary patch",
        "Binary files ",
        "new file mode ",
        "deleted file mode ",
        "rename from ",
        "rename to ",
        "copy from ",
        "copy to ",
        "old mode ",
        "new mode ",
    )
    if any(marker in patch for marker in forbidden_markers):
        raise RepairError("Binary, rename, add, delete and mode-change patches are blocked")

    root = project_root.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise RepairError("Project root must be a directory")
    changed: list[str] = []
    current_path = ""
    has_hunk = False
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            if current_path and not has_hunk:
                raise RepairError("Each changed file must contain at least one patch hunk")
            match = _DIFF_HEADER.fullmatch(line)
            if match is None:
                raise RepairError("Patch contains an unsupported diff header")
            left = _safe_patch_path(match.group(1))
            right = _safe_patch_path(match.group(2))
            if left != right:
                raise RepairError("File renames are not allowed")
            if any(item.casefold() == left.casefold() for item in changed):
                raise RepairError("Patch contains duplicate file sections")
            changed.append(left)
            current_path = left
            has_hunk = False
            if len(changed) > MAX_PATCH_FILES:
                raise RepairError("Patch changes too many files")
            candidate = root.joinpath(*PurePosixPath(left).parts)
            cursor = root
            for part in PurePosixPath(left).parts:
                cursor = cursor / part
                if cursor.is_symlink():
                    raise RepairError("Patch cannot target symbolic links")
            try:
                candidate.resolve(strict=True).relative_to(root)
            except (OSError, ValueError) as exc:
                raise RepairError("Patch path escapes the project root") from exc
            if not candidate.is_file():
                raise RepairError("Patch may modify existing files only")
        elif line.startswith("--- ") or line.startswith("+++ "):
            if not current_path:
                raise RepairError("Patch file headers must follow a diff section")
            marker, raw_path = line[:4], line[4:]
            if raw_path == "/dev/null":
                raise RepairError("Patch may not add or delete files")
            expected = ("a/" if marker == "--- " else "b/") + current_path
            if raw_path != expected:
                raise RepairError("Patch file headers do not match the diff path")
        elif line.startswith("@@"):
            if not current_path:
                raise RepairError("Patch hunk is missing a file section")
            has_hunk = True
    if not changed or not has_hunk:
        raise RepairError("Patch contains no supported file changes")
    return tuple(changed)


class RepairProposalService:
    """Tests static properties before approval; runs project tests only after approval."""

    def __init__(
        self,
        project_root: Path,
        proposals_directory: Path,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        python_command: tuple[str, ...] | None = None,
    ) -> None:
        self.project_root = Path(project_root).expanduser().resolve()
        self.proposals_directory = Path(proposals_directory).expanduser().resolve()
        self.timeout_seconds = max(10, min(int(timeout_seconds), 600))
        self.python_command = (
            tuple(python_command)
            if python_command is not None
            else self._discover_python_command()
        )
        try:
            self.proposals_directory.relative_to(self.project_root)
        except ValueError:
            pass
        else:
            raise RepairError("Proposal storage must be outside the source project")

    def _discover_python_command(self) -> tuple[str, ...]:
        if not getattr(sys, "frozen", False):
            return (sys.executable,)
        candidates: list[tuple[str, ...]] = []
        for executable in ("python", "python3"):
            located = shutil.which(executable)
            if located:
                candidates.append((located,))
        launcher = shutil.which("py")
        if launcher:
            candidates.append((launcher, "-3.11"))
        for candidate in candidates:
            try:
                result = subprocess.run(
                    [
                        *candidate,
                        "-c",
                        "import sys; raise SystemExit(sys.version_info < (3, 11))",
                    ],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if result.returncode == 0:
                return candidate
        raise RepairError(
            "Safe repair validation requires an external Python 3.11+ installation"
        )

    def _module_available(self, module: str, cwd: Path) -> bool:
        result = self._run(
            [*self.python_command, "-c", f"import {module}"],
            cwd,
            check=False,
        )
        return result.returncode == 0

    def _run(
        self,
        command: list[str],
        cwd: Path,
        *,
        input_text: str | None = None,
        check: bool = True,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                command,
                cwd=cwd,
                input=input_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_seconds,
                shell=False,
                check=False,
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RepairError(f"Fixed validation tool failed: {type(exc).__name__}") from exc
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[:MAX_COMMAND_OUTPUT]
            raise RepairError(
                f"Validation command failed ({result.returncode}): {detail or 'no details'}"
            )
        return result

    def _repository_state(self) -> tuple[str, list[str]]:
        if not (self.project_root / ".git").exists():
            raise RepairError("Selected project is not a Git working tree")
        status = self._run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            self.project_root,
        ).stdout.strip()
        if status:
            raise RepairError(
                "Project has uncommitted or untracked changes; commit or back them up first"
            )
        head = self._run(["git", "rev-parse", "HEAD"], self.project_root).stdout.strip()
        tracked = self._run(["git", "ls-files", "-z"], self.project_root).stdout
        files = [item for item in tracked.split("\x00") if item]
        if not head or not files:
            raise RepairError("Git project has no committed source files")
        return head, files

    def _copy_tracked_files(self, sandbox: Path, tracked_files: list[str]) -> None:
        for raw in tracked_files:
            relative = _safe_tracked_path(raw)
            source = self.project_root.joinpath(*PurePosixPath(relative).parts)
            if source.is_symlink():
                continue
            try:
                resolved = source.resolve(strict=True)
                resolved.relative_to(self.project_root)
            except (OSError, ValueError):
                continue
            if not resolved.is_file():
                continue
            destination = sandbox.joinpath(*PurePosixPath(relative).parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(resolved, destination)

    def _static_checks(self, cwd: Path) -> tuple[RepairCheck, ...]:
        checks: list[RepairCheck] = []
        commands: list[tuple[str, list[str]]] = []
        if (cwd / "src").is_dir():
            commands.append(
                ("python_compile", [*self.python_command, "-m", "compileall", "-q", "src"])
            )
        else:
            checks.append(RepairCheck("python_compile", False, "src directory is missing"))
        if self._module_available("ruff", cwd):
            commands.append(("ruff", [*self.python_command, "-m", "ruff", "check", "."]))
        else:
            checks.append(RepairCheck("ruff", False, "Ruff is not installed"))
        for name, command in commands:
            try:
                result = self._run(command, cwd, check=False)
                output = (result.stdout or result.stderr).strip()
                checks.append(
                    RepairCheck(
                        name,
                        result.returncode == 0,
                        output[-MAX_COMMAND_OUTPUT:]
                        or ("passed" if result.returncode == 0 else "failed without details"),
                    )
                )
            except RepairError as exc:
                checks.append(RepairCheck(name, False, str(exc)[:MAX_COMMAND_OUTPUT]))
        return tuple(checks)

    def _run_project_tests(self, cwd: Path) -> tuple[RepairCheck, ...]:
        if not self._module_available("pytest", cwd):
            return (RepairCheck("pytest", False, "pytest is not installed"),)
        try:
            result = self._run(
                [
                    *self.python_command,
                    "-B",
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                ],
                cwd,
                check=False,
                env={
                    **os.environ,
                    "PYTHONPATH": str(cwd / "src"),
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
            )
        except RepairError as exc:
            return (RepairCheck("pytest", False, str(exc)[:MAX_COMMAND_OUTPUT]),)
        output = (result.stdout or result.stderr).strip()
        return (
            RepairCheck(
                "pytest",
                result.returncode == 0,
                output[-MAX_COMMAND_OUTPUT:]
                or ("passed" if result.returncode == 0 else "failed without details"),
            ),
        )

    def propose(self, patch: str) -> RepairProposal:
        """Validate a patch in a temporary copy; no proposed Python code is executed."""
        self.proposals_directory.mkdir(parents=True, exist_ok=True)
        changed_files = validate_patch(patch, self.project_root)
        base_commit, tracked_files = self._repository_state()
        proposal_id = uuid4().hex
        digest = hashlib.sha256(patch.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory(
            prefix=f"chiyuri-repair-{proposal_id[:8]}-"
        ) as temporary:
            sandbox = Path(temporary)
            self._copy_tracked_files(sandbox, tracked_files)
            self._run(["git", "init", "--quiet"], sandbox)
            self._run(["git", "add", "-A"], sandbox)
            self._run(
                [
                    "git",
                    "-c",
                    "user.name=Chiyuri AI Sandbox",
                    "-c",
                    "user.email=chiyuri-sandbox@localhost",
                    "commit",
                    "--quiet",
                    "-m",
                    "Isolated validation baseline",
                ],
                sandbox,
            )
            self._run(
                ["git", "apply", "--check", "--whitespace=error", "-"],
                sandbox,
                input_text=patch,
            )
            self._run(
                ["git", "apply", "--whitespace=error", "-"],
                sandbox,
                input_text=patch,
            )
            diff_check = self._run(["git", "diff", "--check"], sandbox, check=False)
            checks = [
                RepairCheck(
                    "patch_whitespace",
                    diff_check.returncode == 0,
                    (diff_check.stdout or diff_check.stderr).strip()[:MAX_COMMAND_OUTPUT]
                    or ("passed" if diff_check.returncode == 0 else "failed"),
                )
            ]
            checks.extend(self._static_checks(sandbox))

        ready = bool(checks) and all(item.passed for item in checks)
        patch_path = self.proposals_directory / f"{proposal_id}.patch"
        metadata_path = self.proposals_directory / f"{proposal_id}.json"
        temporary_patch = patch_path.with_suffix(".patch.tmp")
        temporary_metadata = metadata_path.with_suffix(".json.tmp")
        temporary_patch.write_text(patch, encoding="utf-8")
        metadata = {
            "proposal_id": proposal_id,
            "base_commit": base_commit,
            "changed_files": list(changed_files),
            "patch_sha256": digest,
            "checks": [asdict(item) for item in checks],
            "ready_for_review": ready,
            "tests_pending": True,
        }
        temporary_metadata.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary_patch.replace(patch_path)
        temporary_metadata.replace(metadata_path)
        return RepairProposal(
            proposal_id,
            base_commit,
            changed_files,
            digest,
            tuple(checks),
            ready,
            True,
        )

    def apply_approved(
        self,
        proposal_id: str,
        *,
        approved: bool = False,
        tests_approved: bool = False,
    ) -> RepairApplyResult:
        """Test the approved patch in a copy, then apply it to an unchanged source tree."""
        if approved is not True or tests_approved is not True:
            raise PermissionError(
                "Separate approval is required to apply the patch and execute project tests"
            )
        if not isinstance(proposal_id, str) or not _PROPOSAL_ID.fullmatch(proposal_id):
            raise RepairError("Invalid repair proposal identifier")
        metadata_path = self.proposals_directory / f"{proposal_id}.json"
        patch_path = self.proposals_directory / f"{proposal_id}.patch"
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            patch = patch_path.read_text(encoding="utf-8")
        except (OSError, json.JSONDecodeError) as exc:
            raise RepairError("Repair proposal could not be loaded") from exc
        if metadata.get("proposal_id") != proposal_id:
            raise RepairError("Repair proposal metadata does not match its identifier")
        digest = hashlib.sha256(patch.encode("utf-8")).hexdigest()
        if digest != metadata.get("patch_sha256"):
            raise RepairError("Repair patch integrity check failed")
        changed_files = validate_patch(patch, self.project_root)
        if not metadata.get("ready_for_review"):
            raise RepairError("Proposal did not pass all isolated static checks")
        current_head, tracked_files = self._repository_state()
        if current_head != metadata.get("base_commit"):
            raise RepairError("Project HEAD changed after proposal validation")

        with tempfile.TemporaryDirectory(
            prefix=f"chiyuri-repair-test-{proposal_id[:8]}-"
        ) as temporary:
            sandbox = Path(temporary)
            self._copy_tracked_files(sandbox, tracked_files)
            self._run(["git", "init", "--quiet"], sandbox)
            self._run(["git", "add", "-A"], sandbox)
            self._run(
                [
                    "git",
                    "-c",
                    "user.name=Chiyuri AI Sandbox",
                    "-c",
                    "user.email=chiyuri-sandbox@localhost",
                    "commit",
                    "--quiet",
                    "-m",
                    "Approved test baseline",
                ],
                sandbox,
            )
            self._run(
                ["git", "apply", "--check", "--whitespace=error", "-"],
                sandbox,
                input_text=patch,
            )
            self._run(
                ["git", "apply", "--whitespace=error", "-"],
                sandbox,
                input_text=patch,
            )
            checks = self._run_project_tests(sandbox)

        if not all(item.passed for item in checks):
            return RepairApplyResult(
                False,
                changed_files,
                checks,
                "Tests failed in the temporary copy; the original project was not changed.",
            )

        latest_head, _ = self._repository_state()
        if latest_head != metadata.get("base_commit"):
            raise RepairError("Project HEAD changed while the approved patch was being tested")
        self._run(
            ["git", "apply", "--check", "--whitespace=error", "-"],
            self.project_root,
            input_text=patch,
        )
        self._run(
            ["git", "apply", "--whitespace=error", "-"],
            self.project_root,
            input_text=patch,
        )
        return RepairApplyResult(
            True,
            changed_files,
            checks,
            "Patch applied after approval. Changes are not committed or pushed.",
        )
