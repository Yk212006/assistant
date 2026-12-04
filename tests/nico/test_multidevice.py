"""Multi-device tests: one central server, many authorized clients.

These cover shared conversations, simultaneous clients, message ordering,
duplicate-request prevention, reconnect catch-up, queued client messages,
server restart recovery, device-session isolation, revoked and expired device
tokens, background-task continuity and run-once task execution, plus the
WebSocket event replay a reconnecting client uses. Everything runs in process
against a temporary database, so a real phone or a second laptop is not needed
(and real-device verification is reported separately as not performed).
"""

from __future__ import annotations

import threading

import pytest

from openjarvis.nico.client_sync import (
    MODE_CENTRAL,
    MODE_LOCAL_FALLBACK,
    CentralClient,
    Outbox,
    TransportUnavailable,
)
from openjarvis.nico.remote import DeviceRegistry
from openjarvis.server.multidevice import (
    TASK_COMPLETED,
    TASK_PENDING,
    ConversationStore,
    MultiDeviceState,
)

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from openjarvis.server.auth_middleware import AuthMiddleware  # noqa: E402
from openjarvis.server.multidevice_routes import (  # noqa: E402
    create_multidevice_router,
)

API_KEY = "oj_sk_multi_device_test"


def _app(state, *, api_key="", device_registry=None):
    app = fastapi.FastAPI()
    app.state.api_key = api_key
    app.state.device_registry = device_registry
    app.include_router(create_multidevice_router(state))
    if api_key:
        app.add_middleware(
            AuthMiddleware,
            api_key=api_key,
            device_verifier=getattr(device_registry, "verify", None),
        )
    return app


def _headers(token=""):
    return {"Authorization": f"Bearer {token}"} if token else {}


def _create(client, key, *, token="", title="Shared"):
    return client.post(
        "/v1/conversations",
        json={"client_key": key, "title": title},
        headers=_headers(token),
    )


def _append(client, conversation_id, content, *, token="", **extra):
    body = {"role": "user", "content": content, **extra}
    return client.post(
        f"/v1/conversations/{conversation_id}/messages",
        json=body,
        headers=_headers(token),
    )


def _messages(client, conversation_id, *, token="", since=None):
    params = {} if since is None else {"since": since}
    return client.get(
        f"/v1/conversations/{conversation_id}/messages",
        params=params,
        headers=_headers(token),
    )


@pytest.fixture
def state(tmp_path):
    shared = MultiDeviceState(tmp_path / "shared.db")
    yield shared
    shared.close()


@pytest.fixture
def client(state):
    return TestClient(_app(state))


class TestSharedConversations:
    def test_two_devices_share_one_conversation_history(self, client):
        created = _create(client, "phone-and-laptop")
        assert created.status_code == 201
        conversation_id = created.json()["conversation"]["conversation_id"]

        posted = _append(client, conversation_id, "from the phone")
        assert posted.status_code == 201
        assert posted.json()["message"]["seq"] == 1

        # The second device reads the same conversation, not its own copy.
        seen = _messages(client, conversation_id)
        assert seen.status_code == 200
        assert [m["content"] for m in seen.json()["messages"]] == [
            "from the phone"
        ]

    def test_retried_create_returns_the_same_conversation(self, client):
        first = _create(client, "one-install")
        second = _create(client, "one-install")
        assert first.status_code == 201
        assert second.status_code == 200
        assert second.json()["created"] is False
        assert (
            second.json()["conversation"]["conversation_id"]
            == first.json()["conversation"]["conversation_id"]
        )
        listing = client.get("/v1/conversations").json()["conversations"]
        assert len(listing) == 1

    def test_reconnect_returns_only_missed_messages(self, client):
        conversation_id = _create(client, "reconnect").json()["conversation"][
            "conversation_id"
        ]
        for text in ("one", "two", "three"):
            assert _append(client, conversation_id, text).status_code == 201

        # The client was last at sequence 1, then lost its connection.
        caught_up = _messages(client, conversation_id, since=1)
        body = caught_up.json()
        assert [m["seq"] for m in body["messages"]] == [2, 3]
        assert [m["content"] for m in body["messages"]] == ["two", "three"]
        assert body["latest_seq"] == 3

    def test_message_order_is_the_server_sequence(self, client):
        conversation_id = _create(client, "ordering").json()["conversation"][
            "conversation_id"
        ]
        for text in ("a", "b", "c", "d"):
            _append(client, conversation_id, text)
        body = _messages(client, conversation_id).json()
        sequences = [m["seq"] for m in body["messages"]]
        assert sequences == sorted(sequences)
        assert [m["content"] for m in body["messages"]] == ["a", "b", "c", "d"]

    def test_duplicate_client_message_id_is_acknowledged_not_stored(
        self, client
    ):
        conversation_id = _create(client, "dedupe").json()["conversation"][
            "conversation_id"
        ]
        first = _append(
            client, conversation_id, "only once", client_message_id="msg-1"
        )
        retried = _append(
            client, conversation_id, "only once", client_message_id="msg-1"
        )
        assert first.status_code == 201
        assert retried.status_code == 200
        assert retried.json()["duplicate"] is True
        assert (
            retried.json()["message"]["seq"] == first.json()["message"]["seq"]
        )
        stored = _messages(client, conversation_id).json()["messages"]
        assert len(stored) == 1


