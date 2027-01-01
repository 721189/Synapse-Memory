import logging
import sys
import types

import pytest

from synapse_memory.core.embedding_provider import (
    EmbeddingManager,
    SentenceTransformerEmbeddingProvider,
)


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
    assert exc_info.value.__suppress_context__ is True

    with caplog.at_level(logging.WARNING, logger="EmbeddingProvider"):
        provider = SentenceTransformerEmbeddingProvider(
            "private/model-path", allow_fallback=True
        )

    assert provider.is_semantic is False
    assert provider.dimension > 0
    assert "error_type=RuntimeError" in caplog.text
    assert secret not in caplog.text
    assert "/private/path" not in caplog.text


def test_gemini_api_key_is_sent_in_header_not_url():
    from unittest.mock import patch

    from synapse_memory.core.embedding_provider import GeminiEmbeddingProvider

    api_key = "GEMINI_API_KEY_MUST_NOT_APPEAR_IN_URL"

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        def read(self):
            return b'{"embedding":{"values":[0.1,0.2]}}'

    provider = GeminiEmbeddingProvider(api_key, dim=2)
    with patch(
        "synapse_memory.core.embedding_provider.urllib.request.urlopen",
        return_value=FakeResponse(),
    ) as urlopen:
        result = provider.embed("synthetic test input")

    request = urlopen.call_args.args[0]
    assert result == [0.1, 0.2]
    assert request.full_url == (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-embedding-001:embedContent"
    )
    assert api_key not in request.full_url
    assert request.get_header("X-goog-api-key") == api_key



def test_embedding_manager_does_not_cache_original_text_or_embeddings():
    class RecordingProvider:
        def __init__(self):
            self.calls = []

        def embed(self, text):
            self.calls.append(text)
            return [float(len(self.calls))]

    provider = RecordingProvider()
    manager = EmbeddingManager(provider)

    assert manager.get_embedding("synthetic personal-memory text") == [1.0]
    assert manager.get_embedding("synthetic personal-memory text") == [2.0]
    assert provider.calls == [
        "synthetic personal-memory text",
        "synthetic personal-memory text",
    ]
    assert not hasattr(EmbeddingManager.get_embedding, "cache_info")
