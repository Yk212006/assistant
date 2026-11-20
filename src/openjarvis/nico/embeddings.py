"""Local embeddings for NICO memory recall.

NICO is local-first, so every backend here runs on this machine: a local Ollama
server on ``engine.ollama.host``, or a Hugging Face model executed by the
``torch``/``transformers`` install the voice stack already ships. There is no
cloud embedding provider, no API key and no silent fallback to a remote model:
if no backend is usable, callers get ``None`` and recall stays lexical.

The vectors feed :meth:`openjarvis.nico.memory.NicoMemory.recall`, which accepts
a ``semantic(query, texts) -> scores`` scorer and blends it with lexical
overlap, recency and kind weighting. This module supplies that scorer, so the
same store ranks paraphrases ("what do I drink in the morning") next to
literally-matching memories ("prefers oat milk latte").

Backends, in ``nico.embedding_backend`` order:

* ``ollama`` — ``POST /api/embed`` (batched) with ``POST /api/embeddings`` for
  older builds. Some Ollama builds answer 501 ("does not support embeddings")
  unless they were started for it; that is reported, not hidden.
* ``transformers`` — mean-pooled ``all-MiniLM-L6-v2`` (384 dimensions) on CPU.
* ``auto`` (default) — Ollama when it really serves embeddings, else the local
  transformers model when ``torch``/``transformers`` are importable.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import math
import os
import threading
import urllib.error
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("openjarvis.nico.embeddings")

DEFAULT_OLLAMA_HOST = "http://localhost:11434"
DEFAULT_TIMEOUT = 10.0
DEFAULT_CACHE_SIZE = 256
DEFAULT_HF_EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
DEFAULT_MAX_TOKENS = 256

#: Statuses meaning "this Ollama does not serve that endpoint": 404 for builds
#: without it, 501 when the server started without embedding support.
_NO_ENDPOINT = frozenset({404, 501})
UNSUPPORTED_HINT = (
    "This Ollama server does not serve embeddings; start it with embedding "
    "support where the build offers it (older builds: `ollama serve "
    '--embeddings`), set nico.embedding_backend = "transformers", or leave '
    "NICO on lexical recall."
)

#: ``transport(url, body, timeout) -> (status, payload_bytes)``. Tests inject a
#: fake so the parsing and fallback logic runs without a network.
Transport = Callable[[str, bytes, float], Tuple[int, bytes]]
#: ``encoder(texts) -> vectors``. Tests inject one so the cache and ordering
#: logic runs without loading a model.
Encoder = Callable[[Sequence[str]], List[Sequence[float]]]


class EmbeddingError(RuntimeError):
    """Raised when embeddings cannot be produced or are malformed."""


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    """Return the cosine similarity of two non-zero vectors."""
    if len(left) != len(right):
        raise ValueError(
            f"vectors must have the same length: {len(left)} != {len(right)}"
        )
    if not left:
        raise ValueError("vectors must not be empty")
    dot = 0.0
    left_norm = 0.0
    right_norm = 0.0
    for a, b in zip(left, right):
        dot += a * b
        left_norm += a * a
        right_norm += b * b
    if left_norm <= 0.0 or right_norm <= 0.0:
        raise ValueError("cosine similarity is undefined for a zero vector")
    return dot / (math.sqrt(left_norm) * math.sqrt(right_norm))


def _urllib_transport(url: str, body: bytes, timeout: float) -> Tuple[int, bytes]:
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:  # 404/501 drive the fallback
        return int(exc.code), exc.read() or b""
    except OSError as exc:
        raise EmbeddingError(f"Ollama embeddings unreachable at {url}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class Embedding:
    """One text's vector plus the model that produced it."""

    model: str
    vector: Tuple[float, ...]

    @property
    def dimensions(self) -> int:
        return len(self.vector)


