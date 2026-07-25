#!/usr/bin/env python3
"""Persistent Workflow Worker — dispatcher, reaper, scheduler.

Usage:
  python scripts/run_workflow_worker.py [--queues default] [--reclaim-interval 5]

Feature flag FEATURE_WORKFLOW must be enabled.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time

# Ensure grok2api is importable
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from grok2api.features import workflow_enabled
from grok2api.workflow.engine import (
    dispatch_outbox,
    reclaim_expired_leases,
    recover_from_redis_loss,
    run_worker_loop,
)
from grok2api.workflow.errors import WorkflowDisabled


def main():
    parser = argparse.ArgumentParser(description="Persistent Workflow Worker")
    parser.add_argument("--queues", default="default", help="Comma-separated queue names")
    parser.add_argument("--reclaim-interval", type=float, default=5.0, help="Reclaim interval (seconds)")
    parser.add_argument("--dispatch-interval", type=float, default=2.0, help="Dispatch interval (seconds)")
    parser.add_argument("--recovery-interval", type=float, default=60.0, help="Redis recovery interval (seconds)")
    parser.add_argument("--idle-sleep", type=float, default=0.5, help="Idle sleep (seconds)")
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )

    if not workflow_enabled():
        print("FEATURE_WORKFLOW is disabled. Set FEATURE_WORKFLOW=1 or OMNIBRIDGE_WORKFLOW=1 to enable.")
        raise SystemExit(1)

    queues = [q.strip() for q in args.queues.split(",") if q.strip()]
    print(f"Starting workflow worker: queues={queues}")
    print(f"  reclaim_interval={args.reclaim_interval}s")
    print(f"  dispatch_interval={args.dispatch_interval}s")
    print(f"  recovery_interval={args.recovery_interval}s")

    shutdown = asyncio.Event()

    try:
        run_worker_loop(
            queues=queues,
            reclaim_interval=args.reclaim_interval,
            dispatch_interval=args.dispatch_interval,
            recovery_interval=args.recovery_interval,
            idle_sleep=args.idle_sleep,
            shutdown_event=shutdown,
        )
    except KeyboardInterrupt:
        print("Worker interrupted, shutting down...")
    except WorkflowDisabled:
        print("Workflow disabled, worker exiting.")
    except Exception as exc:
        print(f"Worker fatal error: {exc}")
        raise


if __name__ == "__main__":
    main()