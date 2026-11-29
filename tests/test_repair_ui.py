from __future__ import annotations

import pytest

from chiyuri_ai.repair_ui import extract_unified_diff, is_safe_context_path


def test_extract_unified_diff_from_fenced_model_output():
    fence = chr(96) * 3
    output = (
        "Вот исправление:\n" + fence + "diff\n"
        "diff --git a/src/example.py b/src/example.py\n"
        "--- a/src/example.py\n"
        "+++ b/src/example.py\n"
        "@@ -1 +1 @@\n"
        "-VALUE = 1\n"
        "+VALUE = 2\n"
        + fence
    )

    patch = extract_unified_diff(output)

    assert patch.startswith("diff --git ")
    assert patch.endswith("+VALUE = 2\n")


@pytest.mark.parametrize(
    "path",
    [
        "src/chiyuri_ai/service.py",
        "tests/test_service.py",
    ],
)
def test_context_policy_accepts_source_and_test_python_files(path):
    assert is_safe_context_path(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "../outside.py",
        ".github/workflows/ci.py",
        "src/chiyuri_ai/permissions.py",
        "src/chiyuri_ai/identity.py",
        "src/config/api_token.py",
        ".env",
        "README.md",
    ],
)
def test_context_policy_rejects_protected_or_sensitive_paths(path):
    assert is_safe_context_path(path) is False


def test_extract_unified_diff_rejects_plain_text_and_oversized_output():
    with pytest.raises(ValueError, match="unified diff"):
        extract_unified_diff("I cannot safely fix this")
