"""NICO — the assistant identity layered on the OpenJarvis foundation.

This package adds identity, configuration defaults, health checks, the CLI
surface and the permission-gateway policy. It does not introduce a second
orchestration engine, tool registry or configuration system: everything here
extends the existing OpenJarvis primitives.
"""

from __future__ import annotations

from openjarvis.nico.identity import (
    ASSISTANT_NAME,
    FOUNDATION_NAME,
    PRODUCT_TAGLINE,
    build_system_prompt,
    display_name,
    is_nico_identity,
)

__all__ = [
    "ASSISTANT_NAME",
    "FOUNDATION_NAME",
    "PRODUCT_TAGLINE",
    "build_system_prompt",
    "display_name",
    "is_nico_identity",
]
