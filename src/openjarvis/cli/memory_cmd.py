"""``jarvis memory`` — memory management subcommands."""

from __future__ import annotations

import json
import time
from pathlib import Path

import click
from rich.console import Console
from rich.markup import escape
from rich.progress import track
from rich.table import Table

from openjarvis.core.config import load_config
from openjarvis.core.registry import MemoryRegistry
from openjarvis.tools.storage.chunking import ChunkConfig
from openjarvis.tools.storage.ingest import ingest_path


def _json_dumps(payload) -> str:  # noqa: ANN001 - thin JSON wrapper
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _get_backend(backend_key: str | None = None):
    """Instantiate the configured (or overridden) memory backend."""
    config = load_config()
    key = backend_key or config.memory.default_backend

    # Ensure backends are registered
    import openjarvis.tools.storage  # noqa: F401

    if not MemoryRegistry.contains(key):
        raise click.ClickException(
            f"Memory backend '{key}' not found. "
            f"Available: {', '.join(MemoryRegistry.keys())}"
        )

    if key == "sqlite":
        return MemoryRegistry.create(key, db_path=config.memory.db_path)
    return MemoryRegistry.create(key)


@click.group()
def memory() -> None:
    """Manage the memory store."""


@memory.command()
@click.argument("path")
@click.option(
    "--backend",
    "-b",
    default=None,
    help="Override the default memory backend.",
)
@click.option(
    "--chunk-size",
    default=512,
    type=click.IntRange(min=1),
    help="Chunk size in tokens.",
)
@click.option(
    "--chunk-overlap",
    default=64,
    type=click.IntRange(min=0),
    help="Overlap between chunks in tokens.",
)
def index(
    path: str,
    backend: str | None,
    chunk_size: int,
    chunk_overlap: int,
) -> None:
    """Index documents from a file or directory."""
    console = Console(stderr=True)
    target = Path(path)

    if not target.exists():
        console.print(f"[red]Path not found:[/red] {path}")
        raise SystemExit(1)

    t0 = time.time()
    cfg = ChunkConfig(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
    )

    console.print(f"[cyan]Indexing[/cyan] {path} ...")
    chunks = ingest_path(target, config=cfg)

    if not chunks:
        console.print("[yellow]No indexable content found.[/yellow]")
        return

    mem = _get_backend(backend)
    try:
        replace_source = getattr(mem, "replace_source", None)
        if callable(replace_source):
            documents_by_source = {}
            for chunk in chunks:
                documents_by_source.setdefault(chunk.source, []).append(
                    (
                        chunk.content,
                        {
                            "offset": chunk.offset,
                            "index": chunk.index,
                        },
                    )
                )
            for source, documents in track(
                documents_by_source.items(),
                description="Replacing sources...",
                console=console,
            ):
                replace_source(source, documents)
        else:
            for chunk in track(
                chunks,
                description="Storing chunks...",
                console=console,
            ):
                mem.store(
                    chunk.content,
                    source=chunk.source,
                    metadata={
                        "offset": chunk.offset,
                        "index": chunk.index,
                    },
                )
    finally:
        if hasattr(mem, "close"):
            mem.close()

    elapsed = time.time() - t0
    sources = {c.source for c in chunks}
    console.print(
        f"[green]Indexed {len(chunks)} chunks "
        f"from {len(sources)} file(s) "
        f"in {elapsed:.1f}s.[/green]"
    )


@memory.command()
@click.argument("query", nargs=-1, required=True)
@click.option(
    "--top-k",
    "-k",
    default=5,
    type=int,
    help="Number of results to return.",
)
@click.option(
    "--backend",
    "-b",
    default=None,
    help="Override the default memory backend.",
)
def search(
    query: tuple[str, ...],
    top_k: int,
    backend: str | None,
) -> None:
    """Search the memory store."""
    console = Console()
    query_text = " ".join(query)

    mem = _get_backend(backend)
    try:
        results = mem.retrieve(query_text, top_k=top_k)
    finally:
        if hasattr(mem, "close"):
            mem.close()

    if not results:
        console.print("[yellow]No results found.[/yellow]")
        return

    table = Table(title=f"Search: {query_text}")
    table.add_column("#", style="dim", width=3)
    table.add_column("Score", width=8)
    table.add_column("Source", style="cyan")
    table.add_column("Content")

    for i, r in enumerate(results, 1):
        # Truncate content for display
        preview = r.content[:200]
        if len(r.content) > 200:
            preview += "..."
        table.add_row(
            str(i),
            f"{r.score:.4f}",
            r.source or "-",
            preview,
        )

    console.print(table)


