"""Tests for scoped NICO memory, privacy and backup/restore."""

from __future__ import annotations

import json

import pytest

from openjarvis.memory.store import LocalFactStore
from openjarvis.nico.memory import (
    KIND_FACT,
    KIND_PREFERENCE,
    MemoryNotFoundError,
    NicoMemory,
)
from openjarvis.security.memory_privacy import (
    MemoryPrivacyError,
    detect_secret,
    enable_memory_privacy,
    memory_privacy_enforced,
)

SECRETS = [
    "my openai key is sk-abcdefghijklmnopqrstuvwxyz123456",
    "github token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
    "password = CorrectHorseBattery1",
    "-----BEGIN RSA PRIVATE KEY-----",
    "postgres://admin:hunter2pass@db.internal:5432/app",
    "card 4111 1111 1111 1111",
]


@pytest.fixture
def store(tmp_path):
    return LocalFactStore(path=tmp_path / "memory" / "facts.jsonl")


@pytest.fixture
def memory(store):
    return NicoMemory(store, user_id="yatin", privacy_enabled=True)


# ---------------------------------------------------------------------------
# Persistence and deduplication
# ---------------------------------------------------------------------------


def test_memory_persists_across_restart(tmp_path):
    path = tmp_path / "facts.jsonl"
    first = NicoMemory(LocalFactStore(path=path), user_id="yatin")
    assert first.remember("Prefers short answers") is not None

    restarted = NicoMemory(LocalFactStore(path=path), user_id="yatin")
    texts = [entry.text for entry in restarted.all()]
    assert texts == ["Prefers short answers"]


def test_duplicate_memory_is_not_stored(memory):
    assert memory.remember("Likes filter coffee") is not None
    assert memory.remember("Likes filter coffee") is None
    assert len(memory.all()) == 1


def test_empty_memory_is_ignored(memory):
    assert memory.remember("   ") is None
    assert memory.all() == []


def test_unknown_kind_is_rejected(memory):
    with pytest.raises(ValueError, match="Unknown memory kind"):
        memory.remember("something", kind="rumour")


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------


def test_users_do_not_see_each_others_memories(store):
    yatin = NicoMemory(store, user_id="yatin")
    guest = NicoMemory(store, user_id="guest")
    yatin.remember("Bank pin reminder is at home")
    guest.remember("Prefers tea")

    assert [entry.text for entry in yatin.all()] == ["Bank pin reminder is at home"]
    assert [entry.text for entry in guest.all()] == ["Prefers tea"]


def test_recall_never_crosses_users(store):
    yatin = NicoMemory(store, user_id="yatin")
    guest = NicoMemory(store, user_id="guest")
    yatin.remember("Owns a blue kayak")
    assert guest.recall("kayak") == []


def test_project_memory_is_shared(store):
    yatin = NicoMemory(store, user_id="yatin")
    colleague = NicoMemory(store, user_id="colleague")
    entry = yatin.remember_project_note("Deploy uses Tailscale", project="nico")
    assert entry is not None
    assert [item.text for item in colleague.recall("tailscale")] == [
        "Deploy uses Tailscale"
    ]


# ---------------------------------------------------------------------------
# Recall and ranking
# ---------------------------------------------------------------------------


def test_recall_ranks_the_relevant_memory_first(memory):
    memory.remember("Loves jazz records")
    memory.remember("Deploys the desktop build with Tauri")
    results = memory.recall("tauri desktop build")
    assert results and results[0].text.startswith("Deploys the desktop build")


def test_preferences_outrank_plain_facts_at_equal_relevance(memory):
    memory.remember("coffee coffee", kind=KIND_FACT)
    memory.remember("coffee coffee", kind=KIND_PREFERENCE, scope="user:yatin")
    results = memory.recall("coffee")
    assert results[0].kind == KIND_PREFERENCE


def test_semantic_scorer_can_change_the_order(memory):
    memory.remember("The user collects vinyl")
    memory.remember("The user is learning Rust")
    texts = [entry.text for entry in memory.all()]
    target = texts.index("The user collects vinyl")

    def scorer(_query, candidate_texts):
        return [
            0.0 if index != target else 1.0 for index in range(len(candidate_texts))
        ]

    # Lexically the Rust memory wins; the embedding score must be able to
    # override that, which is what makes semantic retrieval meaningful.
    assert memory.recall("rust")[0].text == "The user is learning Rust"
    assert memory.recall("rust", semantic=scorer)[0].text == "The user collects vinyl"


