"""Register daemon state only after Uvicorn has opened its listening socket."""

from __future__ import annotations

import os
import socket
import threading
from typing import Any

import uvicorn

from openjarvis.cli.daemon_cmd import clear_server_state, record_server_state


class DaemonServer(uvicorn.Server):
    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if not self.started:
            return
        listener = next(
            sock for server in self.servers for sock in (server.sockets or [])
        )
        host, port = listener.getsockname()[:2]
        try:
            record_server_state(os.getpid(), host, port)
        except Exception:
            # A second supervised server must not take over an existing live
            # daemon's entry. Close this listener and its application cleanly.
            await self.shutdown(sockets=sockets)
            raise


def build_server_config(
    app: Any,
    *,
    host: str,
    port: int,
    log_level: str = "info",
    disable_default_logging: bool = False,
    tls: Any = None,
) -> uvicorn.Config:
    """Return the Uvicorn config for ``jarvis serve``.

    ``tls`` is an ``ssl.SSLContext`` (built by ``nico/tls.py``) and is handed
    to Uvicorn through ``ssl_context_factory`` so the listener speaks HTTPS
    with the context's own TLS floor instead of Uvicorn's default one.
    """
    options: dict[str, Any] = {"log_level": log_level}
    if disable_default_logging:
        options["log_config"] = None
    if tls is not None:
        context = tls
        options["ssl_context_factory"] = (
            lambda _config, _default_factory: context
        )
    return uvicorn.Config(app, host=host, port=port, **options)


def run_server(
    app: Any,
    *,
    host: str,
    port: int,
    log_level: str = "info",
    disable_default_logging: bool = False,
    tls: Any = None,
    monitor: Any = None,
) -> None:
    """Serve *app*, optionally leaving logging to the caller's handlers.

    ``disable_default_logging`` passes ``log_config=None`` so Uvicorn does not
    install its own stderr handlers; ``serve --log-file`` has already attached
    a rotating handler to the ``uvicorn`` loggers. ``tls`` turns the listener
    into HTTPS; ``None`` keeps plain HTTP, which ``serve`` only allows on a
    loopback bind.

    ``monitor`` is an optional object with ``run(stop_event, request_shutdown)``
    and a ``triggered`` flag. It is started beside the listener and stopped
    with an event (never a sleep), so a tailnet address change can ask Uvicorn
    to shut down and let a supervisor rebind.
    """
    server = DaemonServer(
        build_server_config(
            app,
            host=host,
            port=port,
            log_level=log_level,
            disable_default_logging=disable_default_logging,
            tls=tls,
        )
    )
    stop_watch = threading.Event()
    watch_thread = None
    if monitor is not None:
        watch_thread = threading.Thread(
            target=monitor.run,
            args=(stop_watch, lambda: setattr(server, "should_exit", True)),
            name="nico-tailnet-watch",
            daemon=True,
        )
        watch_thread.start()
    try:
        server.run()
    finally:
        stop_watch.set()
        if watch_thread is not None:
            watch_thread.join(timeout=10)
        # Includes startup failure: remove a parent-created pending entry, but
        # never an entry belonging to a different server process.
        clear_server_state(os.getpid())