def _get_fact_store():
    """Instantiate the automatic-memory fact store from config."""
    from openjarvis.memory.store import create_fact_store

    config = load_config()
    mem = config.memory
    return create_fact_store(
        getattr(mem, "backend", "local"),
        path=getattr(mem, "facts_path", "~/.openjarvis/memory_facts.jsonl"),
        max_facts=getattr(mem, "max_facts", 1000),
    )


@memory.command(name="list")
def list_facts() -> None:
    """List durable facts captured by the automatic memory service."""
    console = Console()

    store = _get_fact_store()
    facts = store.list()
    if not facts:
        console.print("[yellow]No memory facts stored yet.[/yellow]")
        return

    table = Table(title=f"Memory Facts ({len(facts)})")
    table.add_column("#", style="dim", width=4)
    table.add_column("Fact")
    table.add_column("Source", style="cyan")
    table.add_column("Trust")
    any_quarantined = False
    for i, fact in enumerate(facts, 1):
        quarantined = not fact.trusted_for_recall
        any_quarantined = any_quarantined or quarantined
        trust_disp = (
            "[red]⚠ quarantined[/red]"
            if quarantined
            else f"[green]{fact.trust or 'legacy'}[/green]"
        )
        table.add_row(str(i), fact.text, fact.source or "-", trust_disp)
    console.print(table)
    if any_quarantined:
        console.print(
            "[red]⚠ quarantined[/red] facts are retained for audit but excluded "
            "from model recall because they may contain hostile input. Review "
            "one and run [bold]jarvis memory trust <#>[/bold] to allow recall."
        )


@memory.command(name="trust")
@click.argument("index", type=int)
def trust_fact(index: int) -> None:
    """Promote quarantined fact INDEX (as shown by `memory list`) to trusted.

    Only do this after reading the fact: a quarantined fact matched an
    injection pattern, and promoting it puts its text into future prompts.
    """
    console = Console()

    store = _get_fact_store()
    facts = store.list()
    if not 1 <= index <= len(facts):
        console.print(
            f"[red]No fact #{index}.[/red] "
            f"{len(facts)} fact(s) stored — see [bold]jarvis memory list[/bold]."
        )
        raise SystemExit(1)

    fact = facts[index - 1]
    if fact.trusted_for_recall:
        console.print(f"[yellow]Fact #{index} is already recallable.[/yellow]")
        return
    if not store.promote_reviewed(index - 1, fact.text):
        console.print(f"[red]Could not update fact #{index}.[/red]")
        raise SystemExit(1)
    console.print(f"[green]Fact #{index} is now trusted for recall:[/green]")
    console.print(f"  {fact.text}")


@memory.command()
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    default=False,
    help="Skip the confirmation prompt.",
)
def clear(yes: bool) -> None:
    """Remove all durable facts captured by the automatic memory service."""
    console = Console()

    store = _get_fact_store()
    count = store.count()
    if count == 0:
        console.print("[yellow]No memory facts to clear.[/yellow]")
        return

    if not yes:
        if not click.confirm(f"Remove all {count} stored memory fact(s)?"):
            console.print("[dim]Aborted.[/dim]")
            return

    removed = store.clear()
    console.print(f"[green]Cleared {removed} memory fact(s).[/green]")


def _nico_memory():
    """Build the scoped NICO memory view over the configured fact store."""
    from openjarvis.nico.memory import build_nico_memory

    return build_nico_memory(load_config())


