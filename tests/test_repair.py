from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from chiyuri_ai.repair import (
    RepairCheck,
    RepairError,
    RepairProposalService,
    validate_patch,
)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "src" / "chiyuri_ai").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "chiyuri_ai" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "chiyuri_ai" / "sample.py").write_text(
        "VALUE = 1\n", encoding="utf-8"
    )
    (root / "tests" / "test_sample.py").write_text(
        "from chiyuri_ai.sample import VALUE\n\n\n"
        "def test_value():\n    assert VALUE == 1\n",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\n"
        "testpaths = [\"tests\"]\n"
        "pythonpath = [\"src\"]\n",
        encoding="utf-8",
    )
    _git(root, "init", "--quiet")
    _git(root, "add", "-A")
    _git(
        root,
        "-c",
        "user.name=Chiyuri Tests",
        "-c",
        "user.email=tests@localhost",
        "commit",
        "--quiet",
        "-m",
        "baseline",
    )
    return root


def _patch() -> str:
    return (
        "diff --git a/src/chiyuri_ai/sample.py b/src/chiyuri_ai/sample.py\n"
        "index 6f7a2c3..8d8a2c4 100644\n"
        "--- a/src/chiyuri_ai/sample.py\n"
        "+++ b/src/chiyuri_ai/sample.py\n"
        "@@ -1 +1 @@\n"
        "-VALUE = 1\n"
        "+VALUE = 2\n"
        "diff --git a/tests/test_sample.py b/tests/test_sample.py\n"
        "index 6f7a2c3..8d8a2c4 100644\n"
        "--- a/tests/test_sample.py\n"
        "+++ b/tests/test_sample.py\n"
        "@@ -4 +4 @@\n"
        "-    assert VALUE == 1\n"
        "+    assert VALUE == 2\n"
    )


def test_patch_policy_allows_existing_source_and_test_files(tmp_path):
    root = _project(tmp_path)

    assert validate_patch(_patch(), root) == (
        "src/chiyuri_ai/sample.py",
        "tests/test_sample.py",
    )


@pytest.mark.parametrize(
    "path",
    [
        "../../outside.py",
        "/absolute.py",
        "C:/outside.py",
        "src/chiyuri_ai/permissions.py",
        ".github/workflows/ci.yml",
        "src/chiyuri_ai/new_file.py",
        "src/chiyuri_ai/sample.exe",
    ],
)
def test_patch_policy_rejects_unsafe_or_protected_targets(tmp_path, path):
    root = _project(tmp_path)
    patch = (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -1 +1 @@\n-old\n+new\n"
    )

    with pytest.raises(RepairError):
        validate_patch(patch, root)


def test_patch_policy_rejects_new_files_and_binary_changes(tmp_path):
    root = _project(tmp_path)
    new_file = (
        "diff --git a/src/chiyuri_ai/new.py b/src/chiyuri_ai/new.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/src/chiyuri_ai/new.py\n"
        "@@ -0,0 +1 @@\n+value = 1\n"
    )
    binary = "diff --git a/src/chiyuri_ai/sample.py b/src/chiyuri_ai/sample.py\nGIT binary patch\n"

    with pytest.raises(RepairError):
        validate_patch(new_file, root)
    with pytest.raises(RepairError):
        validate_patch(binary, root)


def test_proposal_runs_static_checks_in_copy_and_never_executes_code(tmp_path):
    root = _project(tmp_path)
    service = RepairProposalService(root, tmp_path / "proposals")

    proposal = service.propose(_patch())

    assert proposal.ready_for_review is True
    assert proposal.tests_pending is True
    assert all(item.name != "pytest" for item in proposal.checks)
    assert (root / "src" / "chiyuri_ai" / "sample.py").read_text(
        encoding="utf-8"
    ) == "VALUE = 1\n"


def test_apply_requires_separate_approval_for_patch_and_test_execution(tmp_path):
    root = _project(tmp_path)
    service = RepairProposalService(root, tmp_path / "proposals")
    proposal = service.propose(_patch())

    with pytest.raises(PermissionError):
        service.apply_approved(proposal.proposal_id)
    with pytest.raises(PermissionError):
        service.apply_approved(proposal.proposal_id, approved=True)

    result = service.apply_approved(
        proposal.proposal_id, approved=True, tests_approved=True
    )

    assert result.applied is True, result.checks
    assert (root / "src" / "chiyuri_ai" / "sample.py").read_text(
        encoding="utf-8"
    ) == "VALUE = 2\n"
    assert "not committed or pushed" in result.message


def test_stale_proposal_is_rejected_after_head_changes(tmp_path):
    root = _project(tmp_path)
    service = RepairProposalService(root, tmp_path / "proposals")
    proposal = service.propose(_patch())
    (root / "src" / "chiyuri_ai" / "sample.py").write_text(
        "VALUE = 3\n", encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(
        root,
        "-c",
        "user.name=Chiyuri Tests",
        "-c",
        "user.email=tests@localhost",
        "commit",
        "--quiet",
        "-m",
        "new head",
    )

    with pytest.raises(RepairError, match="HEAD changed"):
        service.apply_approved(
            proposal.proposal_id, approved=True, tests_approved=True
        )


def test_failed_sandbox_tests_leave_original_untouched(tmp_path, monkeypatch):
    root = _project(tmp_path)
    service = RepairProposalService(root, tmp_path / "proposals")
    proposal = service.propose(_patch())

    def fail_tests(cwd):
        assert cwd != root
        return (RepairCheck("pytest", False, "forced failure"),)

    monkeypatch.setattr(service, "_run_project_tests", fail_tests)
    result = service.apply_approved(
        proposal.proposal_id, approved=True, tests_approved=True
    )

    assert result.applied is False
    assert (root / "src" / "chiyuri_ai" / "sample.py").read_text(
        encoding="utf-8"
    ) == "VALUE = 1\n"
    assert (root / "tests" / "test_sample.py").read_text(
        encoding="utf-8"
    ).endswith("assert VALUE == 1\n")



def test_frozen_app_requires_external_python_when_missing(tmp_path, monkeypatch):
    import sys

    from chiyuri_ai import repair

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(repair.shutil, "which", lambda _name: None)

    with pytest.raises(RepairError, match="external Python 3.11"):
        RepairProposalService(tmp_path / "project", tmp_path / "proposals")
