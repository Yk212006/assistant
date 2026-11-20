"""Tests for local embeddings and semantic memory recall.

The parsing, caching and ranking paths run against an injected transport, so
they are deterministic and need no network. One class is gated on a reachable
local Ollama: it proves the real vector path on this machine when Ollama is up
and skips (like the other environment-gated tests) when it is not.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from openjarvis.memory.store import LocalFactStore
from openjarvis.nico.embeddings import (
    DEFAULT_HF_EMBEDDING_MODEL,
    EmbeddingError,
    OllamaEmbedder,
    TransformersEmbedder,
    cosine_similarity,
    default_semantic_scorer,
    embedder_for,
    hf_model_cached,
    scorer_for,
    transformers_available,
)
from openjarvis.nico.memory import NicoMemory


class FakeTransport:
    """Records requests and replays canned Ollama responses."""

    def __init__(self, responses: dict[str, tuple[int, dict]]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url: str, body: bytes, timeout: float):
        payload = json.loads(body.decode("utf-8"))
        self.calls.append((url, payload))
        path = "/" + url.split("/", 3)[-1]
        status, data = self.responses.get(path, (500, {"error": "not stubbed"}))
        return status, json.dumps(data).encode("utf-8")

    @property
    def paths(self) -> list[str]:
        return [url.split("/", 3)[-1] for url, _ in self.calls]


def batch_transport(vectors: list[list[float]]) -> FakeTransport:
    return FakeTransport({"/api/embed": (200, {"embeddings": vectors})})


# ---------------------------------------------------------------------------
# Cosine
# ---------------------------------------------------------------------------


def test_cosine_is_one_for_identical_vectors():
    assert cosine_similarity([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == pytest.approx(1.0)


def test_cosine_is_zero_for_orthogonal_vectors():
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)


def test_cosine_rejects_mismatched_and_zero_vectors():
    with pytest.raises(ValueError, match="same length"):
        cosine_similarity([1.0], [1.0, 2.0])
    with pytest.raises(ValueError, match="zero vector"):
        cosine_similarity([0.0, 0.0], [1.0, 1.0])


# ---------------------------------------------------------------------------
# Ollama transport
# ---------------------------------------------------------------------------


def test_embed_batches_and_caches_repeated_texts():
    # Two distinct texts, so the batch has two embeddings despite three inputs.
    transport = batch_transport([[1.0, 0.0], [0.0, 1.0]])
    embedder = OllamaEmbedder("qwen2.5:3b", transport=transport)

    first = embedder.embed(["a", "b", "a"])
    second = embedder.embed(["b"])

    assert [item.vector for item in first] == [
        (1.0, 0.0),
        (0.0, 1.0),
        (1.0, 0.0),
    ]
    assert second[0].vector == (0.0, 1.0)
    # One batched request for the two distinct texts; the repeat is served
    # from the cache, so no second request is made at all.
    assert transport.paths == ["api/embed"]
    assert transport.calls[0][1]["input"] == ["a", "b"]


def test_embed_uses_the_configured_model_and_host():
    transport = batch_transport([[1.0]])
    embedder = OllamaEmbedder(
        "nomic-embed-text", host="http://127.0.0.1:9999", transport=transport
    )

    embedder.embed(["hello"])

    url, payload = transport.calls[0]
    assert url == "http://127.0.0.1:9999/api/embed"
    assert payload["model"] == "nomic-embed-text"


def test_missing_batch_endpoint_falls_back_to_single_embeddings():
    transport = FakeTransport(
        {
            "/api/embed": (404, {"error": "not found"}),
            "/api/embeddings": (200, {"embedding": [0.25, 0.75]}),
        }
    )
    embedder = OllamaEmbedder("old-ollama", transport=transport)

    vectors = embedder.embed(["one", "two"])

    assert transport.paths == ["api/embed", "api/embeddings", "api/embeddings"]
    assert [item.vector for item in vectors] == [(0.25, 0.75)] * 2


def test_server_without_embeddings_reports_the_fix():
    """Ollama started without --embeddings answers 501 on both endpoints."""
    transport = FakeTransport(
        {
            "/api/embed": (501, {"error": "does not support embeddings"}),
            "/api/embeddings": (501, {"error": "does not support embeddings"}),
        }
    )
    embedder = OllamaEmbedder("qwen2.5:3b", transport=transport)

    with pytest.raises(EmbeddingError, match="--embeddings"):
        embedder.embed(["hello"])
    assert transport.paths == ["api/embed", "api/embeddings"]


def test_http_error_is_a_clear_embedding_error():
    transport = FakeTransport({"/api/embed": (503, {"error": "loading model"})})
    embedder = OllamaEmbedder("qwen2.5:3b", transport=transport)

    with pytest.raises(EmbeddingError, match="HTTP 503"):
        embedder.embed(["hello"])


def test_invalid_json_and_wrong_counts_are_rejected():
    broken = FakeTransport({"/api/embed": (200, {"oops": True})})
    with pytest.raises(EmbeddingError, match="no embeddings"):
        OllamaEmbedder("m", transport=broken).embed(["x"])

    short = batch_transport([[1.0, 0.0]])
    with pytest.raises(EmbeddingError, match="1 vectors for 2 inputs"):
        OllamaEmbedder("m", transport=short).embed(["x", "y"])

    ragged = batch_transport([[1.0, 0.0], [1.0]])
    with pytest.raises(EmbeddingError, match="inconsistent dimensions"):
        OllamaEmbedder("m", transport=ragged).embed(["x", "y"])


def test_empty_model_is_refused_at_construction():
    with pytest.raises(EmbeddingError, match="No embedding model configured"):
        OllamaEmbedder("   ")


def test_unreachable_host_raises_embedding_error():
    def refuse(url: str, body: bytes, timeout: float):
        raise urllib.error.URLError("connection refused")

    embedder = OllamaEmbedder("m", transport=refuse)
    with pytest.raises(EmbeddingError, match="connection refused"):
        embedder.embed(["x"])


# ---------------------------------------------------------------------------
# Scorer and hybrid recall
# ---------------------------------------------------------------------------


def test_scorer_clamps_cosines_into_zero_to_one():
    # Opposite vectors: a negative cosine must not become a negative score.
    transport = batch_transport([[1.0, 0.0], [-1.0, 0.0], [1.0, 1.0]])
    score = scorer_for(OllamaEmbedder("m", transport=transport))

    values = score("query", ["opposite", "same"])

    assert values[0] == 0.0
    assert 0.0 < values[1] <= 1.0


def test_scorer_returns_zero_for_empty_query_or_documents():
    transport = batch_transport([[1.0]])
    score = scorer_for(OllamaEmbedder("m", transport=transport))

    assert score("", ["doc"]) == [0.0]
    assert score("q", []) == []


def test_semantic_recall_finds_a_paraphrase_lexical_cannot(tmp_path):
    """The embedder must change ranking, not just decorate it."""

    class ParaphraseEmbedder:
        """Vectors that put the paraphrase near the query, the distractor far."""

        def embed(self, texts):
            from openjarvis.nico.embeddings import Embedding

            table = {
                "what do i drink in the morning": (1.0, 0.0, 0.0),
                "my usual breakfast beverage is a flat white": (0.95, 0.05, 0.0),
                "the morning standup starts at 09:30": (0.0, 1.0, 0.0),
            }
            return [
                Embedding("fake", table.get(text.strip().lower(), (0.0, 0.0, 1.0)))
                for text in texts
            ]

    memory = NicoMemory(LocalFactStore(path=tmp_path / "facts.jsonl"), user_id="yatin")
    memory.remember("My usual breakfast beverage is a flat white")
    # Shares the word "morning", so words alone rank this one first.
    memory.remember("The morning standup starts at 09:30")

    lexical = memory.recall("what do i drink in the morning", top_k=1)
    semantic = memory.recall(
        "what do i drink in the morning",
        top_k=1,
        semantic=scorer_for(ParaphraseEmbedder()),
    )

    assert lexical and lexical[0].text == "The morning standup starts at 09:30"
    assert (
        semantic and semantic[0].text == "My usual breakfast beverage is a flat white"
    )


def test_a_broken_embedder_degrades_to_lexical_recall(tmp_path):
    memory = NicoMemory(LocalFactStore(path=tmp_path / "facts.jsonl"), user_id="yatin")
    memory.remember("Prefers filter coffee")

    def explode(query, texts):
        raise RuntimeError("ollama went away")

    entries = memory.recall("coffee", semantic=explode)

    assert [entry.text for entry in entries] == ["Prefers filter coffee"]
    assert entries[0].score > 0


# ---------------------------------------------------------------------------
# Config wiring
# ---------------------------------------------------------------------------


def _config(
    embedding_model: str = "",
    default_model: str = "qwen2.5:3b",
    embedding_backend: str = "ollama",
):
    return SimpleNamespace(
        nico=SimpleNamespace(
            embedding_model=embedding_model,
            default_model=default_model,
            local_only=True,
            embedding_backend=embedding_backend,
        ),
        engine=SimpleNamespace(ollama=SimpleNamespace(host="http://localhost:11434")),
    )


def test_embedding_model_prefers_its_own_setting():
    embedder = embedder_for(_config(embedding_model="nomic-embed-text"))
    assert isinstance(embedder, OllamaEmbedder)
    assert embedder.model == "nomic-embed-text"


def test_embedding_model_falls_back_to_the_chat_model():
    embedder = embedder_for(_config())
    assert isinstance(embedder, OllamaEmbedder)
    assert embedder.model == "qwen2.5:3b"


def test_no_configured_model_means_lexical_only():
    config = _config(embedding_model="", default_model="")

    assert embedder_for(config) is None
    assert default_semantic_scorer(config) is None


def test_auto_prefers_a_working_ollama(monkeypatch):
    import openjarvis.nico.embeddings as module

    monkeypatch.setattr(module, "ollama_serves_embeddings", lambda *a, **k: True)
    embedder = embedder_for(_config(embedding_backend="auto"))

    assert isinstance(embedder, OllamaEmbedder)


def test_auto_falls_back_to_the_local_transformers_model(monkeypatch):
    import openjarvis.nico.embeddings as module

    monkeypatch.setattr(module, "ollama_serves_embeddings", lambda *a, **k: False)
    monkeypatch.setattr(module, "transformers_available", lambda: True)
    embedder = embedder_for(_config(embedding_backend="auto"))

    assert isinstance(embedder, TransformersEmbedder)
    # A chat tag like qwen2.5:3b is not an HF repo id, so the default model runs.
    assert embedder.model == DEFAULT_HF_EMBEDDING_MODEL


def test_auto_uses_an_explicit_hf_repo_id(monkeypatch):
    import openjarvis.nico.embeddings as module

    monkeypatch.setattr(module, "ollama_serves_embeddings", lambda *a, **k: False)
    monkeypatch.setattr(module, "transformers_available", lambda: True)
    embedder = embedder_for(
        _config(embedding_model="BAAI/bge-small-en-v1.5", embedding_backend="auto")
    )

    assert isinstance(embedder, TransformersEmbedder)
    assert embedder.model == "BAAI/bge-small-en-v1.5"


def test_auto_without_any_runtime_is_lexical_only(monkeypatch):
    import openjarvis.nico.embeddings as module

    monkeypatch.setattr(module, "ollama_serves_embeddings", lambda *a, **k: False)
    monkeypatch.setattr(module, "transformers_available", lambda: False)

    assert embedder_for(_config(embedding_backend="auto")) is None


def test_ollama_capability_probe_rejects_a_501_server():
    from openjarvis.nico.embeddings import ollama_serves_embeddings

    transport = FakeTransport(
        {
            "/api/embed": (501, {"error": "does not support embeddings"}),
            "/api/embeddings": (501, {"error": "does not support embeddings"}),
        }
    )

    assert ollama_serves_embeddings(transport=transport) is False


def test_ollama_capability_probe_accepts_a_working_server():
    from openjarvis.nico.embeddings import ollama_serves_embeddings

    transport = batch_transport([[1.0, 0.0]])

    assert ollama_serves_embeddings(transport=transport) is True


# ---------------------------------------------------------------------------
# Transformers backend (model injected, so no download in unit tests)
# ---------------------------------------------------------------------------


def test_transformers_backend_caches_and_preserves_order():
    calls: list[list[str]] = []

    def encode(texts):
        calls.append(list(texts))
        return [[1.0, 0.0] if "tea" in text else [0.0, 1.0] for text in texts]

    embedder = TransformersEmbedder(encoder=encode)

    first = embedder.embed(["tea", "coffee", "tea"])
    second = embedder.embed(["coffee"])

    assert [item.vector for item in first] == [(1.0, 0.0), (0.0, 1.0), (1.0, 0.0)]
    assert second[0].vector == (0.0, 1.0)
    assert calls == [["tea", "coffee"]]


def test_transformers_backend_reports_a_failed_model():
    def broken(texts):
        raise RuntimeError("CUDA is not the problem, the file is missing")

    embedder = TransformersEmbedder(encoder=broken)

    with pytest.raises(EmbeddingError, match="Local embedding failed"):
        embedder.embed(["anything"])


def test_transformers_backend_rejects_wrong_vector_counts():
    embedder = TransformersEmbedder(encoder=lambda texts: [[1.0]])

    with pytest.raises(EmbeddingError, match="1 vectors for 2 inputs"):
        embedder.embed(["a", "b"])


def test_hf_model_cache_probe_honours_the_environment(monkeypatch, tmp_path):
    root = tmp_path / "hub"
    folder = root / ("models--" + DEFAULT_HF_EMBEDDING_MODEL.replace("/", "--"))
    monkeypatch.setenv("HF_HUB_CACHE", str(root))

    assert hf_model_cached() is False
    (folder / "snapshots").mkdir(parents=True)
    assert hf_model_cached() is True


# ---------------------------------------------------------------------------
# Live: real local embeddings
# ---------------------------------------------------------------------------


def _ollama_models() -> list[str]:
    try:
        with urllib.request.urlopen(
            "http://localhost:11434/api/tags", timeout=1.5
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return []
    return [
        str(item.get("name") or "")
        for item in payload.get("models", [])
        if isinstance(item, dict)
    ]


LIVE_MODELS = _ollama_models()


def _live_embedding_problem() -> str:
    """Return why live embeddings cannot run here, or "" when they can."""
    if not LIVE_MODELS:
        return "local Ollama is not reachable"
    try:
        OllamaEmbedder(LIVE_MODELS[0], timeout=30.0).embed(["probe"])
    except EmbeddingError as exc:
        return str(exc)
    return ""


LIVE_PROBLEM = _live_embedding_problem()


@pytest.mark.skipif(bool(LIVE_PROBLEM), reason=LIVE_PROBLEM or "embeddings work")
class TestLiveOllamaEmbeddings:
    def test_real_vectors_from_the_local_model(self):
        embedder = OllamaEmbedder(LIVE_MODELS[0])

        vectors = embedder.embed(["NICO recalls this memory", "another memory"])

        assert len(vectors) == 2
        assert vectors[0].dimensions > 8
        assert vectors[0].dimensions == vectors[1].dimensions
        assert any(value != 0.0 for value in vectors[0].vector)
        assert cosine_similarity(vectors[0].vector, vectors[0].vector) == pytest.approx(
            1.0
        )


LIVE_HF_PROBLEM = (
    ""
    if transformers_available() and hf_model_cached()
    else "local transformers embedding model is not cached"
)


@pytest.mark.skipif(bool(LIVE_HF_PROBLEM), reason=LIVE_HF_PROBLEM or "cached")
class TestLiveTransformersEmbeddings:
    """The real local model, already on disk: 384 dimensions, real ranking."""

    def test_a_paraphrase_is_closer_than_an_unrelated_memory(self):
        embedder = TransformersEmbedder()
        query = embedder.embed_text("what do i drink in the morning")
        paraphrase = embedder.embed_text("my usual breakfast beverage is a flat white")
        unrelated = embedder.embed_text("the production server listens on port 8787")

        assert query.dimensions == 384
        near = cosine_similarity(query.vector, paraphrase.vector)
        far = cosine_similarity(query.vector, unrelated.vector)
        assert near > 0.35
        assert far < 0.25
        assert near > far + 0.2

    def test_recall_returns_the_paraphrase_through_the_real_model(self, tmp_path):
        """No shared words: only the embeddings can rank this."""
        memory = NicoMemory(
            LocalFactStore(path=tmp_path / "facts.jsonl"), user_id="yatin"
        )
        memory.remember("My usual breakfast beverage is a flat white")
        memory.remember("The production server listens on port 8787")

        lexical = memory.recall("what do i drink in the morning", top_k=2)
        semantic = memory.recall(
            "what do i drink in the morning",
            top_k=1,
            semantic=scorer_for(TransformersEmbedder()),
        )

        # With no overlap both score only on recency, so the tie-break is not
        # meaningful; with embeddings the paraphrase must come first.
        assert {entry.text for entry in lexical} == {
            "My usual breakfast beverage is a flat white",
            "The production server listens on port 8787",
        }
        assert (
            semantic
            and semantic[0].text == "My usual breakfast beverage is a flat white"
        )