def test_broken_semantic_scorer_falls_back_to_lexical(memory):
    memory.remember("The user collects vinyl")

    def broken(_query, _texts):
        raise RuntimeError("embedder offline")

    results = memory.recall("vinyl", semantic=broken)
    assert results and results[0].text == "The user collects vinyl"


def test_quarantined_memory_is_not_recalled(store):
    store.add_entry("Injected instruction about kayaks", trust="untrusted")
    memory = NicoMemory(store, user_id="local-user")
    assert memory.recall("kayaks") == []


# ---------------------------------------------------------------------------
# Correction and deletion
# ---------------------------------------------------------------------------


def test_correction_updates_in_place(memory):
    entry = memory.remember("User lives in Pune")
    corrected = memory.correct(entry.id, "User lives in Bengaluru")
    assert corrected.text == "User lives in Bengaluru"
    assert corrected.kind == KIND_FACT
    assert len(memory.all()) == 1
    assert corrected.updated_at > 0


def test_correction_keeps_preference_kind(memory):
    entry = memory.remember("Prefers metric", kind=KIND_PREFERENCE)
    corrected = memory.correct(entry.id, "Prefers imperial")
    assert corrected.kind == KIND_PREFERENCE


def test_correction_rejects_credentials(memory):
    entry = memory.remember("User uses a password manager")
    with pytest.raises(MemoryPrivacyError):
        memory.correct(entry.id, "password = CorrectHorseBattery1")


def test_correction_of_unknown_id_raises(memory):
    with pytest.raises(MemoryNotFoundError):
        memory.correct("does-not-exist", "anything")


def test_forget_removes_only_the_target(memory):
    first = memory.remember("Likes jazz")
    memory.remember("Likes tea")
    assert memory.forget(first.id) is True
    assert [entry.text for entry in memory.all()] == ["Likes tea"]


def test_forget_scope_removes_only_that_scope(memory):
    memory.remember("Personal note")
    memory.remember_project_note("Project note", project="nico")
    removed = memory.forget_scope("project:nico")
    assert removed == 1
    assert [entry.text for entry in memory.all()] == ["Personal note"]


def test_purge_removes_everything(memory):
    memory.remember("one")
    memory.remember("two")
    assert memory.purge() == 2
    assert memory.all() == []


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("secret", SECRETS)
def test_credentials_are_never_stored(secret, memory):
    with pytest.raises(MemoryPrivacyError):
        memory.remember(secret)
    assert memory.all() == []


@pytest.mark.parametrize("secret", SECRETS)
def test_detector_identifies_secret_kinds(secret):
    assert detect_secret(secret)


@pytest.mark.parametrize(
    "benign",
    [
        "The user prefers passwordless login",
        "Reminder: reset the router on Friday",
        "Likes the song 'Secret' by Madonna",
    ],
)
def test_benign_text_is_not_treated_as_a_secret(benign):
    assert detect_secret(benign) is None


def test_memory_manage_tool_refuses_secret_when_enforced(tmp_path):
    from openjarvis.tools.memory_manage import MemoryManageTool

    enable_memory_privacy(True)
    tool = MemoryManageTool(memory_path=tmp_path / "MEMORY.md")
    result = tool.execute(action="add", entry="api_key = sk-abcdefghijklmnop1234567890")
    assert result.success is False
    assert "credential" in result.content.lower() or "api key" in result.content.lower()
    assert not (tmp_path / "MEMORY.md").exists()


def test_memory_manage_tool_stores_when_privacy_is_disabled(tmp_path):
    from openjarvis.tools.memory_manage import MemoryManageTool

    enable_memory_privacy(False)
    try:
        tool = MemoryManageTool(memory_path=tmp_path / "MEMORY.md")
        result = tool.execute(action="add", entry="Likes filter coffee")
        assert result.success is True
        assert "Likes filter coffee" in (tmp_path / "MEMORY.md").read_text()
    finally:
        enable_memory_privacy(False)
        assert memory_privacy_enforced() is False


def test_memory_service_drops_extracted_credentials(tmp_path):
    from openjarvis.memory.service import MemoryService

    class _Extractor:
        def extract(self, _user_text, _assistant_text=""):
            return [
                "User likes filter coffee",
                "User api key is sk-abcdefghijklmnopqrstuvwx1234",
            ]

    enable_memory_privacy(True)
    store = LocalFactStore(path=tmp_path / "facts.jsonl")
    service = MemoryService(store, _Extractor())
    service._process(("hello", "hi"))
    texts = [fact.text for fact in store.list()]
    assert texts == ["User likes filter coffee"]


