"""The deployed Uvicorn formatter must keep working without exposing secrets."""

import logging
from urllib.parse import quote

import pytest
from uvicorn.logging import AccessFormatter

from biomedmcp.logging_safety import install_log_redaction


def test_scientific_receipts_and_package_version_agree():
    from importlib.metadata import version

    from biomedmcp import __version__
    from biomedmcp.native import REVISION

    assert REVISION == "biomedmcp/" + __version__ == "biomedmcp/" + version("biomedmcp")


@pytest.mark.parametrize("status", [200, 401, 429, 500])
def test_real_access_formatter_preserves_fields_and_redacts_secrets(monkeypatch, status):
    monkeypatch.setattr(logging, "_logRecordFactory", logging.getLogRecordFactory())
    secret = "synthetic-access-secret/a+b"
    monkeypatch.setenv("ACCESS_TEST_SECRET", secret)
    install_log_redaction()
    nonce = "a" * 32
    signature = "b" * 64
    grants = (
        f"public_{nonce}_{signature}",
        f"public_{nonce}_1700000000000_{signature}",
        f"scoped_{nonce}_1700000000000_{signature}",
    )
    path = (
        "/account/provider-key-settings?code=synthetic-auth-code&state=synthetic-auth-state"
        "&access_token=unknown-value&fixture=" + quote(secret, safe="") + "&grant=" + "&grant=".join(grants)
    )
    record = logging.getLogger("uvicorn.access").makeRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:1234", "POST", path, "1.1", status), None,
    )
    formatter = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False)
    for rendered in [record.getMessage(), formatter.format(record), logging.Formatter().format(record)]:
        assert "POST /account/provider-key-settings" in rendered and str(status) in rendered
        assert secret not in rendered and quote(secret, safe="") not in rendered
        assert "synthetic-auth-code" not in rendered and "synthetic-auth-state" not in rendered
        assert "unknown-value" not in rendered and all(grant not in rendered for grant in grants)
        assert "[REDACTED]" in rendered and rendered.count("[EVIDENCE_GRANT]") == len(grants)


def test_standard_logs_still_redact_after_interpolation(monkeypatch):
    monkeypatch.setattr(logging, "_logRecordFactory", logging.getLogRecordFactory())
    monkeypatch.setenv("INTERPOLATION_TEST_SECRET", "synthetic-joined-secret")
    install_log_redaction()
    record = logging.getLogger("fixture").makeRecord(
        "fixture", logging.WARNING, __file__, 1, "synthetic-%s-secret", ("joined",), None,
    )
    assert record.getMessage() == "[REDACTED]"
