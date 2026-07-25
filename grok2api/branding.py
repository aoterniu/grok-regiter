"""Display-name compatibility layer for the OmniBridge migration.

Technical identifiers deliberately remain grok2api/GROK2API during the
compatibility window. Only presentation values use this module.
"""
from __future__ import annotations

import os

LEGACY_PRODUCT_NAME = "grokcli-2api"
DEFAULT_PRODUCT_NAME = "OmniBridge AI Gateway"


def product_name() -> str:
    return (os.getenv("OMNIBRIDGE_PRODUCT_NAME") or DEFAULT_PRODUCT_NAME).strip() or DEFAULT_PRODUCT_NAME


def short_name() -> str:
    return (os.getenv("OMNIBRIDGE_PRODUCT_SHORT_NAME") or "OmniBridge").strip() or "OmniBridge"
