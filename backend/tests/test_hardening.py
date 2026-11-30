"""Tests for the hardening changes (content security, config guards, planner)."""
from __future__ import annotations

import io
import zipfile

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.agents.planner import _parse_ids
from app.core.config import Settings
from app.rag.config import RagConfig
from app.rag.exceptions import ValidationError
from app.rag.ingestion.content_security import (
    EICAR_SIGNATURE,
    contains_malware_signature,
    redact_pii,
)
from app.rag.ingestion.validators import validate_document


def test_pii_redaction_preserves_length_and_offsets() -> None:
    text = "Contact jane.doe@example.com or +1 415 555 0123 today."
    masked, count = redact_pii(text)
    assert count >= 2
    assert len(masked) == len(text)
    assert "jane.doe@example.com" not in masked
    assert "555" not in masked
    assert masked.endswith("today.")


def test_pii_redaction_noop_without_matches() -> None:
    text = "No personal data here."
    masked, count = redact_pii(text)
    assert (masked, count) == (text, 0)


def test_malware_signature_detected() -> None:
    assert contains_malware_signature(b"prefix " + EICAR_SIGNATURE + b" suffix")
    assert not contains_malware_signature(b"ordinary text")


def test_eicar_upload_is_rejected() -> None:
    config = RagConfig()
    with pytest.raises(ValidationError, match="malware"):
        validate_document("note.txt", "text/plain", EICAR_SIGNATURE, config)


def test_executable_upload_is_rejected() -> None:
    with pytest.raises(ValidationError, match="Executable"):
        validate_document("note.txt", "text/plain", b"MZ\x90\x00payload", RagConfig())


def test_macro_enabled_office_document_is_rejected() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", "<w:document/>")
        archive.writestr("word/vbaProject.bin", "macro")
    with pytest.raises(ValidationError, match="Macro"):
        validate_document("macro.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", buffer.getvalue(), RagConfig())


def test_production_rejects_default_secret() -> None:
    with pytest.raises(PydanticValidationError):
        Settings(
            _env_file=None,
            environment="production",
            secret_key="change-me-in-production",
            embedding_provider="openai_compatible",
            vector_index_backend="qdrant",
        )


def test_production_rejects_hashing_embeddings_without_opt_in() -> None:
    with pytest.raises(PydanticValidationError, match="hashing"):
        Settings(
            _env_file=None,
            environment="production",
            secret_key="a" * 40,
            embedding_provider="hashing",
            embedding_dimensions=256,
            vector_index_backend="qdrant",
        )
    allowed = Settings(
        _env_file=None,
        environment="production",
        secret_key="a" * 40,
        embedding_provider="hashing",
        vector_index_backend="qdrant",
        allow_hashing_embeddings_in_production=True,
    )
    assert allowed.docs_active is False
    assert allowed.rag_rate_limit == "120/minute"


def test_production_rejects_memory_vector_backend() -> None:
    with pytest.raises(PydanticValidationError, match="memory"):
        Settings(
            _env_file=None,
            environment="production",
            secret_key="a" * 40,
            embedding_provider="openai_compatible",
            vector_index_backend="memory",
        )


def test_planner_accepts_only_allowed_agent_ids() -> None:
    ids = _parse_ids('["retrieval", "retrieval", "email", "reports"]', {"retrieval", "email"})
    assert ids == ["retrieval", "email"]
    assert _parse_ids("not json", {"retrieval"}) is None
    assert _parse_ids('["unknown"]', {"retrieval"}) is None
