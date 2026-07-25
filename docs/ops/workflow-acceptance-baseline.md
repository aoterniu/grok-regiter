# Workflow Acceptance Baseline

**Date**: 2025-07-20
**Phase**: PHASE_W_DECISION_APPLY_10_COMPLETE

## Gate Results

### 1. Workflow Suite

| Field | Value |
|-------|-------|
| Script | `scripts/run_workflow_integration_tests.sh` |
| Command | `python -m unittest tests.workflow_pg_redis_integration tests.workflow_crash_recovery_integration tests.workflow_secret_contract_integration tests.workflow_delivery_integration tests.test_workflow_http_e2e tests.workflow_tenant_integration tests.workflow_acceptance_integration -v` |
| Primary Ran N | 63 |
| All Ran lines in log | 63 |
| Failed | 0 |
| Errors | 0 |
| Skipped | 0 |
| Exit code | 0 |
| Runtime | ~9.5s |
| Notes | Single test discovery from 7 modules; HTTP E2E included; isolated temp PG + Redis Docker containers |

### 2. Phase0 Suite

| Field | Value |
|-------|-------|
| Script | `scripts/run_phase0_integration_tests.sh` |
| Command | `python -m unittest tests.phase0_postgres_integration -v` (internal) |
| Primary Ran N | 3 |
| All Ran lines in log | 3 |
| Failed | 0 |
| Errors | 0 |
| Skipped | 0 |
| Exit code | 0 |
| Runtime | ~0.5s |
| Notes | Single test module; isolated temp PG + Redis Docker containers |

### 3. Phase1a Suite

| Field | Value |
|-------|-------|
| Script | `scripts/run_phase1a_integration_tests.sh` |
| Command | `python -m unittest tests.phase1a_postgres_integration -v` (internal) |
| Primary Ran N | 5 |
| All Ran lines in log | 5 |
| Failed | 0 |
| Errors | 0 |
| Skipped | 0 |
| Exit code | 0 |
| Runtime | ~0.3s |
| Notes | Single test module; isolated temp PG + Redis Docker containers |

### 4. Phase1a Auth Suite

| Field | Value |
|-------|-------|
| Script | `scripts/run_phase1a_auth_integration_tests.sh` |
| Command | Runs two test suites sequentially: `tests.phase1a_auth_integration` then `tests.phase1a_http_e2e` |
| Primary Ran N | 80 (43 auth integration + 37 HTTP E2E) |
| All Ran lines in log | 43 + 37 = 80 |
| Failed | 0 |
| Errors | 0 |
| Skipped | 0 |
| Exit code | 0 |
| Runtime | ~7.5s (3.2s auth + 4.3s HTTP E2E) |
| Notes | Two separate test suites in one script; both must pass for exit 0; HTTP E2E included; isolated temp PG Docker containers (no Redis); Argon2-enabled image |

### 5. Vault V2 Suite

| Field | Value |
|-------|-------|
| Script | `scripts/run_vault_v2_integration_tests.sh` |
| Command | Runs two test suites sequentially: `tests.vault_v2_pg_integration` then `tests.test_vault_v2_http_e2e` |
| Primary Ran N | 41 (35 unit + 6 HTTP E2E) |
| All Ran lines in log | 35 + 6 = 41 |
| Failed | 0 |
| Errors | 0 |
| Skipped | 0 |
| Exit code | 0 |
| Runtime | ~10.4s (9.6s unit + 0.8s HTTP E2E) |
| Notes | Two separate test suites in one script; both must pass for exit 0; HTTP E2E included; isolated temp PG + Redis Docker containers |

### Totals

| Metric | Value |
|--------|-------|
| Total(primary table) | 63 + 3 + 5 + 80 + 41 = **192** |
| Total(all Ran lines) | 63 + 3 + 5 + 80 + 41 = **192** |
| Total failed | 0 |
| Total errors | 0 |
| Total skipped | 0 |
| All exit codes | 0 |

> **Note on previous totals**: Earlier versions of this document reported 149 (using only the HTTP E2E subset of phase1a auth as the primary number). The correct primary total is **192**, which accounts for all test suites executed by all scripts. The phase1a auth script runs two independent suites (43 auth integration + 37 HTTP E2E), and both must pass for the script's exit code to be 0.

## §22 Deliberate Failure Verification

| Step | Status |
|------|--------|
| Intentionally broke `test_list_total_correct` (expected 3 → 999) | Applied |
| Workflow gate exit code | 1 (failure detected) |
| Restored to original | Applied |
| Workflow gate exit code after restore | 0 (all pass) |

## Log Files

Full output logs are saved in `docs/ops/workflow-gate-logs/`:

| Log | Script | Ran lines |
|-----|--------|-----------|
| `01-workflow.log` | `scripts/run_workflow_integration_tests.sh` | 63 |
| `02-phase0.log` | `scripts/run_phase0_integration_tests.sh` | 3 |
| `03-phase1a.log` | `scripts/run_phase1a_integration_tests.sh` | 5 |
| `04-phase1a-auth.log` | `scripts/run_phase1a_auth_integration_tests.sh` | 43 + 37 = 80 |
| `05-vault-v2.log` | `scripts/run_vault_v2_integration_tests.sh` | 35 + 6 = 41 |
| **Total** | | **192** |

## Known Limitations

1. Audit = S1 (business and audit NOT same transaction; `audit_ok` field in response)
2. Delivery adapter = fake only; real Sub2API/NovaApi/CPA not connected
3. FEATURE_WORKFLOW / OMNIBRIDGE_WORKFLOW default to 0
4. Running docker image may not contain latest source code (must rebuild)
5. Does not claim exactly-once external side effects
6. Workers not started by default in production compose
7. Phase 2 not started

## Decision: Accepted With Limitations (B方案)

**日期**: 2025-07-20
**决策**: 审核人选择 B 方案，将系统状态升格为 `PERSISTENT_WORKFLOW_ACCEPTED_WITH_LIMITATIONS`。

审核人已获知并接受全部 7 项 Known Limitations。

## What Would Be Required for PERSISTENT_WORKFLOW_COMPLETE

If `PERSISTENT_WORKFLOW_COMPLETE` is desired in the future, the following must be resolved:

1. **Reviewer written confirmation** — explicit sign-off
2. **Resolution of accepted limitations** — any limitation the future reviewer deems blocking:
   - Atomic audit (S1 → S2) if transactional audit is required
   - Real adapters (fake → real Sub2API/NovaApi/CPA) if at least one real adapter is required
   - Any other limitation the future reviewer deems blocking

## Status

```text
PERSISTENT_WORKFLOW_ACCEPTED_WITH_LIMITATIONS
PHASE_W_ACCEPTANCE_6_COMPLETE
PHASE_W_STATUS_FREEZE_7_COMPLETE
PHASE_W_REVIEWER_GATE_8_COMPLETE
PHASE_W_BASELINE_POLISH_9_COMPLETE
PHASE_W_DECISION_APPLY_10_COMPLETE
PHASE_2_NOT_STARTED
```

`PERSISTENT_WORKFLOW_ACCEPTED_WITH_LIMITATIONS` — status was elevated by reviewer decision on 2025-07-20 (B方案, accepted with 7 limitations).
Not `PERSISTENT_WORKFLOW_COMPLETE`.
All gate logs are archived in `docs/ops/workflow-gate-logs/`.