class _CachedEmbedder:
    """Shared LRU cache.

    NICO recalls the same handful of memories on every turn, and re-embedding
    them would cost seconds on CPU, so repeats are served from memory.
    """

    def __init__(self, *, cache_size: int = DEFAULT_CACHE_SIZE) -> None:
        self._cache: "OrderedDict[str, Tuple[float, ...]]" = OrderedDict()
        self._cache_size = max(0, int(cache_size))
        self._lock = threading.Lock()

    def _cached(self, text: str) -> Optional[Tuple[float, ...]]:
        with self._lock:
            hit = self._cache.get(text)
            if hit is None:
                return None
            self._cache.move_to_end(text)
            return hit

    def _remember(self, text: str, vector: Tuple[float, ...]) -> None:
        if self._cache_size <= 0:
            return
        with self._lock:
            self._cache[text] = vector
            self._cache.move_to_end(text)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)

    def _store_all(
        self, texts: Sequence[str], vectors: Sequence[Sequence[float]]
    ) -> Dict[str, Tuple[float, ...]]:
        """Validate, cache and return the vectors, keyed by their text."""
        if len(vectors) != len(texts):
            raise EmbeddingError(
                f"embedder returned {len(vectors)} vectors for {len(texts)} inputs"
            )
        width = len(vectors[0]) if vectors else 0
        if not width:
            raise EmbeddingError("embedder returned an empty vector")
        stored: Dict[str, Tuple[float, ...]] = {}
        for text, vector in zip(texts, vectors):
            if len(vector) != width:
                raise EmbeddingError(
                    "embedder returned vectors with inconsistent dimensions"
                )
            value = tuple(float(item) for item in vector)
            self._remember(text, value)
            stored[text] = value
        return stored

    def _collect(
        self,
        texts: Sequence[str],
        model: str,
        *,
        fresh: Optional[Dict[str, Tuple[float, ...]]] = None,
    ) -> List[Embedding]:
        produced = fresh or {}
        out: List[Embedding] = []
        for text in texts:
            vector = produced.get(text)
            if vector is None:
                vector = self._cached(text)
            if vector is None:  # pragma: no cover - defensive
                raise EmbeddingError("embedding vanished from the cache")
            out.append(Embedding(model=model, vector=vector))
        return out

    def _missing_texts(self, texts: Sequence[str]) -> List[str]:
        """Return the distinct texts this process has not embedded yet."""
        return [text for text in dict.fromkeys(texts) if self._cached(text) is None]


class OllamaEmbedder(_CachedEmbedder):
    """Embed with a local Ollama server, batching where the build allows it."""

    def __init__(
        self,
        model: str,
        *,
        host: str = DEFAULT_OLLAMA_HOST,
        timeout: float = DEFAULT_TIMEOUT,
        transport: Optional[Transport] = None,
        cache_size: int = DEFAULT_CACHE_SIZE,
    ) -> None:
        super().__init__(cache_size=cache_size)
        chosen = (model or "").strip()
        if not chosen:
            raise EmbeddingError(
                "No embedding model configured (nico.embedding_model or "
                "nico.default_model); recall stays lexical."
            )
        self.model = chosen
        self.host = (host or DEFAULT_OLLAMA_HOST).rstrip("/")
        self.timeout = float(timeout)
        self._transport = transport or _urllib_transport

    # -- HTTP ---------------------------------------------------------------

    def _post(self, path: str, payload: Dict[str, Any]) -> Tuple[int, bytes]:
        body = json.dumps(payload).encode("utf-8")
        try:
            return self._transport(self.host + path, body, self.timeout)
        except OSError as exc:  # URLError is an OSError
            raise EmbeddingError(
                f"Ollama embeddings unreachable at {self.host}: {exc}"
            ) from exc

    @staticmethod
    def _parse_batch(status: int, raw: bytes) -> List[Tuple[float, ...]]:
        if status != 200:
            raise EmbeddingError(f"Ollama /api/embed returned HTTP {status}")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise EmbeddingError("Ollama /api/embed returned invalid JSON") from exc
        vectors = payload.get("embeddings") if isinstance(payload, dict) else None
        if not isinstance(vectors, list) or not vectors:
            raise EmbeddingError("Ollama /api/embed returned no embeddings")
        out: List[Tuple[float, ...]] = []
        for vector in vectors:
            if not isinstance(vector, list) or not vector:
                raise EmbeddingError("Ollama returned an empty embedding vector")
            try:
                out.append(tuple(float(value) for value in vector))
            except (TypeError, ValueError) as exc:
                raise EmbeddingError(
                    "Ollama returned a non-numeric embedding vector"
                ) from exc
        return out

    @staticmethod
    def _parse_single(status: int, raw: bytes) -> Tuple[float, ...]:
        if status != 200:
            raise EmbeddingError(f"Ollama /api/embeddings returned HTTP {status}")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise EmbeddingError(
                "Ollama /api/embeddings returned invalid JSON"
            ) from exc
        vector = payload.get("embedding") if isinstance(payload, dict) else None
        if not isinstance(vector, list) or not vector:
            raise EmbeddingError("Ollama /api/embeddings returned no embedding")
        try:
            return tuple(float(value) for value in vector)
        except (TypeError, ValueError) as exc:
            raise EmbeddingError("Ollama returned a non-numeric embedding") from exc

    def _legacy_embed(self, text: str) -> Tuple[float, ...]:
        status, raw = self._post(
            "/api/embeddings", {"model": self.model, "prompt": text}
        )
        if status in _NO_ENDPOINT:
            raise EmbeddingError(UNSUPPORTED_HINT)
        return self._parse_single(status, raw)

    # -- public API ---------------------------------------------------------

    def embed(self, texts: Sequence[str]) -> List[Embedding]:
        """Embed *texts*, reusing cached vectors, in input order."""
        wanted = [text if text is not None else "" for text in texts]
        missing = self._missing_texts(wanted)
        fresh: Dict[str, Tuple[float, ...]] = {}
        if missing:
            status, raw = self._post(
                "/api/embed", {"model": self.model, "input": missing}
            )
            if status in _NO_ENDPOINT:
                # Older or embeddings-disabled Ollama: no batch endpoint, so try
                # the per-text one and fail with the reason if that is missing.
                for text in missing:
                    fresh[text] = self._legacy_embed(text)
                    self._remember(text, fresh[text])
            else:
                fresh = self._store_all(missing, self._parse_batch(status, raw))
        return self._collect(wanted, self.model, fresh=fresh)

    def embed_text(self, text: str) -> Embedding:
        return self.embed([text])[0]


