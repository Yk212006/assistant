"""Tests for the BM25 memory backend.

BM25 retrieval is implemented in the native ``openjarvis_rust`` extension, so
no third-party Python retrieval library is imported or required here. The
previous ``importorskip("rank_bm25")`` guard outlived the Python fallback it
protected and silently skipped this whole module; a missing extension now
fails these tests instead of hiding them.
"""

from __future__ import annotations

import uuid

from openjarvis.core.events import EventBus, EventType
from openjarvis.core.registry import MemoryRegistry
from openjarvis.tools.storage.bm25 import BM25Memory


def _make_backend() -> BM25Memory:
    """Create a BM25Memory and ensure it is registered."""
    if not MemoryRegistry.contains("bm25"):
        MemoryRegistry.register_value("bm25", BM25Memory)
    return BM25Memory()


# -- registration -----------------------------------------------------------


def test_registration_in_memory_registry():
    """Importing the module registers 'bm25' in MemoryRegistry."""
    MemoryRegistry.register_value("bm25", BM25Memory)
    assert MemoryRegistry.contains("bm25")


# -- store ------------------------------------------------------------------


def test_store_returns_id():
    backend = _make_backend()
    doc_id = backend.store("hello world")
    assert isinstance(doc_id, str)
    # The Rust backend returns a hyphenated UUID v4. The removed Python
    # fallback returned a 32-character MD5 hex digest instead.
    assert uuid.UUID(doc_id).version == 4


# -- retrieve ---------------------------------------------------------------


def test_store_and_retrieve():
    backend = _make_backend()
    backend.store(
        "Python is a programming language",
        source="wiki.md",
    )
    backend.store("The weather is sunny today", source="diary.md")
    results = backend.retrieve("programming language")
    assert len(results) >= 1
    assert "Python" in results[0].content


def test_relevance_ordering():
    backend = _make_backend()
    backend.store("cooking recipes for dinner")
    backend.store("machine learning and deep learning")
    backend.store("advanced machine learning techniques")
    results = backend.retrieve("machine learning")
    assert len(results) >= 2
    # Both ML docs should rank above cooking
    for r in results:
        assert "machine" in r.content.lower()


def test_top_k():
    backend = _make_backend()
    for i in range(10):
        backend.store(f"document number {i} about testing")
    results = backend.retrieve("testing", top_k=3)
    assert len(results) <= 3


def test_empty_store_returns_no_results():
    backend = _make_backend()
    results = backend.retrieve("anything")
    assert results == []


def test_retrieve_empty_query():
    backend = _make_backend()
    backend.store("some content")
    results = backend.retrieve("   ")
    assert results == []


# -- delete -----------------------------------------------------------------


def test_delete():
    backend = _make_backend()
    doc_id = backend.store("deletable content")
    assert backend.count() == 1
    assert backend.delete(doc_id) is True
    assert backend.count() == 0
    # Verify retrieval no longer returns it
    results = backend.retrieve("deletable")
    assert len(results) == 0


def test_delete_nonexistent():
    backend = _make_backend()
    assert backend.delete("nonexistent_id") is False


def test_delete_nonexistent_leaves_index_untouched():
    backend = _make_backend()
    doc_id = backend.store("surviving document")
    assert backend.delete("nonexistent_id") is False
    assert backend.count() == 1
    assert backend.delete(doc_id) is True


def test_delete_keeps_other_documents():
    backend = _make_backend()
    keep_id = backend.store("Python programming language", source="keep.md")
    drop_id = backend.store("Python deletion target", source="drop.md")

    assert backend.delete(drop_id) is True
    assert backend.count() == 1
    assert backend.retrieve("deletion target") == []
    results = backend.retrieve("programming language")
    assert len(results) == 1
    assert results[0].source == "keep.md"

    assert backend.delete(keep_id) is True
    assert backend.count() == 0


def test_delete_is_idempotent():
    backend = _make_backend()
    doc_id = backend.store("content deleted twice")
    assert backend.delete(doc_id) is True
    assert backend.delete(doc_id) is False
    assert backend.delete(doc_id) is False
    assert backend.count() == 0


def test_delete_preserves_surviving_metadata():
    backend = _make_backend()
    alpha_id = backend.store("alpha record", source="a.md", metadata={"key": "alpha"})
    beta_id = backend.store("beta record", source="b.md", metadata={"key": "beta"})
    assert alpha_id != beta_id

    assert backend.delete(alpha_id) is True
    results = backend.retrieve("beta")
    assert len(results) == 1
    assert results[0].source == "b.md"
    assert results[0].metadata == {"key": "beta"}
    # The surviving id still refers to a live document.
    assert backend.delete(beta_id) is True
    assert backend.count() == 0


# -- clear ------------------------------------------------------------------


def test_clear():
    backend = _make_backend()
    backend.store("doc one")
    backend.store("doc two")
    assert backend.count() == 2
    backend.clear()
    assert backend.count() == 0
    results = backend.retrieve("doc")
    assert results == []


def test_clear_on_empty_index():
    backend = _make_backend()
    assert backend.count() == 0
    backend.clear()
    assert backend.count() == 0
    assert backend.retrieve("anything") == []


def test_repeated_clear_is_idempotent():
    backend = _make_backend()
    backend.store("doc one")
    backend.store("doc two")
    backend.clear()
    backend.clear()
    assert backend.count() == 0
    assert backend.retrieve("doc") == []


def test_store_after_clear_rebuilds_index():
    backend = _make_backend()
    backend.store("obsolete document about weather")
    backend.clear()

    new_id = backend.store("fresh document about compilers")
    assert backend.count() == 1
    assert backend.retrieve("weather") == []
    results = backend.retrieve("compilers")
    assert len(results) == 1
    assert results[0].content == "fresh document about compilers"
    assert backend.delete(new_id) is True


def test_clear_after_delete():
    backend = _make_backend()
    doc_id = backend.store("deletable content")
    assert backend.delete(doc_id) is True
    assert backend.count() == 0
    backend.clear()
    assert backend.count() == 0


# -- event bus integration --------------------------------------------------


def test_event_bus_store():
    bus = EventBus(record_history=True)
    backend = _make_backend()
    import openjarvis.tools.storage.bm25 as mod

    original = mod.get_event_bus
    mod.get_event_bus = lambda: bus
    try:
        backend.store("test event emission")
        events = [e for e in bus.history if e.event_type == EventType.MEMORY_STORE]
        assert len(events) == 1
        assert events[0].data["backend"] == "bm25"
        assert "doc_id" in events[0].data
    finally:
        mod.get_event_bus = original


def test_event_bus_retrieve():
    bus = EventBus(record_history=True)
    backend = _make_backend()
    backend.store("searchable content for events")
    import openjarvis.tools.storage.bm25 as mod

    original = mod.get_event_bus
    mod.get_event_bus = lambda: bus
    try:
        backend.retrieve("searchable")
        events = [e for e in bus.history if e.event_type == EventType.MEMORY_RETRIEVE]
        assert len(events) == 1
        assert events[0].data["backend"] == "bm25"
        assert events[0].data["num_results"] >= 1
    finally:
        mod.get_event_bus = original
