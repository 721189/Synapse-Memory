import logging
import sys
import types

import pytest

from synapse_memory.core.embedding_provider import SentenceTransformerEmbeddingProvider


def _failing_sentence_transformers_module(secret: str) -> types.ModuleType:
    module = types.ModuleType("sentence_transformers")

    def fail_to_load(model_name: str):
        raise RuntimeError(
            f"download failed for {model_name}; credential={secret}; local=/private/path"
        )

    module.SentenceTransformer = fail_to_load
    return module


def test_semantic_model_load_failure_does_not_expose_exception_text(monkeypatch, caplog):
    secret = "MODEL_PROVIDER_CREDENTIAL_MUST_NOT_LEAK"
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        _failing_sentence_transformers_module(secret),
    )

    with pytest.raises(ImportError) as exc_info:
        SentenceTransformerEmbeddingProvider(
            "private/model-path", allow_fallback=False
        )

    assert "error_type=RuntimeError" in str(exc_info.value)
    assert secret not in str(exc_info.value)
    assert "/private/path" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert secret not in repr(exc_info.value.__context__)

    with caplog.at_level(logging.WARNING, logger="synapse_memory"):
        provider = SentenceTransformerEmbeddingProvider(
            "private/model-path", allow_fallback=True
        )

    assert provider.is_semantic is False
    assert provider.dimension > 0
    assert "error_type=RuntimeError" in caplog.text
    assert secret not in caplog.text
    assert "/private/path" not in caplog.text
