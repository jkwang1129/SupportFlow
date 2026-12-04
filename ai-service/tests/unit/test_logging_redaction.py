"""Unit tests for Python SensitiveDataFilter and expanded telemetry PII redaction."""

from __future__ import annotations

import logging

from ai.core.logging_config import SensitiveDataFilter
from ai.core.telemetry import mask_pii_text, redact_attributes


def test_mask_pii_text_redacts_extended_sensitive_patterns() -> None:
    raw = (
        "email=alice.wang@example.com phone=13812345678 "
        "id=11010119900101123X card=6222021234567890123 "
        "Bearer eyJhbGciOiJIUzI1NiJ9.aaa.bbb "
        "jwt=eyJhbGciOiJIUzI1NiJ9.ccc.ddd "
        "key=sk-live1234567890abcd "
        "X-SupportFlow-Internal-Auth: v1;CUSTOMER;ops;1;2;nonce;scope;hash;sig"
    )
    cleaned = mask_pii_text(raw)
    assert "alice.wang@example.com" not in cleaned
    assert "al***@example.com" in cleaned
    assert "13812345678" not in cleaned
    assert "138****5678" in cleaned
    assert "11010119900101123X" not in cleaned
    assert "6222021234567890123" not in cleaned
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert "Bearer [REDACTED]" in cleaned
    assert "sk-live1234567890abcd" not in cleaned
    assert "sig" not in cleaned


def test_sensitive_data_filter_scrubs_log_records() -> None:
    flt = SensitiveDataFilter()
    record = logging.LogRecord(
        name="ai.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="customer %s called with key %s",
        args=("13912345678", "sk-secret1234567890"),
        exc_info=None,
    )
    assert flt.filter(record) is True
    rendered = record.getMessage()
    assert "13912345678" not in rendered
    assert "sk-secret1234567890" not in rendered
    assert "139****5678" in rendered


def test_redact_attributes_keeps_token_counts_and_masks_emails() -> None:
    attrs = {"llm.total_tokens": 250, "contact": "bob@company.cn"}
    out = redact_attributes(attrs)
    assert out["llm.total_tokens"] == 250
    assert out["contact"] == "bo***@company.cn"
