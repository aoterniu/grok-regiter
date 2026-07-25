# Persistent Workflow Engine Design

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

> **决策**：审核人于 2025-07-20 选择 B 方案，升格为 `PERSISTENT_WORKFLOW_ACCEPTED_WITH_LIMITATIONS`。
> 全部 7 项 Known Limitations 已被审核人知晓并接受。
> 不宣称 `PERSISTENT_WORKFLOW_COMPLETE`。

Feature Flags:

```text
FEATURE_WORKFLOW=0
OMNIBRIDGE_WORKFLOW=0
```

默认关闭。当前实现是可运行原型，尚未通过最终验收。

## 已实现能力

### 核心引擎
- `workflow_jobs` — PostgreSQL 权威状态表
- `workflow_steps` — 步骤执行记录（含 stable_key 幂等）
- `workflow_events` — 事件日志
- `workflow_dead_letters` — 最终失败记录
- `workflow_attempts` — 每次 lease 尝试记录
- `workflow_dispatch_outbox` — 事务性 outbox 模式
- `delivery_jobs` — 投递作业表（独立于 workflow_jobs）

### 工作流生命周期
- **enqueue** — 创建 job，验证 payload（Handler Schema Registry），写入 outbox
- **lease** — CAS 条件更新（queued/expired → leased），fencing token + version
- **execute** — 运行 handler，支持 `ctx.step()` 步骤幂等
- **complete** — 正常完成，XACK Redis Stream
- **fail** — 失败，retry_wait 或 dead_letter
- **cancel** — 取消 queued/retry_wait 或标记 cancel_requested
- **retry** — 从 dead_letter/failed/cancelled 恢复为 queued

### 幂等性
- **Scoped idempotency** — 基于 `(idempotency_scope_type, idempotency_scope_id, job_type, idempotency_key)` 的唯一索引
- **Payload conflict** — 相同 scope+key 不同 payload 返回 409 WorkflowConflict
- **Payload hash** — `payload_hash` 列存储 canonical JSON SHA-256，用于高效比较
- **Step idempotency** — `ctx.step()` 使用 `stable_key` 避免重复执行
- **Concurrent safety** — SAVEPOINT 回滚 + 重试逻辑，避免 UniqueViolation 500

### Redis Streams 集成
- XADD → XGROUP → XREADGROUP → XACK 协议
- XPENDING/XCLAIM 自动恢复
- 事务性 outbox（先 PG 后 Redis）
- 崩溃恢复：recover_pending_messages（XAUTOCLAIM + fallback）
- Redis 全损恢复：recover_from_redis_loss（从 PG 重新发布）

### 并发控制
- **Lease fencing** — lease_owner + lease_token + lease_version（CAS 更新）
- **Heartbeat** — 定期续约，检测 lease 丢失
- **Reclaim** — 过期 lease 自动回收
- **Delivery fencing** — 投递作业同样使用 lease_owner + lease_token 强制验证

### 多租户隔离
- **Project jobs** — 仅 project member 或 super_admin 可访问
- **Project-less jobs** — 仅 owner 或 super_admin 可访问
- **List 过滤** — DB 侧 SQL 过滤（project_ids IN (...) OR (project_id IS NULL AND owner_user_id=:uid)）
- **Super admin** — 可访问所有 job
- **Scope re-verification** — 返回 existing job 时再次校验 scope（防串租户）

### 投递（Delivery）
- 独立状态机：pending → leased → delivering → delivered / retry_wait / dead_letter
- Fake adapter 支持（可配置 fail_n_times / always_fail）
- 独立 `_last_delivery` 定时器（与 pending recovery 独立）
- 完整 lease fencing（lease_owner + lease_token 强制验证）

### 安全
- **Secret 检测** — 拒绝明文 secret（JWT、GitHub token、API key 等）
- **Vault 引用** — `vault://<uuid>` 格式的 secret 引用被保留
- **Payload 脱敏** — 敏感字段自动替换为 `***`
- **CSRF 保护** — Cookie 认证突变操作需要 CSRF token
- **RBAC** — workflows.read / workflows.write 权限
- **Audit 日志** — create/cancel/retry 写入 audit_events 表（S1 策略，见已知限制）

### HTTP API
- `POST /admin/api/v2/workflows/jobs` — 创建 job（201 新建；200 幂等返回；409 冲突）
- `GET /admin/api/v2/workflows/jobs` — 列表（支持 scope 过滤、分页、total）
- `GET /admin/api/v2/workflows/jobs/{id}` — 获取详情
- `GET /admin/api/v2/workflows/jobs/{id}/events` — 获取事件
- `POST /admin/api/v2/workflows/jobs/{id}/cancel` — 取消
- `POST /admin/api/v2/workflows/jobs/{id}/retry` — 重试 dead_letter

