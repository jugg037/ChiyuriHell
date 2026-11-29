import json

from chiyuri_ai.diagnostic_analyzer import (
    LocalDiagnosticAnalyzer,
    _is_loopback_endpoint,
    format_analysis,
)
from chiyuri_ai.diagnostics import DiagnosticCenter


def test_analyzer_reads_only_bounded_redacted_log_tail(tmp_path, monkeypatch):
    center = DiagnosticCenter(tmp_path / "Diagnostics")
    center.log_path.write_text(
        ("ordinary line\n" * 800) + "api_token=private-token-value\n",
        encoding="utf-8",
    )
    analyzer = LocalDiagnosticAnalyzer(center)

    result = analyzer.read_recent_logs()

    assert len(result) <= 120_000
    assert len(result.splitlines()) <= 500
    assert "private-token-value" not in result


def test_deterministic_rules_cover_common_failures(tmp_path):
    analyzer = LocalDiagnosticAnalyzer(DiagnosticCenter(tmp_path / "Diagnostics"))
    log = "\n".join(
        [
            "Connection refused",
            "ModuleNotFoundError: No module named 'psutil'",
            "PermissionError: access is denied",
            "sqlite3.OperationalError: database is locked",
            "CUDA out of memory",
            "ImportError: DLL load failed",
        ]
    )

    findings = analyzer.classify(log)

    ids = {item["id"] for item in findings}
    assert {
        "local_model_unavailable",
        "missing_dependency",
        "permission_denied",
        "sqlite_locked",
        "cuda_oom",
        "dll_runtime",
    } <= ids


def test_generic_errors_have_safe_fallback(tmp_path):
    analyzer = LocalDiagnosticAnalyzer(DiagnosticCenter(tmp_path / "Diagnostics"))

    findings = analyzer.classify("Unexpected exception in an unknown subsystem")

    assert findings[0]["id"] == "unclassified_error"


def test_local_model_requires_loopback_http_endpoint():
    assert _is_loopback_endpoint("http://127.0.0.1:8080")
    assert _is_loopback_endpoint("http://localhost:8080")
    assert not _is_loopback_endpoint("https://127.0.0.1:8080")
    assert not _is_loopback_endpoint("http://192.168.1.5:8080")
    assert not _is_loopback_endpoint("http://example.com:8080")
    assert not _is_loopback_endpoint("http://user:pass@localhost:8080")


def test_local_model_malformed_output_falls_back_to_rules(tmp_path):
    class FakeAdapter:
        base_url = "http://127.0.0.1:8080"

        def is_available(self):
            return True

        def generate(self, request):
            class Result:
                output = "not valid json"
            return Result()

    center = DiagnosticCenter(tmp_path / "Diagnostics")
    center.logger.error("CUDA out of memory")
    result = LocalDiagnosticAnalyzer(center, FakeAdapter()).analyze()

    assert result["local_model_used"] is False
    assert result["findings"][0]["id"] == "cuda_oom"


def test_model_output_is_bounded_and_never_treated_as_command(tmp_path):
    class FakeAdapter:
        base_url = "http://localhost:8080"

        def is_available(self):
            return True

        def generate(self, request):
            assert "Не выполняй" in request.prompt
            class Result:
                output = json.dumps(
                    {
                        "summary": "GPU memory exhausted",
                        "likely_cause": "Model too large",
                        "manual_steps": ["Reduce context size", "Do not execute: format C:"],
                    }
                )
            return Result()

    center = DiagnosticCenter(tmp_path / "Diagnostics")
    center.logger.error("CUDA out of memory")
    result = LocalDiagnosticAnalyzer(center, FakeAdapter()).analyze()
    rendered = format_analysis(result)

    assert result["local_model_used"] is True
    assert "Автоматическое исправление не выполнялось" in rendered
    assert "format C:" in rendered



def test_rotated_log_order_keeps_current_errors(tmp_path):
    center = DiagnosticCenter(tmp_path / "Diagnostics")
    center.log_path.with_name("chiyuri.log.3").write_text(
        "old rotated entry\n", encoding="utf-8"
    )
    center.log_path.with_name("chiyuri.log.1").write_text(
        "recent rotated entry\n", encoding="utf-8"
    )
    center.log_path.write_text("current critical error\n", encoding="utf-8")

    result = LocalDiagnosticAnalyzer(center).read_recent_logs()

    assert "current critical error" in result
    assert "recent rotated entry" in result
    assert result.index("old rotated entry") < result.index("current critical error")



def test_large_log_read_is_limited_to_recent_bytes(tmp_path):
    center = DiagnosticCenter(tmp_path / "Diagnostics")
    center.log_path.write_bytes(b"x" * (3 * 1024 * 1024) + b"recent error")
    result = LocalDiagnosticAnalyzer(center).read_recent_logs()

    assert len(result) <= 120_000
    assert result.endswith("recent error")



def test_generic_memory_error_is_not_mislabeled_as_cuda(tmp_path):
    analyzer = LocalDiagnosticAnalyzer(DiagnosticCenter(tmp_path / "Diagnostics"))

    findings = analyzer.classify("MemoryError: out of memory")

    assert all(item["id"] != "cuda_oom" for item in findings)
