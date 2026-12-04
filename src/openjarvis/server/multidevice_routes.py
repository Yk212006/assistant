"""HTTP surface for multi-device operation against one central server.

Every device uses these routes instead of keeping its own history:

* ``POST /v1/conversations`` creates a conversation once per client key, so a
  retried request returns the existing conversation.
* ``GET /v1/conversations`` and ``GET /v1/conversations/{id}`` show what every
  authorized device shares.
* ``POST /v1/conversations/{id}/messages`` appends a message once per client
  message id, and ``GET .../messages?since=<seq>`` returns what a reconnecting
  device missed, in the server's order.
* ``POST /v1/tasks`` accepts a background task once per idempotency key and runs
  it on the server; ``GET /v1/tasks`` and ``GET /v1/tasks/{id}`` let any
  authorized device inspect progress and the result.

Authentication stays the existing API key (and, when enabled, a device token),
enforced by ``AuthMiddleware`` before these handlers run. The authenticated
device id is recorded on every message and task so an action has an owner.

The request models live at module scope: this module uses postponed
annotations, and FastAPI resolves those names against the module, so a model
defined inside the factory would be unresolvable and every body would fail.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from openjarvis.server.multidevice import (
    ConversationNotFound,
    MultiDeviceError,
    MultiDeviceState,
    TaskNotFound,
)


class CreateConversationRequest(BaseModel):
    """Body of ``POST /v1/conversations``."""

    client_key: str = Field(
        default="",
        description="Idempotency key: a retry returns the same conversation.",
    )
    title: str = ""


class AppendMessageRequest(BaseModel):
    """Body of ``POST /v1/conversations/{id}/messages``."""

    role: str = "user"
    content: str = ""
    message_id: str = ""
    client_message_id: str = Field(
        default="",
        description="Idempotency key: a retry is acknowledged, not stored twice.",
    )


class SubmitTaskRequest(BaseModel):
    """Body of ``POST /v1/tasks``."""

    kind: str
    payload: Optional[Dict[str, Any]] = None
    idempotency_key: str = Field(
        default="",
        description="Required: a retry returns the existing task.",
    )
    priority: Optional[int] = Field(
        default=None,
        ge=0,
        le=5,
        description="NICO priority, 0 (urgent) to 5 (background); defaults to 3.",
    )


def _device_id(request: Request) -> str:
    return str(getattr(request.state, "device_id", "") or "")


def create_multidevice_router(state: MultiDeviceState) -> APIRouter:
    """Create the router bound to this server's shared state."""
    router = APIRouter(tags=["multi-device"])

    @router.post("/v1/conversations")
    def create_conversation(
        body: CreateConversationRequest, request: Request
    ) -> JSONResponse:
        """Create (or return) the conversation for this client key."""
        try:
            conversation, created = state.conversations.ensure_conversation(
                body.client_key,
                title=body.title,
                device_id=_device_id(request),
            )
        except MultiDeviceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(
            {"conversation": conversation.to_dict(), "created": created},
            status_code=201 if created else 200,
        )

    @router.get("/v1/conversations")
    def list_conversations(
        limit: int = Query(default=50, ge=1, le=500),
    ) -> Dict[str, Any]:
        """List shared conversations, most recently active first."""
        return {
            "conversations": [
                item.to_dict()
                for item in state.conversations.list_conversations(limit=limit)
            ]
        }

    @router.get("/v1/conversations/{conversation_id}")
    def get_conversation(conversation_id: str) -> Dict[str, Any]:
        """Return one shared conversation."""
        try:
            conversation = state.conversations.get(conversation_id)
        except ConversationNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"conversation": conversation.to_dict()}

    @router.post("/v1/conversations/{conversation_id}/messages")
    def append_message(
        conversation_id: str,
        body: AppendMessageRequest,
        request: Request,
    ) -> JSONResponse:
        """Store one message once; a retried client id is acknowledged."""
        try:
            message, created = state.conversations.append_message(
                conversation_id,
                body.role,
                body.content,
                message_id=body.message_id,
                client_message_id=body.client_message_id,
                device_id=_device_id(request),
            )
        except ConversationNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except MultiDeviceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(
            {"message": message.to_dict(), "duplicate": not created},
            status_code=201 if created else 200,
        )

    @router.get("/v1/conversations/{conversation_id}/messages")
    def list_messages(
        conversation_id: str,
        since: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> Dict[str, Any]:
        """Return everything after *since*, in the server's sequence order."""
        try:
            messages = state.conversations.messages(
                conversation_id, since=since, limit=limit
            )
            latest = state.conversations.latest_seq(conversation_id)
        except ConversationNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except MultiDeviceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "messages": [item.to_dict() for item in messages],
            "latest_seq": latest,
        }

    @router.post("/v1/tasks")
    def submit_task(body: SubmitTaskRequest, request: Request) -> JSONResponse:
        """Accept a task once per idempotency key and run it on the server."""
        try:
            task, created = state.runner.submit(
                body.kind,
                idempotency_key=body.idempotency_key,
                device_id=_device_id(request),
                payload=body.payload,
                priority=body.priority,
            )
        except MultiDeviceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(
            {"task": task.to_dict(), "created": created},
            status_code=202 if created else 200,
        )

    @router.get("/v1/tasks")
    def list_tasks(
        status: Optional[str] = Query(default=None),
        device_id: Optional[str] = Query(default=None),
        limit: int = Query(default=50, ge=1, le=500),
    ) -> Dict[str, Any]:
        """List background tasks with their owner, status and result."""
        return {
            "tasks": [
                item.to_dict()
                for item in state.tasks.list_tasks(
                    device_id=device_id, status=status, limit=limit
                )
            ]
        }

    @router.get("/v1/tasks/{task_id}")
    def get_task(task_id: str) -> Dict[str, Any]:
        """Return one background task with its progress and result."""
        try:
            task = state.tasks.get(task_id)
        except TaskNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"task": task.to_dict()}

    return router


__all__ = ["create_multidevice_router"]
