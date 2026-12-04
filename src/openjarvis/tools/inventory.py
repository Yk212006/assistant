"""A registry-independent inventory of the built-in tools.

Coverage checks must not accept an empty registry as "nothing to check", and
they must not re-execute tool modules either: reloading a module creates new
class objects and silently breaks every caller that imported the old one.

This module therefore reports two sources and merges them:

* the live :class:`~openjarvis.core.registry.ToolRegistry`, which also sees
  third-party and runtime-registered tools;
* the ``BaseTool`` subclasses defined in each built-in tool module, discovered
  without re-running the registration decorators.

Instantiating a tool only reads its :class:`~openjarvis.tools._stubs.ToolSpec`;
tools whose constructor needs more than defaults are still identified by their
``tool_id``.
"""

from __future__ import annotations

import importlib
import inspect
import logging
from typing import Dict, Type

from openjarvis.tools._stubs import BaseTool

logger = logging.getLogger(__name__)


def _builtin_module_names() -> tuple[str, ...]:
    from openjarvis.tools import _BUILTIN_TOOL_MODULES

    return tuple(_BUILTIN_TOOL_MODULES)


def builtin_tool_classes() -> Dict[str, Type[BaseTool]]:
    """Return every built-in tool class by name, without touching registries."""
    found: Dict[str, Type[BaseTool]] = {}
    for name in _builtin_module_names():
        module_name = f"openjarvis.tools.{name}"
        if name == "mcp_adapter":
            # The adapter's own class is not a tool; concrete MCP tools are
            # named by the remote server and arrive through the registry.
            continue
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:  # optional dependency missing
            logger.debug("Tool module %s unavailable: %s", module_name, exc)
            continue
        for _, candidate in inspect.getmembers(module, inspect.isclass):
            if candidate is BaseTool or not issubclass(candidate, BaseTool):
                continue
            if candidate.__module__ != module_name:
                continue
            if inspect.isabstract(candidate):
                continue
            tool_name = ""
            try:
                tool_name = str(candidate().spec.name)
            except Exception:
                tool_name = str(getattr(candidate, "tool_id", "") or "")
            if tool_name:
                found.setdefault(tool_name, candidate)
    return found


def tool_inventory() -> Dict[str, Type[BaseTool]]:
    """Return the union of registered tools and the built-in inventory."""
    from openjarvis.core.registry import ToolRegistry

    inventory: Dict[str, Type[BaseTool]] = dict(builtin_tool_classes())
    for name, entry in ToolRegistry.items():
        inventory.setdefault(str(name), entry)
    return inventory


__all__ = ["builtin_tool_classes", "tool_inventory"]