@memory.command(name="personal")
@click.option("--kind", "kind", default=None, help="Filter by memory kind.")
def personal(kind: str | None) -> None:
    """List scoped personal memories (facts, preferences, projects, summaries)."""
    console = Console()
    snapshot = _nico_memory()
    entries = snapshot.all(kind=kind)
    if not entries:
        console.print("[yellow]No personal memories stored yet.[/yellow]")
        return
    table = Table(title=f"Personal Memory ({len(entries)})")
    table.add_column("#", style="dim", width=4)
    table.add_column("Kind", style="cyan")
    table.add_column("Scope")
    table.add_column("Memory")
    for index, entry in enumerate(entries, 1):
        table.add_row(str(index), entry.kind, entry.scope or "-", entry.text)
    console.print(table)


@memory.command(name="recall")
@click.argument("query", nargs=-1, required=True)
@click.option("--top-k", "-k", default=5, show_default=True)
@click.option(
    "--lexical-only",
    is_flag=True,
    help="Skip local embeddings and rank on words and recency alone.",
)
def recall(query: tuple[str, ...], top_k: int, lexical_only: bool) -> None:
    """Recall the most relevant personal memories for a query."""
    from openjarvis.nico.embeddings import ReportingScorer, default_semantic_scorer

    console = Console()
    config = load_config()
    scorer = None if lexical_only else default_semantic_scorer(config)
    semantic = ReportingScorer(scorer) if scorer is not None else None
    if semantic is None and not lexical_only:
        console.print(
            "[dim]Lexical recall only: no local embedding model "
            "(set nico.embedding_model or nico.default_model).[/dim]"
        )
    entries = _nico_memory().recall(" ".join(query), top_k=top_k, semantic=semantic)
    if semantic is not None and semantic.error:
        console.print(
            f"[dim]Lexical recall only: local embeddings failed "
            f"({escape(semantic.error)}).[/dim]"
        )
    if not entries:
        console.print("[yellow]Nothing relevant recalled.[/yellow]")
        return
    for entry in entries:
        console.print(f"[{entry.score:.3f}] ({entry.kind}) {entry.text}")


@memory.command(name="export")
@click.argument("path", type=click.Path(dir_okay=False))
def export_memory(path: str) -> None:
    """Export personal memories to a JSON file."""
    target = Path(path).expanduser()
    payload = _nico_memory().export_dict()
    target.write_text(_json_dumps(payload), encoding="utf-8")
    click.echo(f"Exported {len(payload['entries'])} memory entr(ies) to {target}")


@memory.command(name="import")
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
@click.option("--replace", is_flag=True, help="Delete existing memories first.")
def import_memory(path: str, replace: bool) -> None:
    """Import personal memories from a JSON export."""
    payload = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    result = _nico_memory().import_dict(payload, merge=not replace)
    click.echo(
        f"Imported {result['imported']}, duplicates {result['duplicates']}, "
        f"rejected {result['rejected']}"
    )


@memory.command(name="backup")
@click.argument("path", type=click.Path(dir_okay=False))
def backup_memory(path: str) -> None:
    """Back up personal memories with a hash-verified manifest."""
    manifest = _nico_memory().backup(path)
    click.echo(
        f"Backed up {manifest['entries']} entr(ies) ({manifest['bytes']} bytes), "
        f"sha256 {manifest['sha256'][:16]}..."
    )


@memory.command(name="restore")
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
def restore_memory(path: str) -> None:
    """Restore personal memories from a verified backup."""
    try:
        manifest = _nico_memory().restore(path)
    except (ValueError, FileNotFoundError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Restored {manifest.get('entries', 0)} entr(ies) from {path}")


@memory.command()
@click.option(
    "--backend",
    "-b",
    default=None,
    help="Override the default memory backend.",
)
def stats(backend: str | None) -> None:
    """Show memory store statistics."""
    console = Console()

    mem = _get_backend(backend)
    try:
        count = 0
        if hasattr(mem, "count"):
            count = mem.count()

        table = Table(title="Memory Statistics")
        table.add_column("Property", style="cyan")
        table.add_column("Value")
        table.add_row("Backend", mem.backend_id)
        table.add_row("Documents", str(count))

        if hasattr(mem, "_db_path"):
            db_path = Path(mem._db_path)
            if db_path.exists():
                size_kb = db_path.stat().st_size / 1024
                table.add_row(
                    "Database size",
                    f"{size_kb:.1f} KB",
                )
            table.add_row("Database path", str(db_path))

        console.print(table)
    finally:
        if hasattr(mem, "close"):
            mem.close()
