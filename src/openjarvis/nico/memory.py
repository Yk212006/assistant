"""Scoped memory for NICO, built on the OpenJarvis fact store.

What this module adds on top of the existing
:class:`~openjarvis.memory.store.FactStore`:

* **scopes** — a memory belongs to a user (``user:<id>``) or a project
  (``project:<name>``), so recall can never leak one user's memories into
  another's context;
* **kinds** — ``fact``, ``preference``, ``project``, ``summary``;
* **personalisation** — explicit preferences and conversation summaries;
* **ranking** — lexical overlap, recency and kind weighting, with an optional
  embedding-based semantic score supplied by the caller;
* **correction and deletion** — individually, per scope, or everything;
* **export / import / backup / restore** — JSON and hash-verified file copies;
* **privacy** — every write is checked by
  :mod:`openjarvis.security.memory_privacy`, so credentials and API keys are
  refused rather than recalled into model context.

It is deliberately *not* a second memory database: storage, deduplication,
provenance tiers and the recall filter all remain the foundation's.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from openjarvis.memory.store import Fact, FactStore, create_fact_store
from openjarvis.security.memory_privacy import MemoryPrivacyError, guard_memory_write

KIND_FACT = "fact"
KIND_PREFERENCE = "preference"
KIND_PROJECT = "project"
KIND_SUMMARY = "summary"
VALID_KINDS = frozenset({KIND_FACT, KIND_PREFERENCE, KIND_PROJECT, KIND_SUMMARY})

EXPORT_VERSION = 1

#: Ranking weights. Kept as constants so the tests assert on ordering rather
#: than on magic numbers sprinkled through the code.
#:
#: This is a linear blend, so a memory that shares one query word can still
#: outrank a paraphrase that embeds closer to the query; that is a bounded
#: property of the ranking, not a hidden failure. With no embedder configured the
#: semantic term is always zero and the order is purely lexical + recency.
LEXICAL_WEIGHT = 0.6
RECENCY_WEIGHT = 0.25
SEMANTIC_WEIGHT = 0.5
RECENCY_HALF_LIFE_DAYS = 30.0
KIND_BOOST = {KIND_PREFERENCE: 0.15, KIND_PROJECT: 0.10, KIND_SUMMARY: 0.05}

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "and",
        "or",
        "but",
        "is",
        "are",
        "was",
        "were",
        "to",
        "of",
        "in",
        "on",
        "for",
        "with",
        "at",
        "by",
        "from",
        "as",
        "it",
        "that",
        "this",
        "i",
        "you",
        "my",
        "me",
        "we",
        "our",
        "be",
    }
)


@dataclass(slots=True)
class MemoryEntry:
    """One scoped memory, decoupled from its storage position."""

    id: str
    text: str
    kind: str = KIND_FACT
    scope: str = ""
    source: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    trust: str = ""
    score: float = 0.0

    @property
    def trusted_for_recall(self) -> bool:
        """Mirror the fact store's provenance rule (unknown tiers fail closed)."""
        return (self.trust or "").strip().lower() in {"", "auto", "trusted"}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "kind": self.kind,
            "scope": self.scope,
            "source": self.source,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "trust": self.trust,
        }


class MemoryNotFoundError(KeyError):
    """Raised when a memory identifier does not match any visible entry."""


