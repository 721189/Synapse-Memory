import hashlib
import json
import logging
import math
import re
import urllib.request
from abc import ABC, abstractmethod
from typing import List, Optional

from synapse_memory.core.observability import instrument_operation

logger = logging.getLogger("EmbeddingProvider")


class EmbeddingProvider(ABC):
    """Base class for all embedding providers."""

    @abstractmethod
    def embed(self, text: str) -> List[float]:
        pass

    @abstractmethod
    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        pass

    @property
    @abstractmethod
    def dimension(self) -> int:
        pass

    @property
    def is_semantic(self) -> bool:
        return True


class DeterministicHashEmbeddingProvider(EmbeddingProvider):
    """
    Local deterministic hash provider for offline unit testing and development.
    NOTE: This generates deterministic word-frequency hash projections, NOT neural semantic embeddings.
    """
    def __init__(self, dim: int = 128):
        self._dim = dim

    @property
    def dimension(self) -> int:
        return self._dim

    @property
    def is_semantic(self) -> bool:
        return False

    def embed(self, text: str) -> List[float]:
        # Normalize text (lowercase and strip non-alphanumeric characters)
        normalized = re.sub(r"[^\w\s]", "", text.lower()).strip()
        words = normalized.split()
        if not words:
            return [0.0] * self._dim

        vector = [0.0] * self._dim
        for i, word in enumerate(words):
            # SHA-256 digest instead of the built-in hash(): Python string hashing
            # is salted per interpreter (PYTHONHASHSEED), so hash(word) is stable
            # only within a single process and changes across invocations -- it must
            # never back a stored index or a repeatable offline test.
            digest = hashlib.sha256(word.encode("utf-8")).digest()
            h = int.from_bytes(digest[:8], "big", signed=True)
            idx = abs(h) % self._dim
            sign = 1.0 if h >= 0 else -1.0
            vector[idx] += sign * (1.0 / (1.0 + 0.05 * i))

        # L2 normalization for accurate cosine similarities
        norm = math.sqrt(sum(x * x for x in vector))
        if norm > 0.0:
            vector = [x / norm for x in vector]
        return vector

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        return [self.embed(t) for t in texts]


# Alias for backward compatibility
LocalEmbeddingProvider = DeterministicHashEmbeddingProvider


class SentenceTransformerEmbeddingProvider(EmbeddingProvider):
    """
    Production-grade local neural semantic embedding provider using sentence-transformers.
    Requires: sentence-transformers (pip install 'synapse-memory-engine[local-models]')
    """
    def __init__(self, model_name: str = "all-MiniLM-L6-v2", allow_fallback: bool = False):
        self.model_name = model_name
        self._model = None
        self._fallback: Optional[DeterministicHashEmbeddingProvider] = None
        self._is_using_real_model = False

        try:
            from sentence_transformers import SentenceTransformer
            self._model = SentenceTransformer(model_name)
            self._dim = int(self._model.get_sentence_embedding_dimension())
            self._is_using_real_model = True
            logger.info("Loaded neural embedding model (dimension=%d).", self._dim)
        except Exception as err:
            error_type = type(err).__name__
            if not allow_fallback:
                # Model loader exceptions can contain local paths, download URLs,
                # credentials, or provider diagnostics. Do not expose their text.
                raise ImportError(
                    "Failed to load semantic embedding model "
                    f"(error_type={error_type}). "
                    "For production neural embeddings, install sentence-transformers "
                    "or set provider='deterministic'."
                ) from None
            logger.warning(
                "[SynapseEmbedder Warning] sentence-transformers model load failed "
                "(error_type=%s). Falling back to DeterministicHashEmbeddingProvider "
                "for non-production development. For production neural embeddings, "
                "install with: pip install sentence-transformers",
                error_type,
            )
            self._fallback = DeterministicHashEmbeddingProvider()
            self._dim = self._fallback.dimension

    @property
    def dimension(self) -> int:
        return self._dim

    @property
    def is_semantic(self) -> bool:
        return self._is_using_real_model

    @instrument_operation("st_embed")
    def embed(self, text: str) -> List[float]:
        if self._model is not None:
            return self._model.encode(text).tolist()
        if self._fallback is None:
            self._fallback = DeterministicHashEmbeddingProvider()
        return self._fallback.embed(text)

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        if self._model is not None:
            return self._model.encode(texts).tolist()
        if self._fallback is None:
            self._fallback = DeterministicHashEmbeddingProvider()
        return self._fallback.embed_batch(texts)


class GeminiEmbeddingProvider(EmbeddingProvider):
    """
    Google Gemini text embedding provider.

    NOTE: text-embedding-004 was shut down on 2026-01-14 and is retired.
    This provider now targets gemini-embedding-001 (3072 dimensions by default),
    the supported text-only replacement. Embeddings from the two model families
    are incompatible -- existing text-embedding-004 vectors must be re-embedded
    with `reembed_all_memories()` (or the equivalent migration job) before
    querying, since changing the column definition alone does not recalculate
    stored vectors. See `docs/production-hardening-baseline.md` and
    `docs/backup-recovery.md` for the batched re-embed/key-rotation sweep
    pattern.
    """
    def __init__(self, api_key: str, dim: int = 3072):
        self.api_key = api_key
        self._dim = dim

    @property
    def dimension(self) -> int:
        return self._dim

    @property
    def is_semantic(self) -> bool:
        return True

    @instrument_operation("gemini_embed")
    def embed(self, text: str) -> List[float]:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            "gemini-embedding-001:embedContent"
        )
        # API keys in query strings can leak through proxy/access logs, URL
        # telemetry, exception text, and diagnostic tooling. Google supports
        # the dedicated header form; keep credential material out of the URL.
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }
        payload = {
            "content": {"parts": [{"text": text}]},
            # Prefer EmbedContentConfig over the deprecated top-level field.
            "embedContentConfig": {"outputDimensionality": self._dim},
        }

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            res_data = json.loads(response.read().decode("utf-8"))
            return res_data["embedding"]["values"]

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        return [self.embed(t) for t in texts]


class OpenAIEmbeddingProvider(EmbeddingProvider):
    def __init__(self, api_key: str, model: str = "text-embedding-3-small", dim: int = 1536):
        self.api_key = api_key
        self.model = model
        self._dim = dim

    @property
    def dimension(self) -> int:
        return self._dim

    @property
    def is_semantic(self) -> bool:
        return True

    @instrument_operation("openai_embed")
    def embed(self, text: str) -> List[float]:
        url = "https://api.openai.com/v1/embeddings"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}"
        }
        payload: dict[str, object] = {
            "input": text,
            "model": self.model
        }
        # text-embedding-3 models support an explicit output width. Older model
        # families do not accept the dimensions field and keep their native size.
        if self.model.startswith("text-embedding-3"):
            payload["dimensions"] = self._dim
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            res_data = json.loads(response.read().decode("utf-8"))
            return res_data["data"][0]["embedding"]

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        return [self.embed(t) for t in texts]


class EmbeddingManager:
    """
    Manage embedding operations without retaining submitted text in a cache.

    Cache keys would retain original prompts and memory content after use, making
    subject erasure incomplete within the process. Embeddings are therefore
    computed directly; deployments that need caching must provide a separately
    scoped cache with a verified subject-erasure invalidation path.
    """
    def __init__(self, provider: EmbeddingProvider):
        self.provider = provider

    def get_embedding(self, text: str) -> List[float]:
        return self.provider.embed(text)

    def get_batch_embeddings(self, texts: List[str]) -> List[List[float]]:
        return self.provider.embed_batch(texts)