class TestConcurrentDevices:
    def test_simultaneous_appends_keep_every_message_once(self, state):
        conversation, _ = state.conversations.ensure_conversation("concurrent")
        conversation_id = conversation.conversation_id
        errors: list = []

        def write(device: str, prefix: str) -> None:
            try:
                for index in range(10):
                    state.conversations.append_message(
                        conversation_id,
                        "user",
                        f"{prefix}-{index}",
                        client_message_id=f"{device}-{index}",
                        device_id=device,
                    )
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)

        threads = [
            threading.Thread(target=write, args=("phone", "p")),
            threading.Thread(target=write, args=("laptop", "l")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert errors == []
        stored = state.conversations.messages(conversation_id, limit=100)
        assert len(stored) == 20
        sequences = [message.seq for message in stored]
        assert sequences == sorted(set(sequences))
        assert len(set(sequences)) == 20
        # Each device's own messages keep the order it sent them in.
        phone = [m.content for m in stored if m.device_id == "phone"]
        laptop = [m.content for m in stored if m.device_id == "laptop"]
        assert phone == [f"p-{index}" for index in range(10)]
        assert laptop == [f"l-{index}" for index in range(10)]

    def test_two_conversations_stay_isolated_under_concurrent_use(self, state):
        first, _ = state.conversations.ensure_conversation("conversation-a")
        second, _ = state.conversations.ensure_conversation("conversation-b")
        errors: list = []

        def write(conversation_id: str, prefix: str) -> None:
            try:
                for index in range(10):
                    state.conversations.append_message(
                        conversation_id, "user", f"{prefix}-{index}"
                    )
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)

        threads = [
            threading.Thread(
                target=write, args=(first.conversation_id, "a")
            ),
            threading.Thread(
                target=write, args=(second.conversation_id, "b")
            ),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert errors == []
        a = state.conversations.messages(first.conversation_id, limit=100)
        b = state.conversations.messages(second.conversation_id, limit=100)
        assert [m.content for m in a] == [f"a-{index}" for index in range(10)]
        assert [m.content for m in b] == [f"b-{index}" for index in range(10)]


class TestBackgroundTasks:
    def test_duplicate_submission_runs_the_task_once(self, tmp_path):
        executions: list = []
        guard = threading.Lock()

        def execute(kind, payload):
            with guard:
                executions.append(kind)
            return {"ok": True}

        shared = MultiDeviceState(tmp_path / "tasks.db", execute=execute)
        try:
            first, created_first = shared.runner.submit(
                "digest", idempotency_key="digest-1"
            )
            retried, created_retried = shared.runner.submit(
                "digest", idempotency_key="digest-1"
            )
            assert created_first is True
            assert created_retried is False
            assert retried.task_id == first.task_id
            finished = shared.runner.wait(first.task_id, timeout=10)
            assert finished.status == TASK_COMPLETED
            assert executions == ["digest"]
        finally:
            shared.close()

    def test_task_continues_after_the_client_disconnects(self, tmp_path):
        gate = threading.Event()
        started = threading.Event()

        def execute(kind, payload):
            started.set()
            assert gate.wait(timeout=10) is True
            return {"kind": kind, "completed": True}

        shared = MultiDeviceState(tmp_path / "continuity.db", execute=execute)
        try:
            client = TestClient(_app(shared))
            accepted = client.post(
                "/v1/tasks", json={"kind": "summary", "idempotency_key": "t-1"}
            )
            assert accepted.status_code == 202
            task_id = accepted.json()["task"]["task_id"]

            # The request has returned; the work is still running on the
            # server, exactly as when a client closes its laptop.
            assert started.wait(timeout=10) is True
            while_running = client.get(f"/v1/tasks/{task_id}")
            assert while_running.json()["task"]["status"] == "running"

            gate.set()
            finished = shared.runner.wait(task_id, timeout=10)
            assert finished.status == TASK_COMPLETED
            inspected = client.get(f"/v1/tasks/{task_id}").json()["task"]
            assert inspected["result"] == {
                "kind": "summary",
                "completed": True,
            }
        finally:
            gate.set()
            shared.close()

    def test_simultaneous_requests_create_one_task(self, tmp_path):
        executions: list = []
        guard = threading.Lock()

        def execute(kind, payload):
            with guard:
                executions.append(kind)
            return {}

        shared = MultiDeviceState(tmp_path / "duplicate.db", execute=execute)
        try:
            results: list = []

            def submit(device: str) -> None:
                task, created = shared.runner.submit(
                    "digest", idempotency_key="same-work", device_id=device
                )
                results.append((task.task_id, created))

            threads = [
                threading.Thread(target=submit, args=("phone",)),
                threading.Thread(target=submit, args=("laptop",)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

            assert len(results) == 2
            assert len({task_id for task_id, _ in results}) == 1
            assert sum(1 for _, created in results if created) == 1
            shared.runner.wait(results[0][0], timeout=10)
            assert executions == ["digest"]
        finally:
            shared.close()

    def test_restart_preserves_conversations_and_tasks(self, tmp_path):
        path = tmp_path / "restart.db"
        first = MultiDeviceState(path)
        try:
            conversation, _ = first.conversations.ensure_conversation("restart")
            first.conversations.append_message(
                conversation.conversation_id, "user", "before the restart"
            )
            task, created = first.tasks.submit(
                "digest", idempotency_key="restart-task"
            )
            assert created is True
        finally:
            first.close()

        second = MultiDeviceState(path, execute=lambda kind, payload: {})
        try:
            stored = second.conversations.get(conversation.conversation_id)
            assert stored.last_seq == 1
            assert second.tasks.get(task.task_id).status == TASK_PENDING
            # A task that never started before the restart is safe to start.
            same, created_again = second.runner.submit(
                "digest", idempotency_key="restart-task"
            )
            assert created_again is False
            assert same.task_id == task.task_id
            recovered = second.runner.wait(task.task_id, timeout=10)
            assert recovered.status == TASK_COMPLETED
        finally:
            second.close()

    def test_unknown_task_is_reported_as_missing(self, client):
        missing = client.get("/v1/tasks/does-not-exist")
        assert missing.status_code == 404

    def test_submission_without_an_idempotency_key_is_refused(self, client):
        refused = client.post("/v1/tasks", json={"kind": "digest"})
        assert refused.status_code == 400
        assert "idempotency key" in refused.json()["detail"]


class TestDeviceSessions:
    def test_device_token_reaches_protected_routes_and_is_recorded(
        self, tmp_path, state
    ):
        registry = DeviceRegistry(db_path=tmp_path / "devices.db")
        phone = registry.issue("phone")
        laptop = registry.issue("laptop")
        client = TestClient(
            _app(state, api_key=API_KEY, device_registry=registry)
        )

        assert _create(client, "shared").status_code == 401
        created = _create(client, "shared", token=phone["token"])
        assert created.status_code == 201
        conversation_id = created.json()["conversation"]["conversation_id"]

        posted = _append(
            client, conversation_id, "from the phone", token=phone["token"]
        )
        assert posted.status_code == 201
        assert posted.json()["message"]["device_id"] == phone["id"]

        # A different authorized device shares the same conversation.
        seen = _messages(client, conversation_id, token=laptop["token"])
        assert seen.status_code == 200
        assert [m["content"] for m in seen.json()["messages"]] == [
            "from the phone"
        ]

    def test_revoked_device_cannot_continue(self, tmp_path, state):
        registry = DeviceRegistry(db_path=tmp_path / "devices.db")
        phone = registry.issue("phone")
        laptop = registry.issue("laptop")
        client = TestClient(
            _app(state, api_key=API_KEY, device_registry=registry)
        )
        conversation_id = _create(
            client, "revocation", token=phone["token"]
        ).json()["conversation"]["conversation_id"]

        assert registry.revoke(laptop["id"]) is True

        refused = _messages(client, conversation_id, token=laptop["token"])
        assert refused.status_code == 401
        still_working = _append(
            client, conversation_id, "phone still works", token=phone["token"]
        )
        assert still_working.status_code == 201

    def test_expired_device_token_is_refused(self, tmp_path, state):
        now = [1000.0]
        registry = DeviceRegistry(
            db_path=tmp_path / "devices.db",
            clock=lambda: now[0],
            ttl_seconds=60,
        )
        phone = registry.issue("phone")
        client = TestClient(
            _app(state, api_key=API_KEY, device_registry=registry)
        )

        assert _create(client, "expiry", token=phone["token"]).status_code == 201

        now[0] += 120
        assert _create(client, "expiry").status_code == 401
        assert _create(
            client, "expiry", token=phone["token"]
        ).status_code == 401

    def test_api_key_still_works_without_a_device_identity(
        self, tmp_path, state
    ):
        registry = DeviceRegistry(db_path=tmp_path / "devices.db")
        registry.issue("phone")
        client = TestClient(
            _app(state, api_key=API_KEY, device_registry=registry)
        )

        created = _create(client, "owner", token=API_KEY)
        assert created.status_code == 201
        conversation_id = created.json()["conversation"]["conversation_id"]
        posted = _append(client, conversation_id, "owner", token=API_KEY)
        assert posted.status_code == 201
        assert posted.json()["message"]["device_id"] == ""
        assert _messages(client, conversation_id).status_code == 401

    def test_keyless_server_stays_open_as_before(self, state):
        registry = DeviceRegistry(db_path=state.db_path.parent / "devices.db")
        client = TestClient(_app(state, device_registry=registry))
        assert _create(client, "keyless").status_code == 201


class TestClientSync:
    def test_offline_message_is_queued_and_reported_as_local_fallback(
        self, tmp_path
    ):
        outbox = Outbox(tmp_path / "outbox.db")
        try:

            def transport(message):
                raise TransportUnavailable("central server unreachable")

            client = CentralClient(outbox, transport)
            assert client.mode == MODE_LOCAL_FALLBACK
            result = client.send_message("conversation", "queued while away")
            assert result["delivered"] is False
            assert result["queued"] is True
            assert result["mode"] == MODE_LOCAL_FALLBACK
            assert client.mode == MODE_LOCAL_FALLBACK
            assert outbox.count() == 1
        finally:
            outbox.close()

    def test_reconnect_replays_in_order_without_duplicates(self, tmp_path):
        outbox = Outbox(tmp_path / "outbox.db")
        server = ConversationStore(tmp_path / "server.db")
        conversation, _ = server.ensure_conversation("sync")
        online = [False]
        sent: list = []

        def transport(message):
            if not online[0]:
                raise TransportUnavailable("central server unreachable")
            sent.append(message.content)
            server.append_message(
                conversation.conversation_id,
                "user",
                message.content,
                client_message_id=message.client_message_id,
            )

        client = CentralClient(outbox, transport)
        try:
            for text in ("first", "second", "third"):
                outcome = client.send_message(
                    conversation.conversation_id, text
                )
                assert outcome["delivered"] is False
            assert outbox.count() == 3
            assert client.mode == MODE_LOCAL_FALLBACK

            online[0] = True
            synced = client.sync()
            assert synced["delivered"] == 3
            assert synced["remaining"] == 0
            assert synced["mode"] == MODE_CENTRAL
            assert client.mode == MODE_CENTRAL
            assert sent == ["first", "second", "third"]

            stored = server.messages(conversation.conversation_id, limit=10)
            assert [m.content for m in stored] == [
                "first",
                "second",
                "third",
            ]
            assert [m.seq for m in stored] == [1, 2, 3]
        finally:
            outbox.close()
            server.close()

    def test_replay_stops_at_the_first_failure(self, tmp_path):
        outbox = Outbox(tmp_path / "outbox.db")
        server = ConversationStore(tmp_path / "server.db")
        conversation, _ = server.ensure_conversation("partial")
        delivered: list = []
        online = [False]
        failures = [0]

        def transport(message):
            if not online[0] or failures[0]:
                if failures[0]:
                    failures[0] -= 1
                raise TransportUnavailable("connection dropped again")
            delivered.append(message.content)
            server.append_message(
                conversation.conversation_id,
                "user",
                message.content,
                client_message_id=message.client_message_id,
            )

        client = CentralClient(outbox, transport)
        try:
            for text in ("one", "two", "three"):
                client.send_message(conversation.conversation_id, text)

            # The server is back, but the next acknowledgement is still lost.
            online[0] = True
            failures[0] = 1
            first = client.sync()
            assert first["delivered"] == 0
            assert first["remaining"] == 3
            assert client.mode == MODE_LOCAL_FALLBACK

            second = client.sync()
            assert second["delivered"] == 3
            assert second["remaining"] == 0
            assert delivered == ["one", "two", "three"]
            assert [
                m.content
                for m in server.messages(conversation.conversation_id, limit=10)
            ] == ["one", "two", "three"]
        finally:
            outbox.close()
            server.close()

    def test_retry_after_a_lost_ack_is_not_duplicated_on_the_server(
        self, tmp_path
    ):
        outbox = Outbox(tmp_path / "outbox.db")
        server = ConversationStore(tmp_path / "server.db")
        conversation, _ = server.ensure_conversation("lost-ack")

        def lossy(message):
            # The server stored the message, but its acknowledgement was lost.
            server.append_message(
                conversation.conversation_id,
                "user",
                message.content,
                client_message_id=message.client_message_id,
            )
            raise TransportUnavailable("acknowledgement lost")

        client = CentralClient(outbox, lossy)
        try:
            outcome = client.send_message(conversation.conversation_id, "once")
            assert outcome["delivered"] is False
            assert outbox.count() == 1

            def healthy(message):
                server.append_message(
                    conversation.conversation_id,
                    "user",
                    message.content,
                    client_message_id=message.client_message_id,
                )

            recovered = CentralClient(outbox, healthy)
            replayed = recovered.sync()
            assert replayed["delivered"] == 1
            stored = server.messages(conversation.conversation_id, limit=10)
            assert [m.content for m in stored] == ["once"]
        finally:
            outbox.close()
            server.close()


class TestServerWiring:
    """The real factory must mount the shared state and device credentials."""

    @staticmethod
    def _config():
        from openjarvis.core.config import JarvisConfig

        config = JarvisConfig()
        config.analytics.enabled = False
        config.traces.enabled = False
        config.security.enabled = False
        return config

    def test_factory_exposes_shared_state_with_device_tokens(
        self, tmp_path, state
    ):
        from unittest.mock import MagicMock

        from openjarvis.server.app import create_app

        engine = MagicMock()
        engine.engine_id = "mock"
        engine.health.return_value = True
        engine.list_models.return_value = ["test-model"]
        registry = DeviceRegistry(db_path=tmp_path / "devices.db")
        phone = registry.issue("phone")

        app = create_app(
            engine,
            "test-model",
            config=self._config(),
            api_key=API_KEY,
            device_registry=registry,
            multi_device=state,
        )
        client = TestClient(app)

        assert _create(client, "wired").status_code == 401
        created = _create(client, "wired", token=phone["token"])
        assert created.status_code == 201
        conversation_id = created.json()["conversation"]["conversation_id"]
        assert _append(
            client, conversation_id, "wired", token=phone["token"]
        ).status_code == 201
        listed = client.get(
            "/v1/conversations", headers=_headers(phone["token"])
        )
        assert listed.status_code == 200
        assert len(listed.json()["conversations"]) == 1

    def test_factory_without_shared_state_keeps_its_old_surface(self):
        from unittest.mock import MagicMock

        from openjarvis.server.app import create_app

        engine = MagicMock()
        engine.engine_id = "mock"
        engine.health.return_value = True
        engine.list_models.return_value = ["test-model"]
        client = TestClient(
            create_app(engine, "test-model", config=self._config())
        )

        # No shared state was supplied, so the routes are not mounted at all.
        assert client.get("/v1/conversations").status_code == 404


class TestEventReplay:
    def test_reconnect_replays_missed_events_in_order(self):
        from openjarvis.core.events import EventBus, EventType
        from openjarvis.server.ws_bridge import create_ws_router

        bus = EventBus()
        app = fastapi.FastAPI()
        app.state.api_key = ""
        app.include_router(create_ws_router(bus))
        client = TestClient(app)

        for label in ("one", "two", "three"):
            bus.publish(EventType.AGENT_TICK_START, {"agent_id": label})

        # The client dropped after the first event it received.
        with client.websocket_connect("/v1/agents/events?since=1") as websocket:
            first = websocket.receive_json()
            second = websocket.receive_json()

        assert [first["data"]["agent_id"], second["data"]["agent_id"]] == [
            "two",
            "three",
        ]
        assert second["seq"] > first["seq"]

    def test_replay_respects_the_agent_filter(self):
        from openjarvis.core.events import EventBus, EventType
        from openjarvis.server.ws_bridge import create_ws_router

        bus = EventBus()
        app = fastapi.FastAPI()
        app.state.api_key = ""
        app.include_router(create_ws_router(bus))
        client = TestClient(app)

        bus.publish(EventType.AGENT_TICK_START, {"agent_id": "agent-A"})
        bus.publish(EventType.AGENT_TICK_START, {"agent_id": "agent-B"})
        bus.publish(EventType.AGENT_TICK_START, {"agent_id": "agent-A"})

        with client.websocket_connect(
            "/v1/agents/events?since=0&agent_id=agent-A"
        ) as websocket:
            first = websocket.receive_json()
            second = websocket.receive_json()

        assert first["data"]["agent_id"] == "agent-A"
        assert second["data"]["agent_id"] == "agent-A"


# ---------------------------------------------------------------------------
# Audit Fix 3 integration: normal chat against the shared conversation store
# ---------------------------------------------------------------------------


class _FakeEngine:
    """A deterministic engine: it counts generations and streams its reply."""

    def __init__(self, reply: str = "four") -> None:
        self.reply = reply
        self.calls = 0
        self.fail = False

    def generate(
        self, messages, model=None, temperature=None, max_tokens=None, **kwargs
    ):
        self.calls += 1
        if self.fail:
            raise RuntimeError("engine is down")
        return {
            "content": self.reply,
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
            },
            "finish_reason": "stop",
        }

    async def stream(
        self, messages, model=None, temperature=None, max_tokens=None, **kwargs
    ):
        self.calls += 1
        for token in self.reply:
            yield token


def _chat_app(state, engine=None):
    """The chat endpoint over one shared conversation store."""
    from openjarvis.server import routes as chat_routes

    app = fastapi.FastAPI()
    app.state.engine = engine or _FakeEngine()
    app.state.multi_device = state
    app.include_router(chat_routes.router)
    return app


def _chat_body(**extra):
    body = {
        "model": "fake-model",
        "messages": [{"role": "user", "content": "What is 2+2?"}],
    }
    body.update(extra)
    return body


class TestChatUsesSharedConversation:
    """A normal chat request writes to the one shared conversation."""

    def test_chat_stores_the_exchange_once_with_server_sequence(self, state):
        client = TestClient(_chat_app(state, _FakeEngine("four")))

        response = client.post(
            "/v1/chat/completions",
            json=_chat_body(
                conversation_key="desktop-chat", client_message_id="turn-1"
            ),
        )

        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "four"
        conversations = state.conversations.list_conversations()
        assert len(conversations) == 1
        messages = state.conversations.messages(
            conversations[0].conversation_id
        )
        assert [message.role for message in messages] == ["user", "assistant"]
        assert [message.content for message in messages] == [
            "What is 2+2?",
            "four",
        ]
        assert [message.seq for message in messages] == [1, 2]

    def test_second_device_continues_the_same_conversation(self, state):
        client = TestClient(_chat_app(state, _FakeEngine("four")))
        first = client.post(
            "/v1/chat/completions",
            json=_chat_body(
                conversation_key="desktop-chat", client_message_id="turn-1"
            ),
        )
        assert first.status_code == 200
        conversation_id = state.conversations.list_conversations()[
            0
        ].conversation_id

        second = client.post(
            "/v1/chat/completions",
            json={
                "model": "fake-model",
                "messages": [{"role": "user", "content": "And 3+3?"}],
                "conversation_id": conversation_id,
                "client_message_id": "turn-2",
            },
        )

        assert second.status_code == 200
        messages = state.conversations.messages(conversation_id)
        assert [message.content for message in messages] == [
            "What is 2+2?",
            "four",
            "And 3+3?",
            "four",
        ]
        assert state.conversations.latest_seq(conversation_id) == 4
        # The other device's catch-up read is the same server order.
        missed = state.conversations.messages(conversation_id, since=2)
        assert [message.content for message in missed] == ["And 3+3?", "four"]

    def test_duplicate_submission_returns_the_recorded_reply(self, state):
        engine = _FakeEngine("four")
        client = TestClient(_chat_app(state, engine))
        body = _chat_body(
            conversation_key="desktop-chat", client_message_id="turn-1"
        )

        first = client.post("/v1/chat/completions", json=body)
        second = client.post("/v1/chat/completions", json=body)

        assert first.status_code == 200
        assert second.status_code == 200
        assert second.headers.get("x-openjarvis-replay") == "1"
        assert second.json() == first.json()
        assert engine.calls == 1
        conversation_id = state.conversations.list_conversations()[
            0
        ].conversation_id
        assert len(state.conversations.messages(conversation_id)) == 2

    def test_plain_openai_request_stores_nothing(self, state):
        client = TestClient(_chat_app(state, _FakeEngine("four")))

        response = client.post("/v1/chat/completions", json=_chat_body())

        assert response.status_code == 200
        assert state.conversations.list_conversations() == []

    def test_generation_failure_releases_the_claim(self, state):
        engine = _FakeEngine("four")
        client = TestClient(_chat_app(state, engine))
        body = _chat_body(
            conversation_key="desktop-chat", client_message_id="turn-1"
        )

        engine.fail = True
        with pytest.raises(RuntimeError):
            client.post("/v1/chat/completions", json=body)

        # The claim was released, so the retry generates immediately
        # instead of waiting for the reservation to go stale.
        engine.fail = False
        retried = client.post("/v1/chat/completions", json=body)
        assert retried.status_code == 200
        assert retried.json()["choices"][0]["message"]["content"] == "four"

    def test_streaming_chat_is_recorded_and_replayed(self, state):
        engine = _FakeEngine("hello")
        client = TestClient(_chat_app(state, engine))
        body = _chat_body(
            conversation_key="desktop-chat",
            client_message_id="turn-1",
            stream=True,
        )

        with client.stream(
            "POST", "/v1/chat/completions", json=body
        ) as response:
            assert response.status_code == 200
            streamed = "".join(response.iter_text())
        assert "data: [DONE]" in streamed

        conversation_id = state.conversations.list_conversations()[
            0
        ].conversation_id
        messages = state.conversations.messages(conversation_id)
        assert [message.role for message in messages] == ["user", "assistant"]
        # The tokens were streamed one by one; the conversation stores the
        # reply they formed, once.
        assert messages[1].content == "hello"

        with client.stream(
            "POST", "/v1/chat/completions", json=body
        ) as replayed:
            assert replayed.headers.get("x-openjarvis-replay") == "1"
            text = "".join(replayed.iter_text())
        assert "hello" in text
        assert engine.calls == 1


class TestSharedReplyReservation:
    """One generation slot per request id, even from two threads."""

    def test_local_id_falls_back_to_the_server_key(self, state):
        # The desktop sends its own local conversation id and the key that
        # names the server-side conversation; the server's id is its own, so
        # the key is what keeps both turns in one conversation.
        client = TestClient(_chat_app(state, _FakeEngine("four")))
        for turn in ("turn-1", "turn-2"):
            response = client.post(
                "/v1/chat/completions",
                json=_chat_body(
                    conversation_id="local-123",
                    conversation_key="local-123",
                    client_message_id=turn,
                ),
            )
            assert response.status_code == 200

        conversations = state.conversations.list_conversations()
        assert len(conversations) == 1
        messages = state.conversations.messages(
            conversations[0].conversation_id
        )
        assert [message.role for message in messages] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]

    def test_two_threads_reserve_one_slot(self, state):
        from openjarvis.server.multidevice import REPLY_NEW, REPLY_PENDING

        conversation, _ = state.conversations.ensure_conversation("desktop")
        results: list = []
        barrier = threading.Barrier(2)

        def reserve():
            barrier.wait(5)
            results.append(
                state.conversations.reserve_reply(
                    conversation.conversation_id, "turn-1"
                )[0]
            )

        threads = [threading.Thread(target=reserve) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)

        assert sorted(results) == sorted([REPLY_NEW, REPLY_PENDING])

    def test_stale_claim_is_taken_over_by_a_retry(self, tmp_path):
        from openjarvis.server.multidevice import (
            REPLY_COMPLETED,
            REPLY_NEW,
            REPLY_PENDING,
            REPLY_STALE_SECONDS,
        )

        now = [1000.0]
        store = ConversationStore(tmp_path / "stale.db", clock=lambda: now[0])
        try:
            conversation, _ = store.ensure_conversation("desktop")
            ident = conversation.conversation_id
            assert store.reserve_reply(ident, "turn-1")[0] == REPLY_NEW
            assert store.reserve_reply(ident, "turn-1")[0] == REPLY_PENDING

            now[0] += REPLY_STALE_SECONDS + 1
            assert store.reserve_reply(ident, "turn-1")[0] == REPLY_NEW

            store.complete_reply(ident, "turn-1", {"content": "four"})
            assert store.reserve_reply(ident, "turn-1") == (
                REPLY_COMPLETED,
                {"content": "four"},
            )
        finally:
            store.close()


class TestConfigurationPaths:
    """Persistent state lives under NICO's configured directory."""

    def test_defaults_are_not_created_in_the_working_directory(
        self, monkeypatch, tmp_path
    ):
        from openjarvis.core.paths import get_config_dir
        from openjarvis.nico.client_sync import Outbox

        monkeypatch.chdir(tmp_path)
        store = ConversationStore()
        outbox = Outbox()
        try:
            assert store.db_path == get_config_dir() / "nico_shared.db"
            assert outbox.db_path == get_config_dir() / "nico_outbox.db"
            assert store.db_path.is_file()
            assert outbox.db_path.is_file()
            assert store.db_path.parent != tmp_path
        finally:
            store.close()
            outbox.close()

    def test_relative_db_file_resolves_under_the_config_dir(self):
        from openjarvis.core.paths import get_config_dir

        class _Nico:
            multi_device = True
            multi_device_db_file = "nested/shared.db"

        class _Config:
            nico = _Nico()

        shared = MultiDeviceState.for_config(_Config())
        try:
            assert shared.db_path.is_absolute()
            assert shared.db_path == get_config_dir() / "nested" / "shared.db"
            assert shared.db_path.parent.is_dir()
        finally:
            shared.close()


class TestReplayGap:
    """A client is told when the retained event history cannot cover it."""

    def _app(self):
        from openjarvis.core.events import EventBus
        from openjarvis.server.ws_bridge import create_ws_router

        bus = EventBus()
        app = fastapi.FastAPI()
        app.state.api_key = ""
        app.include_router(create_ws_router(bus))
        return app, bus

    def test_replay_before_the_retained_history_reports_a_gap(self):
        from openjarvis.core.events import EventType

        app, bus = self._app()
        client = TestClient(app)
        for index in range(300):
            bus.publish(EventType.AGENT_TICK_START, {"agent_id": f"a{index}"})

        with client.websocket_connect("/v1/agents/events?since=0") as websocket:
            first = websocket.receive_json()

        # The replay cannot start at 0 any more, and says so instead of
        # silently returning an incomplete history.
        assert first["type"] == "replay_gap"
        assert first["data"]["requested_since"] == 0
        assert first["data"]["oldest_available"] > 0

    def test_current_catch_up_needs_no_gap_marker(self):
        from openjarvis.core.events import EventType

        app, bus = self._app()
        client = TestClient(app)
        bus.publish(EventType.AGENT_TICK_START, {"agent_id": "one"})
        bus.publish(EventType.AGENT_TICK_START, {"agent_id": "two"})

        with client.websocket_connect("/v1/agents/events?since=1") as websocket:
            first = websocket.receive_json()

        assert first["type"] == "agent_tick_start"
        assert first["data"]["agent_id"] == "two"


class TestEventStreamDeviceTokens:
    """A device token opens the event stream, and revocation closes it."""

    def _app(self, registry):
        from openjarvis.core.events import EventBus
        from openjarvis.server.ws_bridge import create_ws_router

        bus = EventBus()
        app = fastapi.FastAPI()
        app.state.api_key = API_KEY
        app.state.device_registry = registry
        app.include_router(create_ws_router(bus))
        return app, bus

    def test_revoked_device_is_dropped_from_an_open_stream(self, tmp_path):
        from starlette.websockets import WebSocketDisconnect

        from openjarvis.core.events import EventType

        registry = DeviceRegistry(db_path=tmp_path / "ws-devices.db")
        phone = registry.issue("phone")
        app, bus = self._app(registry)
        client = TestClient(app)

        with client.websocket_connect(
            "/v1/agents/events",
            headers={"Authorization": f"Bearer {phone['token']}"},
        ) as websocket:
            bus.publish(EventType.AGENT_TICK_START, {"agent_id": "agent-A"})
            assert websocket.receive_json()["data"]["agent_id"] == "agent-A"

            assert registry.revoke(phone["id"]) is True
            bus.publish(EventType.AGENT_TICK_START, {"agent_id": "agent-A"})
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_json()

    def test_unknown_device_token_is_refused(self, tmp_path):
        from starlette.websockets import WebSocketDisconnect

        registry = DeviceRegistry(db_path=tmp_path / "ws-devices.db")
        app, _bus = self._app(registry)
        client = TestClient(app)

        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/v1/agents/events",
                headers={"Authorization": "Bearer ojd_not_a_real_token"},
            ) as websocket:
                websocket.receive_json()


class TestRestartResume:
    """A task accepted before a restart is started, not left waiting."""

    def test_pending_task_is_resumed_after_a_restart(self, tmp_path):
        path = tmp_path / "resume.db"
        first = MultiDeviceState(path)
        try:
            task, created = first.tasks.submit(
                "digest", idempotency_key="resume-1"
            )
            assert created is True
            assert task.status == TASK_PENDING
        finally:
            first.close()

        executed: list = []

        def execute(kind, payload):
            executed.append(kind)
            return {"kind": kind}

        second = MultiDeviceState(path, execute=execute)
        try:
            assert second.runner.resume_pending() == 1
            resumed = second.runner.wait(task.task_id, timeout=10)
            assert resumed.status == TASK_COMPLETED
            assert executed == ["digest"]
        finally:
            second.close()


class TestClientSyncOrdering:
    """A stalled message stops replay instead of being overtaken."""

    def test_a_stalled_message_stops_replay_instead_of_reordering(
        self, tmp_path
    ):
        outbox = Outbox(tmp_path / "stalled.db")
        delivered: list = []
        online = [False]

        def transport(message):
            if not online[0]:
                raise TransportUnavailable("central server unreachable")
            delivered.append(message.content)
            return {"ok": True}

        client = CentralClient(outbox, transport, max_attempts=2)
        try:
            client.send_message("conversation", "first")
            client.sync()  # first attempt
            client.sync()  # second, last attempt
            client.send_message("conversation", "second")

            online[0] = True
            result = client.sync()

            # The second message must not overtake the one that stalled.
            assert result["delivered"] == 0
            assert delivered == []
            assert result["remaining"] == 2
            assert result["mode"] == MODE_LOCAL_FALLBACK
            assert "attempts" in result["error"]
        finally:
            outbox.close()
