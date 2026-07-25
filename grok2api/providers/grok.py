"""Boundary marker for the retained Grok runtime.

The request implementation still lives in ``grok2api.app`` during the staged
migration.  New routing code refers to provider="grok" and never mutates
OpenAI account state; this adapter keeps that compatibility boundary explicit.
"""
from __future__ import annotations

from grok2api.providers.base import ModelSpec

NAME = "grok"


def model_spec(model_id: str) -> ModelSpec:
    return ModelSpec(
        id=model_id,
        provider=NAME,
        upstream_id=model_id,
        capabilities=frozenset({"chat", "responses", "messages", "vision", "tools"}),
    )