class TransformersEmbedder(_CachedEmbedder):
    """Embed on CPU with a local Hugging Face model (mean-pooled, normalised)."""

    def __init__(
        self,
        model: str = DEFAULT_HF_EMBEDDING_MODEL,
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        encoder: Optional[Encoder] = None,
        cache_size: int = DEFAULT_CACHE_SIZE,
    ) -> None:
        super().__init__(cache_size=cache_size)
        self.model = (model or DEFAULT_HF_EMBEDDING_MODEL).strip()
        self.max_tokens = int(max_tokens)
        self._encoder = encoder
        self._tokenizer: Any = None
        self._network: Any = None

    def _load(self) -> Tuple[Any, Any]:
        if self._network is not None:
            return self._network, self._tokenizer
        with self._lock:
            if self._network is not None:  # pragma: no cover - loaded meanwhile
                return self._network, self._tokenizer
            try:
                from transformers import AutoModel, AutoTokenizer
            except ImportError as exc:  # pragma: no cover - dependency guard
                raise EmbeddingError(
                    "The transformers embedding backend needs `torch` and "
                    "`transformers`; install them or use the ollama backend."
                ) from exc
            # A cached snapshot is used without touching the network: recall is
            # local-first and must not phone the Hub on every start.
            offline = hf_model_cached(self.model)
            try:
                tokenizer = AutoTokenizer.from_pretrained(
                    self.model, local_files_only=offline
                )
                network = AutoModel.from_pretrained(
                    self.model, local_files_only=offline
                ).eval()
            except Exception as exc:
                raise EmbeddingError(
                    f"Could not load the local embedding model {self.model!r}: {exc}"
                ) from exc
            self._tokenizer = tokenizer
            self._network = network
        return network, tokenizer

    def _torch_encode(self, texts: Sequence[str]) -> List[Sequence[float]]:
        network, tokenizer = self._load()
        import torch

        encoded = tokenizer(
            list(texts),
            padding=True,
            truncation=True,
            max_length=self.max_tokens,
            return_tensors="pt",
        )
        with torch.no_grad():
            output = network(**encoded)
        mask = encoded["attention_mask"].unsqueeze(-1).float()
        pooled = (output.last_hidden_state * mask).sum(1) / mask.sum(1).clamp(min=1e-9)
        normalised = torch.nn.functional.normalize(pooled, p=2, dim=1)
        return [row for row in normalised.tolist()]

    def embed(self, texts: Sequence[str]) -> List[Embedding]:
        """Embed *texts* on this machine, in input order."""
        wanted = [text if text is not None else "" for text in texts]
        missing = self._missing_texts(wanted)
        fresh: Dict[str, Tuple[float, ...]] = {}
        if missing:
            encode = self._encoder or self._torch_encode
            try:
                vectors = encode(missing)
            except EmbeddingError:
                raise
            except Exception as exc:
                raise EmbeddingError(f"Local embedding failed: {exc}") from exc
            fresh = self._store_all(missing, vectors)
        return self._collect(wanted, self.model, fresh=fresh)

    def embed_text(self, text: str) -> Embedding:
        return self.embed([text])[0]


@dataclass
class ReportingScorer:
    """A semantic scorer that remembers why it last failed.

    :meth:`NicoMemory.recall` deliberately swallows a broken embedder so recall
    keeps working, but the user should still learn that ranking fell back to
    words. This wrapper keeps that reason available to the caller while still
    raising, so recall's own fallback is what produces the results.
    """

    scorer: Callable[[str, List[str]], List[float]]
    error: str = ""

    def __call__(self, query: str, texts: List[str]) -> List[float]:
        try:
            return self.scorer(query, texts)
        except Exception as exc:  # noqa: BLE001 - recorded, then re-raised
            self.error = str(exc) or exc.__class__.__name__
            raise