class NicoMemory:
    """Scoped, user-isolated long-term memory for NICO."""

    def __init__(
        self,
        store: FactStore,
        *,
        user_id: str = "local-user",
        projects: Sequence[str] = (),
        privacy_enabled: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._user_id = (user_id or "local-user").strip()
        self._projects = tuple(project.strip() for project in projects if project)
        self._privacy = bool(privacy_enabled)
        self._clock = clock

    # -- identity / visibility ---------------------------------------------

    @property
    def user_scope(self) -> str:
        return f"user:{self._user_id}"

    @property
    def store(self) -> FactStore:
        return self._store

    def _resolve_scope(self, scope: Optional[str]) -> str:
        if scope:
            return scope.strip()
        return self.user_scope

    def _visible(self, fact: Fact) -> bool:
        """Whether *fact* belongs to a scope this instance may read."""
        scope = (fact.scope or "").strip()
        if not scope:
            return True  # legacy, unscoped rows stay visible to their owner
        if scope == self.user_scope:
            return True
        if scope.startswith("project:"):
            name = scope[len("project:") :]
            return not self._projects or name in self._projects
        return False

    @staticmethod
    def _entry_id(fact: Fact) -> str:
        payload = f"{fact.scope}|{fact.kind}|{fact.created_at:.6f}|{fact.text}"
        return hashlib.sha1(payload.encode("utf-8", "replace")).hexdigest()[:16]

    def _to_entry(self, fact: Fact, *, score: float = 0.0) -> MemoryEntry:
        return MemoryEntry(
            id=self._entry_id(fact),
            text=fact.text,
            kind=(fact.kind or KIND_FACT) or KIND_FACT,
            scope=fact.scope or "",
            source=fact.source or "",
            created_at=float(fact.created_at or 0.0),
            updated_at=float(fact.updated_at or 0.0),
            trust=fact.trust or "",
            score=score,
        )

    def _indexed(self) -> List[Tuple[int, Fact]]:
        return [
            (index, fact)
            for index, fact in enumerate(self._store.list())
            if self._visible(fact)
        ]

    def _find(self, identifier: str) -> Tuple[int, Fact]:
        for index, fact in self._indexed():
            if self._entry_id(fact) == identifier:
                return index, fact
        raise MemoryNotFoundError(f"No memory with id {identifier!r}")

    # -- writes -------------------------------------------------------------

    def remember(
        self,
        text: str,
        *,
        kind: str = KIND_FACT,
        scope: Optional[str] = None,
        source: str = "nico",
        trust: str = "",
    ) -> Optional[MemoryEntry]:
        """Store one memory. Returns ``None`` for an empty or duplicate entry.

        Raises :class:`~openjarvis.security.memory_privacy.MemoryPrivacyError`
        when *text* contains credential material.
        """
        text = (text or "").strip()
        if not text:
            return None
        kind = (kind or KIND_FACT).strip().lower()
        if kind not in VALID_KINDS:
            raise ValueError(
                f"Unknown memory kind {kind!r}; expected one of {sorted(VALID_KINDS)}"
            )
        guard_memory_write(text, enforced=self._privacy)
        resolved_scope = self._resolve_scope(scope)
        added = self._store.add_entry(
            text, source=source, trust=trust, kind=kind, scope=resolved_scope
        )
        if not added:
            return None
        for fact in reversed(self._store.list()):
            if (
                fact.text == text
                and (fact.kind or "") == kind
                and (fact.scope or "") == resolved_scope
            ):
                return self._to_entry(fact)
        return None

    def remember_preference(
        self, preference: str, *, scope: Optional[str] = None
    ) -> Optional[MemoryEntry]:
        """Record a durable user preference (ranked above ordinary facts)."""
        return self.remember(preference, kind=KIND_PREFERENCE, scope=scope)

    def remember_project_note(
        self, note: str, *, project: str
    ) -> Optional[MemoryEntry]:
        """Record a project-scoped note shared by that project's sessions."""
        if not project.strip():
            raise ValueError("A project note requires a project name")
        return self.remember(
            note, kind=KIND_PROJECT, scope=f"project:{project.strip()}"
        )

    def summarize(
        self,
        turns: Iterable[Any],
        *,
        scope: Optional[str] = None,
    ) -> Optional[MemoryEntry]:
        """Persist an extractive summary of a conversation.

        Deterministic by design: no model call, so a summary can never invent
        content, and it works offline. Accepts ``(role, content)`` pairs or
        ``{"role": ..., "content": ...}`` dicts.
        """
        normalised: List[Tuple[str, str]] = []
        for turn in turns:
            if isinstance(turn, dict):
                role = str(turn.get("role", ""))
                content = str(turn.get("content", "") or "")
            else:
                try:
                    role, content = turn  # type: ignore[misc]
                except (TypeError, ValueError):
                    continue
                role, content = str(role), str(content or "")
            content = content.strip()
            if content:
                normalised.append((role.lower() or "user", content))
        if not normalised:
            return None

        user_turns = [content for role, content in normalised if role == "user"]
        first = (user_turns[0] if user_turns else normalised[0][1])[:140]
        last = (user_turns[-1] if user_turns else normalised[-1][1])[:140]
        joined = " ".join(content for _, content in normalised)
        topics = self._top_terms(joined, limit=5)
        parts = [f"Conversation summary ({len(normalised)} turns)."]
        parts.append(f'First request: "{first}".')
        if last != first:
            parts.append(f'Latest request: "{last}".')
        if topics:
            parts.append("Topics: " + ", ".join(topics) + ".")
        return self.remember(
            " ".join(parts), kind=KIND_SUMMARY, scope=scope, source="conversation"
        )

    # -- reads --------------------------------------------------------------

    def all(
        self, *, scope: Optional[str] = None, kind: Optional[str] = None
    ) -> List[MemoryEntry]:
        """List visible memories, oldest first."""
        wanted_kind = (kind or "").strip().lower()
        entries = []
        for _, fact in self._indexed():
            if scope is not None and (fact.scope or "") != self._resolve_scope(scope):
                continue
            if wanted_kind and (fact.kind or KIND_FACT) != wanted_kind:
                continue
            entries.append(self._to_entry(fact))
        return entries

    def recall(
        self,
        query: str,
        *,
        top_k: int = 5,
        scope: Optional[str] = None,
        kind: Optional[str] = None,
        semantic: Optional[Callable[[str, List[str]], Sequence[float]]] = None,
        now: Optional[float] = None,
    ) -> List[MemoryEntry]:
        """Return the most relevant visible memories for *query*.

        ``semantic(query, texts) -> scores`` may be supplied to add embedding
        similarity from an existing retrieval backend; without it recall is
        lexical + recency + kind ranking, which is deterministic and offline.
        """
        candidates = [
            entry
            for entry in self.all(scope=scope, kind=kind)
            if entry.trusted_for_recall
        ]
        if not candidates:
            return []
        query_tokens = self._tokens(query)
        moment = self._clock() if now is None else now

        semantic_scores: List[float] = [0.0] * len(candidates)
        if semantic is not None and query_tokens:
            try:
                raw = list(semantic(query, [entry.text for entry in candidates]))
                if len(raw) == len(candidates):
                    semantic_scores = [
                        max(0.0, min(1.0, float(value))) for value in raw
                    ]
                else:
                    raise ValueError("semantic scorer returned the wrong length")
            except Exception:
                # A broken embedder must not break recall; fall back to lexical.
                semantic_scores = [0.0] * len(candidates)

        ranked: List[MemoryEntry] = []
        for entry, semantic_score in zip(candidates, semantic_scores):
            doc_tokens = self._tokens(entry.text)
            overlap = len(query_tokens & doc_tokens)
            lexical = overlap / math.sqrt(len(doc_tokens) + 1) if doc_tokens else 0.0
            last_touch = entry.updated_at or entry.created_at
            age_days = max(0.0, (moment - last_touch) / 86400)
            recency = 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS)
            score = (
                LEXICAL_WEIGHT * lexical
                + RECENCY_WEIGHT * recency
                + KIND_BOOST.get(entry.kind, 0.0)
                + SEMANTIC_WEIGHT * semantic_score
            )
            entry.score = round(score, 6)
            ranked.append(entry)

        ranked.sort(key=lambda item: (-item.score, -item.created_at))
        return ranked[: max(1, int(top_k))]

    # -- correction / deletion ---------------------------------------------

    def correct(self, identifier: str, new_text: str) -> MemoryEntry:
        """Correct a memory in place, preserving its kind, scope and provenance."""
        new_text = (new_text or "").strip()
        if not new_text:
            raise ValueError("Corrected memory text cannot be empty")
        guard_memory_write(new_text, enforced=self._privacy)
        index, fact = self._find(identifier)
        if not self._store.update(index, new_text):
            raise MemoryNotFoundError(f"Could not update memory {identifier!r}")
        updated = self._store.list()[index]
        return self._to_entry(updated)

    def forget(self, identifier: str) -> bool:
        """Delete one memory by id."""
        index, _ = self._find(identifier)
        return bool(self._store.remove(index))

    def forget_scope(self, scope: str) -> int:
        """Delete every memory in *scope*; returns the number removed."""
        resolved = self._resolve_scope(scope)
        removed = 0
        # Delete from the end so earlier indices stay valid.
        for index, fact in reversed(self._indexed()):
            if (fact.scope or "") == resolved:
                if self._store.remove(index):
                    removed += 1
        return removed

    def purge(self) -> int:
        """Delete every memory in the store."""
        return int(self._store.clear())

    def stats(self) -> Dict[str, Any]:
        entries = [entry for entry in self.all()]
        by_kind: Dict[str, int] = {}
        by_scope: Dict[str, int] = {}
        for entry in entries:
            by_kind[entry.kind] = by_kind.get(entry.kind, 0) + 1
            by_scope[entry.scope or "(unscoped)"] = (
                by_scope.get(entry.scope or "(unscoped)", 0) + 1
            )
        return {
            "total": len(entries),
            "by_kind": by_kind,
            "by_scope": by_scope,
            "user_scope": self.user_scope,
            "privacy_enabled": self._privacy,
        }

    # -- export / import / backup ------------------------------------------

    def export_dict(self) -> Dict[str, Any]:
        """Return a JSON-serialisable snapshot of every visible memory."""
        return {
            "version": EXPORT_VERSION,
            "exported_at": self._clock(),
            "user": self._user_id,
            "entries": [entry.to_dict() for entry in self.all()],
        }

    def export_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.export_dict(), indent=indent, ensure_ascii=False)

    def import_dict(
        self, payload: Dict[str, Any], *, merge: bool = True
    ) -> Dict[str, int]:
        """Import a snapshot. Secret-bearing entries are rejected, not stored."""
        if not isinstance(payload, dict):
            raise ValueError("Memory import must be a JSON object")
        entries = payload.get("entries")
        if not isinstance(entries, list):
            raise ValueError("Memory import must contain an 'entries' list")
        if not merge:
            self.purge()

        imported = duplicates = rejected = 0
        for raw in entries:
            if not isinstance(raw, dict):
                rejected += 1
                continue
            text = str(raw.get("text", "") or "").strip()
            if not text:
                rejected += 1
                continue
            kind = str(raw.get("kind", "") or KIND_FACT).strip().lower()
            if kind not in VALID_KINDS:
                kind = KIND_FACT
            scope = str(raw.get("scope", "") or "").strip() or None
            if scope and not (
                scope == self.user_scope or scope.startswith("project:") or scope == ""
            ):
                # Importing another user's memories into this store would
                # break isolation; keep the entry but attach it to this user.
                scope = None
            try:
                stored = self.remember(
                    text,
                    kind=kind,
                    scope=scope,
                    source=str(raw.get("source", "") or "import"),
                    trust=str(raw.get("trust", "") or ""),
                )
            except MemoryPrivacyError:
                rejected += 1
                continue
            if stored is None:
                duplicates += 1
            else:
                imported += 1
        return {"imported": imported, "duplicates": duplicates, "rejected": rejected}

    def _store_path(self) -> Path:
        path = getattr(self._store, "path", None)
        if path is None:
            raise RuntimeError(
                f"{type(self._store).__name__} does not expose a file path; "
                "backup/restore require the local JSONL fact store"
            )
        return Path(path)

    def backup(self, destination: str | Path) -> Dict[str, Any]:
        """Copy the memory file to *destination* and write a verified manifest."""
        source = self._store_path()
        target = Path(destination).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        data = source.read_bytes() if source.exists() else b""
        target.write_bytes(data)
        manifest = {
            "version": EXPORT_VERSION,
            "created_at": self._clock(),
            "source": str(source),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            # Count every stored entry, not only the ones visible to this
            # user: the file-level backup contains them all.
            "entries": int(self._store.count()),
        }
        self._manifest_path(target).write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )
        return manifest

    def restore(self, backup_path: str | Path) -> Dict[str, Any]:
        """Restore a backup after verifying its manifest hash."""
        source = Path(backup_path).expanduser()
        manifest_path = self._manifest_path(source)
        if not source.exists():
            raise FileNotFoundError(f"No memory backup at {source}")
        if not manifest_path.exists():
            raise ValueError(
                f"Memory backup {source} has no manifest; "
                "refusing an unverified restore"
            )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        expected = str(manifest.get("sha256", ""))
        data = source.read_bytes()
        actual = hashlib.sha256(data).hexdigest()
        if not expected or actual != expected:
            raise ValueError(
                "Memory backup integrity check failed; refusing to restore"
            )

        target = self._store_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent), prefix=target.name + ".", suffix=".restore"
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return manifest

    @staticmethod
    def _manifest_path(path: Path) -> Path:
        return path.with_name(path.name + ".manifest.json")

    # -- helpers ------------------------------------------------------------

    @staticmethod
    def _tokens(text: str) -> set:
        return {
            token
            for token in _TOKEN_RE.findall((text or "").lower())
            if token not in _STOPWORDS and len(token) > 1
        }

    @staticmethod
    def _top_terms(text: str, *, limit: int = 5) -> List[str]:
        counts: Dict[str, int] = {}
        for token in _TOKEN_RE.findall((text or "").lower()):
            if token in _STOPWORDS or len(token) < 4:
                continue
            counts[token] = counts.get(token, 0) + 1
        ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        return [token for token, _ in ranked[:limit]]


def build_nico_memory(
    config: Any,
    *,
    user_id: Optional[str] = None,
    projects: Sequence[str] = (),
) -> NicoMemory:
    """Construct a :class:`NicoMemory` from the configured fact store.

    ``user_id`` defaults to ``nico.user_id`` from the config, so every entry
    point (CLI, server, agents) reads and writes the same personal scope.
    """
    memory = getattr(config, "memory", None)
    nico = getattr(config, "nico", None)
    resolved_user = (user_id or getattr(nico, "user_id", "") or "local-user").strip()
    store = create_fact_store(
        getattr(memory, "backend", "local") or "local",
        path=getattr(memory, "facts_path", None) or None,
        max_facts=int(getattr(memory, "max_facts", 1000) or 1000),
    )
    return NicoMemory(
        store,
        user_id=resolved_user,
        projects=projects,
        privacy_enabled=bool(getattr(nico, "memory_privacy_enabled", True)),
    )


__all__ = [
    "EXPORT_VERSION",
    "KIND_FACT",
    "KIND_PREFERENCE",
    "KIND_PROJECT",
    "KIND_SUMMARY",
    "MemoryEntry",
    "MemoryNotFoundError",
    "NicoMemory",
    "VALID_KINDS",
    "build_nico_memory",
]