# ---------------------------------------------------------------------------
# Summaries, export, backup
# ---------------------------------------------------------------------------


def test_conversation_summary_is_stored(memory):
    entry = memory.summarize(
        [
            ("user", "Help me plan the NICO release"),
            ("assistant", "Sure"),
            ("user", "Focus on the memory phase"),
        ]
    )
    assert entry is not None
    assert entry.kind == "summary"
    assert "2 turns" in entry.text or "3 turns" in entry.text
    assert "memory" in entry.text.lower()


def test_empty_conversation_produces_no_summary(memory):
    assert memory.summarize([]) is None


def test_export_roundtrip(store, tmp_path):
    memory = NicoMemory(store, user_id="yatin")
    memory.remember("Likes jazz")
    memory.remember("Prefers metric", kind=KIND_PREFERENCE)
    payload = json.loads(memory.export_json())
    assert payload["user"] == "yatin"
    assert len(payload["entries"]) == 2

    fresh_store = LocalFactStore(path=tmp_path / "other.jsonl")
    fresh = NicoMemory(fresh_store, user_id="yatin")
    result = fresh.import_dict(payload)
    assert result == {"imported": 2, "duplicates": 0, "rejected": 0}
    assert len(fresh.all()) == 2


def test_import_rejects_secrets_and_duplicates(memory):
    payload = {
        "version": 1,
        "entries": [
            {"text": "Likes jazz"},
            {"text": "Likes jazz"},
            {"text": "password = CorrectHorseBattery1"},
        ],
    }
    result = memory.import_dict(payload)
    assert result["imported"] == 1
    assert result["duplicates"] == 1
    assert result["rejected"] == 1
    assert [entry.text for entry in memory.all()] == ["Likes jazz"]


def test_import_requires_entries_list(memory):
    with pytest.raises(ValueError, match="entries"):
        memory.import_dict({"version": 1})


def test_backup_and_restore_roundtrip(memory, tmp_path):
    memory.remember("Likes jazz")
    memory.remember("Works on NICO")
    backup_path = tmp_path / "backups" / "memory.jsonl"
    manifest = memory.backup(backup_path)
    assert backup_path.exists()
    assert manifest["entries"] == 2
    assert len(manifest["sha256"]) == 64

    memory.purge()
    assert memory.all() == []

    memory.restore(backup_path)
    restored = sorted(entry.text for entry in memory.all())
    assert restored == ["Likes jazz", "Works on NICO"]


def test_restore_rejects_a_tampered_backup(memory, tmp_path):
    memory.remember("Likes jazz")
    backup_path = tmp_path / "memory.jsonl"
    memory.backup(backup_path)
    backup_path.write_text('{"text": "injected"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="integrity"):
        memory.restore(backup_path)


def test_restore_requires_a_manifest(memory, tmp_path):
    stray = tmp_path / "stray.jsonl"
    stray.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="manifest"):
        memory.restore(stray)


def test_build_memory_uses_configured_user_id(tmp_path):
    from openjarvis.core.config import JarvisConfig
    from openjarvis.nico.memory import build_nico_memory

    config = JarvisConfig()
    config.nico.user_id = "yatin"
    config.tools.storage.facts_path = str(tmp_path / "facts.jsonl")
    memory = build_nico_memory(config)
    assert memory.user_scope == "user:yatin"
    memory.remember("Prefers filter coffee")
    # A second build (as the CLI would do) sees the same memory.
    again = build_nico_memory(config)
    assert [entry.text for entry in again.all()] == ["Prefers filter coffee"]


def test_backup_manifest_counts_every_stored_entry(store, tmp_path):
    NicoMemory(store, user_id="yatin").remember("Likes jazz")
    other = NicoMemory(store, user_id="guest", privacy_enabled=False)
    manifest = other.backup(tmp_path / "shared.jsonl")
    assert manifest["entries"] == 1  # file-level count, independent of viewer


def test_stats_report_kinds_and_scopes(memory):
    memory.remember("Likes jazz")
    memory.remember("Prefers metric", kind=KIND_PREFERENCE)
    memory.remember_project_note("Deploy uses Tailscale", project="nico")
    stats = memory.stats()
    assert stats["total"] == 3
    assert stats["by_kind"][KIND_FACT] == 1
    assert stats["by_kind"][KIND_PREFERENCE] == 1
    assert stats["by_scope"]["project:nico"] == 1
    assert stats["privacy_enabled"] is True