def scorer_for(
    embedder: OllamaEmbedder | TransformersEmbedder,
) -> Callable[[str, List[str]], List[float]]:
    """Adapt an embedder to the ``semantic(query, texts) -> scores`` hook.

    Scores are cosines clamped into ``0..1`` because
    :class:`NicoMemory` blends them with non-negative lexical and recency terms;
    a negative cosine would otherwise let an unrelated memory rank below the
    ones that simply did not match.
    """

    def score(query: str, texts: List[str]) -> List[float]:
        query = (query or "").strip()
        candidates = list(texts)
        if not query or not candidates:
            return [0.0] * len(candidates)
        vectors = embedder.embed([query, *candidates])
        query_vector = vectors[0].vector
        scores: List[float] = []
        for item in vectors[1:]:
            try:
                value = cosine_similarity(query_vector, item.vector)
            except ValueError:
                value = 0.0
            scores.append(max(0.0, min(1.0, value)))
        return scores

    return score


def ollama_serves_embeddings(
    host: str = DEFAULT_OLLAMA_HOST,
    model: str = "",
    *,
    transport: Optional[Transport] = None,
    timeout: float = 2.0,
) -> bool:
    """Return whether this Ollama build really answers an embedding request.

    A reachable server is not enough: builds started without embedding support
    answer 501, which must not be mistaken for a working backend.
    """
    chosen = (model or "probe").strip() or "probe"
    probe = OllamaEmbedder(
        chosen, host=host, timeout=timeout, transport=transport, cache_size=0
    )
    try:
        probe.embed(["probe"])
    except EmbeddingError:
        return False
    return True


def transformers_available() -> bool:
    """Return whether the optional local model runtime can be imported."""
    return all(
        importlib.util.find_spec(name) is not None for name in ("torch", "transformers")
    )


def hf_model_cached(model: str = DEFAULT_HF_EMBEDDING_MODEL) -> bool:
    """Return whether *model* already has a local Hugging Face snapshot."""
    configured = os.environ.get("HF_HUB_CACHE") or os.environ.get(
        "HUGGINGFACE_HUB_CACHE"
    )
    root = (
        Path(configured)
        if configured
        else Path.home() / ".cache" / "huggingface" / "hub"
    )
    folder = root / ("models--" + model.replace("/", "--"))
    return (folder / "snapshots").is_dir()


def embedder_for(config: Any) -> Optional[OllamaEmbedder | TransformersEmbedder]:
    """Build the configured local embedder, or ``None`` when none is usable.

    ``nico.embedding_backend`` picks the backend (``auto`` by default).
    ``nico.embedding_model`` names the model for whichever backend runs: an
    Ollama tag for ``ollama``, a Hugging Face repo for ``transformers``, and
    for ``auto`` an HF repo id is recognised by its slash. An install with
    nothing usable degrades to lexical recall; that is not an error.
    """
    nico = getattr(config, "nico", None)
    engine = getattr(config, "engine", None)
    ollama = getattr(engine, "ollama", None)
    backend = str(getattr(nico, "embedding_backend", "") or "auto").strip().lower()
    configured = str(getattr(nico, "embedding_model", "") or "").strip()
    chat_model = str(getattr(nico, "default_model", "") or "").strip()
    host = str(getattr(ollama, "host", "") or DEFAULT_OLLAMA_HOST)
    hf_model = configured if "/" in configured else DEFAULT_HF_EMBEDDING_MODEL

    if backend == "transformers":
        return TransformersEmbedder(hf_model) if transformers_available() else None
    if backend == "ollama":
        chosen = configured or chat_model
        if not chosen:
            return None
        try:
            return OllamaEmbedder(chosen, host=host)
        except EmbeddingError:
            return None

    # auto: a working Ollama embedding endpoint is cheapest, then the local
    # transformers model. Nothing here ever leaves this machine.
    chosen = configured or chat_model
    if chosen and ollama_serves_embeddings(host, chosen):
        try:
            return OllamaEmbedder(chosen, host=host)
        except EmbeddingError:  # pragma: no cover - construction is validated
            logger.debug("Ollama embedder rejected the configuration", exc_info=True)
    if transformers_available():
        return TransformersEmbedder(hf_model)
    return None


def default_semantic_scorer(
    config: Any,
) -> Optional[Callable[[str, List[str]], List[float]]]:
    """Return a local semantic scorer for *config*, or ``None`` if unavailable."""
    embedder = embedder_for(config)
    return scorer_for(embedder) if embedder is not None else None


__all__ = [
    "DEFAULT_CACHE_SIZE",
    "DEFAULT_HF_EMBEDDING_MODEL",
    "DEFAULT_OLLAMA_HOST",
    "DEFAULT_TIMEOUT",
    "Embedding",
    "EmbeddingError",
    "OllamaEmbedder",
    "ReportingScorer",
    "TransformersEmbedder",
    "UNSUPPORTED_HINT",
    "cosine_similarity",
    "default_semantic_scorer",
    "embedder_for",
    "hf_model_cached",
    "ollama_serves_embeddings",
    "scorer_for",
    "transformers_available",
]