## Known Limitations（硬清单）

1. **Audit = S1（非事务）** — audit 写入与 job mutation 不在同一事务。audit 失败时记录 error 日志并在响应中返回 `audit_ok=false`，但 mutation 不回滚。统一 `_write_audit_event` helper 处理三处写入（create/cancel/retry）。**不宣称 atomic audit。**

2. **Delivery adapter = fake only** — 目前仅 `FakeAdapter`（sub2api/novaapi/cpa 路由存在但都是 fake）。真实 Sub2API/NovaApi/CPA 未接入。后续接线不阻塞本阶段验收。

3. **FEATURE_WORKFLOW / OMNIBRIDGE_WORKFLOW 默认 0** — 部署时需显式设置环境变量才能启用。

4. **运行中 docker 镜像未必含最新源码** — 开发机容器 `grokcli-2api:local` 若未 rebuild，不包含最新变更。本阶段门禁以测试容器为准。

5. **不宣称 exactly-once 外部副作用** — 死信、重试、outbox 提供 at-least-once 语义。外部副作用（如 HTTP 回调）可能因超时或重试重复执行。

6. **Worker 默认不启动** — 生产 compose 需要显式启 worker profile。

7. **Phase 2 未开始** — 业务工作流（如 github_commit_push、gitlab_merge_request 等）尚未实现。禁止自动进入 Phase 2。

## 启用 FEATURE_WORKFLOW

```bash
# 环境变量设置
export FEATURE_WORKFLOW=1
export OMNIBRIDGE_WORKFLOW=1

# 或在 docker-compose 中设置
# docker-compose run --rm -e FEATURE_WORKFLOW=1 -e OMNIBRIDGE_WORKFLOW=1 ...

# 默认关闭（生产安全）
```

## 门禁

### Workflow 套件

```bash
cd /home/aoterniu/grokcli-2api
python -m compileall -q grok2api tests scripts
bash scripts/run_workflow_integration_tests.sh
```

当前测试数：**63 tests OK, skipped=0**

测试模块：
- `tests.workflow_pg_redis_integration` — 核心 PG+Redis 集成
- `tests.workflow_crash_recovery_integration` — 崩溃恢复、lease fencing、outbox
- `tests.workflow_secret_contract_integration` — Secret 安全契约
- `tests.workflow_delivery_integration` — 投递状态机、fencing
- `tests.test_workflow_http_e2e` — HTTP API 端到端
- `tests.workflow_tenant_integration` — 多租户隔离、audit、CSRF
- `tests.workflow_acceptance_integration` — §23 验收、并发幂等、list total、delivery fencing

### 全量回归套件（非 Workflow 项目）

| 脚本 | 测试数 | 用途 |
|------|--------|------|
| `run_phase0_integration_tests.sh` | 3 | Phase0 PG/Redis 集成 |
| `run_phase1a_integration_tests.sh` | 5 | Phase1a RBAC/Audit |
| `run_phase1a_auth_integration_tests.sh` | 80（43 auth integration + 37 HTTP E2E） | Phase1a Auth + HTTP E2E |
| `run_vault_v2_integration_tests.sh` | 41（35 unit + 6 HTTP E2E） | Vault V2 集成 |

**全量回归合计：192 tests（63 workflow + 3 phase0 + 5 phase1a + 80 phase1a auth + 41 vault），所有脚本 failed=0 errors=0 skipped=0**

## 关键设计决策

### 为什么 audit 不在同一事务？
PG 权威状态变更（create_job / cancel_job / retry_job）使用 repository 层的独立事务。
audit 写入是独立连接。如果 audit 失败，mutation 已提交，不会回滚。
这是明确的 fail-visible 策略（S1）：audit 失败记录 error 日志，响应中返回 `audit_ok=false`。

### 为什么 payload conflict 返回 409？
在 idempotency 场景中，相同 scope+key 但不同 payload 表示调用者意图冲突。
返回 409（HTTP 语义）而不是静默返回旧 job，避免数据不一致。

### 为什么 delivery 使用独立 lease 机制？
Delivery job 与 workflow job 是独立的实体，有自己的状态机、lease 和 fencing。
独立 worker 处理 delivery，避免阻塞 workflow 处理。