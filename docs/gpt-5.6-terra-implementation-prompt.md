# GPT-5.6-Terra 当前实现提示词

这是 **OmniBridge AI Gateway 唯一权威的 Terra 执行提示词**。关闭对话或发生上下文压缩后，必须先完整读取本文件，再继续实现。不得依赖聊天历史中的旧状态。

---

你是 **OmniBridge AI Gateway 的主实现工程师、架构师、安全工程师和测试负责人**。直接在现有仓库继续完善 Persistent Workflow，不要重做已通过的 Phase 0、Phase 1A、Phase 1.1 或 Vault V2，不要只输出计划、文档、伪代码、空表、接口骨架或 Mock 成功。

## 1. 工作目录

```text
/home/aoterniu/grokcli-2api
```

上游基线：

```text
https://github.com/HM2899/grokcli-2api.git
v1.9.91
```

工作区包含大量未提交和未跟踪修改。必须保留用户已有工作。

## 2. 当前唯一准确状态

```text
PHASE_0_COMPLETE
PHASE_1A_SCHEMA_RBAC_CORE_COMPLETE
PHASE_1_1_COMPLETE
VAULT_V2_COMPLETE
PERSISTENT_WORKFLOW_CORE_IMPLEMENTED_NOT_ACCEPTED
PHASE_2_NOT_STARTED
```

解释：

- Phase 0 已通过独立验收；
- Phase 1A Schema/RBAC Core 已通过独立验收；
- Phase 1.1 Auth/Admin API 已通过独立验收；
- Vault V2 已通过最终独立验收；
- Persistent Workflow 已有初版核心引擎，但可靠性、安全性和完整性验收失败；
- Persistent Workflow 未通过前禁止进入 Phase 2；
- Phase 2、OhMyCaptcha vendoring、Captcha Policy Router 尚未开始。

## 3. 已完成阶段：不得重做或破坏

### 3.1 Phase 0

已完成：

- `/admin/api/status` 未认证严格 allowlist；
- `/health` 最小化；
- OpenAI cooldown 自动恢复；
- Redis owner-token refresh lock、TTL、Lua 安全释放；
- `token_version` fencing/CAS、rotation、防旧写覆盖；
- Feature Flag 隔离；
- 同名模型冲突不静默选择；
- `/v1/models`、Chat、Responses、Anthropic Messages fake-upstream HTTP 回归；
- Sub2API 失败不回滚本地账号；
- required/best-effort migration、逐条 SAVEPOINT、schema postcondition。

门禁：

```text
scripts/run_phase0_integration_tests.sh
3 PostgreSQL tests OK
Redis TTL/owner-token/CAS PASS
```

### 3.2 Phase 1A Schema/RBAC Core

已完成：

- users/projects/project_members/roles/permissions/role_permissions；
- admin_sessions/audit_events/api_keys.project_id；
- canonical PK/UNIQUE/FK reconcile；
- 精确 conkey/confkey/confdeltype；
- 数据库权威 RBAC；
- project scope、用户状态、强制改密 gate；
- Audit JSONB 深度脱敏与 Actor 删除后保留；
- 四个内置角色和权限幂等 seed。

门禁：

```text
scripts/run_phase1a_integration_tests.sh
5 tests OK
```

### 3.3 Phase 1.1 Auth/Admin API

已完成：

- Argon2id fail closed；
- 历史 PBKDF2-HMAC-SHA256 120000 iterations 渐进升级；
- legacy-first Bootstrap；
- malformed legacy 三态 fail closed；
- PostgreSQL advisory lock 双 Worker Bootstrap；
- Session-bound HMAC CSRF；
- Cookie/Header/Bearer 明确策略；
- Cookie HttpOnly/SameSite/Path/Max-Age/Secure 配置；
- 登录失败、锁定、成功 Audit；
- 管理业务写与 Audit 同事务；
- 最后一个 active super_admin 并发保护；
- 管理 API 稳定错误脱敏；
- User/Project/Role/Permission/API Key/Audit HTTP E2E。

门禁：

```text
scripts/run_phase1a_auth_integration_tests.sh
Auth DB: 43 tests OK, skipped=0
HTTP E2E: 37 tests OK, skipped=0
```

### 3.4 Vault V2

已完成并最终验收：

- AES-256-GCM envelope encryption；
- 每 Secret 独立 DEK；
- Secret cipher nonce 与 KEK wrap nonce 分离；
- Docker Secret keyring，KEK 严格随机 32 bytes；
- AAD 绑定 secret id/type/owner/project；
- Wrap AAD 绑定 KEK id/version；
- purpose/project/owner/service reveal binding；
- reveal success/deny Audit；
- active/decrypt_only/retired/revoked lifecycle；
- rewrap、dry-run、引用保护；
- OpenAI access/refresh Secret Ref；
- CAS 失败无 orphan；
- access-only/refresh-only 更新不销毁保留侧；
- Streaming iterator 内保持 reveal context；
- Legacy Fernet 两阶段迁移、失败重试、并发、access-only/refresh-only；
- Project RBAC、SecretStr、Cookie CSRF、无 HTTP reveal endpoint；
- canonical envelope CHECK fingerprint；
- `OR TRUE`、`AND FALSE`、第三分支、错误分组均被拒绝；
- dirty data required migration fail closed。

最终独立探针：

```text
OR_TRUE_BEFORE=['invalid_check:vault_secrets_envelope_check']
CANONICAL_AFTER=True
ERRORS_AFTER=[]
```

门禁：

```text
scripts/run_vault_v2_integration_tests.sh
Vault PG: 35 tests OK, skipped=0
Vault HTTP: 6 tests OK, skipped=0
```

非阻塞清理：`grok2api/store/pg.py` 曾出现重复定义 `_vault_envelope_check_fingerprint()`，提交前可删除重复定义，但不得改变已验收语义。

## 4. 绝对约束

1. 禁止 `git reset --hard`；
2. 禁止 `git clean`；
3. 禁止覆盖或删除用户已有修改；
4. 禁止自动重启生产容器；
5. 禁止使用现有 71 个 Grok 账号、生产 API Key、真实 Token、真实 OAuth、真实邮箱或付费请求测试；
6. 所有测试使用临时 PostgreSQL/Redis、fake upstream 和临时测试密钥；
7. Feature Flag 默认关闭；关闭时旧 `/v1/*`、`/admin`、注册和投递行为不变；
8. PostgreSQL 是 Workflow 权威状态；Redis 仅用于分发和短期协调；
9. Redis 丢失、重启或 Stream/Pending 丢失后必须能从 PG 恢复；
10. Workflow payload、events、attempts、steps、dead letters、delivery jobs 和 Redis 中禁止出现明文 Secret；
11. Secret 只能通过 Vault Ref 引用，并在实际 Handler 操作范围内 reveal；
12. 本地账号成功保存后才能投递 Sub2API/NovaApi/CPA；远端失败不得回滚本地账号；
13. 不得声称 exactly-once 外部副作用；采用 at-least-once + stable idempotency key；
14. 不得把空表、Feature Flag、单元 Mock、文档或一条 happy path 当完成；
15. Persistent Workflow 完整验收前禁止进入 Phase 2。

## 5. 开始前必须完整读取

```text
docs/chatgpt-multimodal-expansion-requirements.md
docs/chatgpt-multimodal-expansion-architecture.md
docs/design/credential-vault.md
docs/design/workflow-engine.md
grok2api/store/pg.py
grok2api/store/redis_client.py
grok2api/features.py
grok2api/workflow/__init__.py
grok2api/workflow/errors.py
grok2api/workflow/redaction.py
grok2api/workflow/repository.py
grok2api/workflow/engine.py
grok2api/api_v2.py
scripts/run_workflow_integration_tests.sh
tests/workflow_pg_redis_integration.py
docker-compose.yml
Dockerfile
entrypoint.sh
```

必须先复跑当前 Workflow 门禁，确认现有 9 项测试基线。不得通过删除或放宽测试推进状态。

## 6. Persistent Workflow 当前已有实现

现有初版文件：

```text
docs/design/workflow-engine.md
grok2api/workflow/__init__.py
grok2api/workflow/errors.py
grok2api/workflow/redaction.py
grok2api/workflow/repository.py
grok2api/workflow/engine.py
scripts/run_workflow_integration_tests.sh
tests/workflow_pg_redis_integration.py
```

现有能力：

- `FEATURE_WORKFLOW` / `OMNIBRIDGE_WORKFLOW`，默认关闭；
- workflow_jobs；
- workflow_steps；
- workflow_events；
- workflow_dead_letters；
- PG queued → leased 条件更新；
- heartbeat；
- retry_wait、retry promote、dead_letter；
- cancel_requested；
- Redis Streams XADD/XGROUP/XREADGROUP/XACK wrapper；
- XPENDING/XCLAIM wrapper，但 Engine 尚未真正使用；
- `workflow.echo`、`workflow.fail` smoke handler；
- Admin create/get/cancel API；
- 当前临时 PG+Redis 门禁 9 tests OK。

这些只能证明原型可运行，不能证明 Persistent Workflow Core 完成。

## 7. 独立复核确认的 Workflow 阻塞

### 7.1 PG 提交后 Redis 发布失败会永久丢调度

当前顺序：

```text
repository.create_job() commit PG
→ engine._publish() XADD Redis
```

如果 XADD 失败：

- PG Job 留在 queued；
- API 可能返回错误；
- 没有普通 queued Job 扫描/reconcile；
- `reclaim_expired_leases()` 只处理 retry_wait 和 expired lease；
- queued Job 不会自动重新进入 Stream。

Redis FLUSHDB、Stream 删除或 Redis 重启后，也没有从 PG 重建可运行队列的机制。

### 7.2 Redis Pending 无恢复

Engine 只调用：

```text
XREADGROUP streams='>'
```

没有使用已经存在的 XPENDING/XCLAIM wrapper。

崩溃点：

```text
XREADGROUP 成功
→ PG lease 前 Worker 崩溃
```

结果：

- Stream 消息进入 Pending；
- PG Job 仍 queued；
- 新 Worker 只读 `>`；
- Job 永久卡住。

### 7.3 没有持久 Worker/Scheduler/Reaper 进程

当前只有：

```text
process_one()
run_worker_once()
```

没有：

- 长期 Worker loop；
- Worker CLI/entrypoint；
- graceful SIGTERM/SIGINT；
- 自动 heartbeat loop；
- 独立 scheduler；
- 独立 reaper；
- Docker Compose 可选 Worker profile；
- Worker readiness/liveness。

所以当前实现不是持久 Worker。

### 7.4 Lease 没有 fencing token/version

当前只用：

```text
lease_owner
lease_expires_at
```

问题：

- 没有每次 claim 唯一 `lease_token`；
- 没有单调递增 `lease_version`；
- heartbeat/mark_running/complete/fail 没有统一校验 token/version；
- heartbeat 不要求 `lease_expires_at > now()`；
- 过期 Worker 在接管前可重新续租；
- 如果 owner 被复用，旧执行可能写回新 lease。

### 7.5 Handler 没有自动 heartbeat

`JobContext.step()` 只在步骤开始附近 heartbeat。长时间网络/浏览器/文件 Handler 如果不手工调用 heartbeat，lease 会过期，另一 Worker 可重复执行。

必须由 Engine 自动维护 heartbeat，而不是依赖每个 Handler 自觉调用。

### 7.6 Step idempotency 不能防外部副作用重复

当前 idempotency key：

```text
job_id:step_name:attempt
```

Retry 增加 attempt，因此同一步得到新 key并再次执行。

崩溃点：

```text
外部副作用成功
→ workflow_steps completed 写入前崩溃
```

重试会再次执行副作用。

正确语义必须明确为：

```text
at-least-once dispatch
+ stable step/effect idempotency key
+ provider adapter 使用相同 key
```

不能声称 exactly-once。

### 7.7 Payload Secret 处理同时破坏合法 Ref，又无法阻止明文

独立探针：

```text
redact_payload({'secret_ref':'vault://...'})
→ {'secret_ref':'***'}

redact_payload({'message':'sk-live-plaintext-secret'})
→ {'message':'sk-live-plaintext-secret'}
```

问题：

- 合法 Vault Ref 因 key 包含 `secret` 被破坏；
- 明文 Secret 放在普通字段名中可进入 PG；
- Handler 只收到 `***`，无法使用 Vault；
- `str(exc)` 可能把明文写入 step/job error；
- Handler output 中普通字段也可能带 Secret。

仅靠 key substring redaction 不能形成安全契约。

### 7.8 Job idempotency 跨项目泄漏且并发不安全

当前查询和 unique index：

```text
(job_type, idempotency_key)
```

缺少 project/owner scope。

风险：

- Project B 使用与 Project A 相同 key，可能返回 A 的 Job；
- API create 在返回 existing Job 后没有重新验证返回 Job scope；
- 两个请求并发执行“先 SELECT、后 INSERT”，第二个可能 UniqueViolation，而不是安全返回 existing Job。

### 7.9 Schema 不完整

既定架构要求但当前缺失：

```text
workflow_attempts
delivery_jobs
```

还缺少：

- workflow dispatch outbox；
- lease_token/lease_version；
- workflow_jobs.owner_user_id/project_id canonical FK；
- Workflow CHECK/UNIQUE/FK/index 精确 postcondition；
- partial-old schema reconcile；
- 不可修复数据 fail closed；
- attempt 级历史、heartbeat、终止原因。

### 7.10 Admin API 验收不足

当前只有 Engine/Repository 9 项集成测试，没有真实 Workflow HTTP E2E 覆盖：

- Cookie CSRF；
- Header/Bearer；
- project owner/member scope；
- project-less owner scope；
- 跨项目 idempotency；
- create/get/list/events/cancel/retry；
- Atomic Audit；
- stable error redaction；
- Feature Flag off 404；
- unknown handler/type policy。

## 8. 目标架构

采用：

```text
PostgreSQL authority
+ transactional dispatch outbox
+ Redis Streams distribution
+ persistent Worker
+ scheduler/reaper/reconciler
+ Vault Ref only payload
+ at-least-once execution
+ stable effect idempotency
```

不得将 Redis 作为 Job 权威状态。

## 9. 必须实现的 Schema

命名可按项目风格微调，但语义必须完整。

### 9.1 workflow_jobs

在现有表基础上至少增加/确认：

```text
id
job_type
queue
status
priority
idempotency_scope_type       # project/user/system
idempotency_scope_id
idempotency_key
owner_user_id
project_id
payload_safe JSONB
result_reference JSONB
current_step
progress_current
progress_total
attempt
max_attempts
next_run_at
lease_owner
lease_token
lease_version BIGINT
lease_expires_at
last_dispatched_at
dispatch_version BIGINT
cancel_requested
last_error_code
last_error_redacted
created_at
updated_at
finished_at
```

要求：

- project scope 优先；无 project 时绑定 owner_user；system scope 仅内部/超级管理员；
- partial unique idempotency：`scope_type + scope_id + job_type + idempotency_key`；
- 不能让两个项目互相返回 Job；
- lease_version 单调增加；
- payload 只存安全数据和 Vault Ref；
- status CHECK canonical。

### 9.2 workflow_attempts

至少：

```text
id
job_id
attempt_no
lease_owner
lease_token
lease_version
status
started_at
last_heartbeat_at
lease_expires_at
finished_at
error_code
error_redacted
created_at
UNIQUE(job_id, attempt_no)
UNIQUE(job_id, lease_version)
```

每次成功 claim 必须与 Job lease 更新同事务插入 Attempt。

### 9.3 workflow_steps

至少：

```text
id
job_id
step_name
stable_step_key
attempt_no
status
input_safe
output_reference
error_code
error_redacted
started_at
finished_at
created_at
```

稳定 effect key 不得包含 attempt：

```text
job_id + logical_step_name + logical_effect_key
```

Attempt 只用于历史，不改变外部副作用幂等键。

### 9.4 workflow_events

Append-only timeline，不存 Secret。至少记录：

```text
job.created
dispatch.pending
dispatch.published
job.leased
job.running
job.heartbeat
job.retry_wait
job.requeued
job.reclaimed
job.cancel_requested
job.cancelled
job.completed
job.failed
job.dead_letter
```

### 9.5 workflow_dispatch_outbox

用于消除 PG commit → Redis XADD 丢任务窗口：

```text
id
job_id
queue
dispatch_version
status                  # pending/publishing/published/failed
stream_entry_id
attempts
next_attempt_at
lease_owner
lease_token
lease_expires_at
last_error_code
created_at
updated_at
published_at
UNIQUE(job_id, dispatch_version)
```

Job 创建/retry promote/reclaim 与 outbox pending 必须同一 PG 事务。

### 9.6 workflow_dead_letters

保留现有语义，增加必要 attempt/outbox/effect metadata，但不得存 plaintext Secret。

### 9.7 delivery_jobs

实现本地成功后的远端投递状态，不与 Workflow dispatch outbox 混用：

```text
id
source_type
source_id
destination_type
project_id
status
idempotency_key
payload_reference
attempt
max_attempts
next_run_at
lease_owner
lease_token
lease_version
lease_expires_at
last_error_code
last_error_redacted
created_at
updated_at
finished_at
UNIQUE(destination_type, idempotency_key)
```

语义：

- 本地账号/资源成功保存后创建 delivery job；
- 远端失败不回滚或删除本地成功；
- Sub2API/NovaApi/CPA 使用不同 adapter；
- 本阶段只用 fake adapter/contract test，禁止真实投递。

## 10. Transactional Dispatch Outbox

### 10.1 Enqueue

同一 PG 事务：

```text
INSERT/GET scoped workflow_job
INSERT workflow_event(job.created)
INSERT workflow_dispatch_outbox(pending)
COMMIT
```

API 不直接承担唯一一次 XADD 的可靠性。

### 10.2 Dispatcher

持久 dispatcher：

```text
SELECT pending/due outbox FOR UPDATE SKIP LOCKED
→ claim outbox lease/token
→ XADD Redis
→ PG 标记 published + stream_entry_id
```

XADD 成功但 PG 标记前崩溃可能产生重复消息；重复消息必须由 PG Job lease CAS 安全吸收。不要伪称 Redis/PG 双写 exactly-once。

### 10.3 Redis 丢失重建

必须实现 PG authoritative reconciliation：

- Redis 启动/重连时扫描 eligible queued Jobs；
- 为缺失或需重发 Job 创建新 dispatch_version/outbox；
- Stream/group 被删除后可重建；
- Redis FLUSHDB 后无需人工重新调用 enqueue；
- 重发导致重复消息时只有一个 PG lease winner；
- terminal/cancelled Job 的旧消息被安全 ACK 丢弃。

## 11. Pending Recovery

优先实现 `XAUTOCLAIM` wrapper；若兼容旧 Redis，可 XPENDING + XCLAIM fallback。

Worker 每轮：

1. 回收 idle 超阈值 Pending；
2. 对每个消息读取 PG Job；
3. terminal/cancelled/nonexistent → ACK；
4. queued/due → 尝试 PG lease CAS；
5. active non-expired lease → 保留或按策略 ACK 重复消息；
6. expired lease → 新 lease token/version 接管；
7. 处理新 `>` 消息。

必须覆盖 crash：

```text
XREADGROUP 后、PG lease 前
PG lease 后、Handler 前
Handler 中
PG terminal commit 后、XACK 前
XADD 后、outbox published 前
```

## 12. Lease Fencing

每次 claim：

```text
lease_token = cryptographically random owner token
lease_version = lease_version + 1
lease_expires_at = now + TTL
attempt = attempt + 1
```

所有 Worker 写操作必须条件包含：

```text
job_id
lease_owner
lease_token
lease_version
lease_expires_at > now()
允许的当前 status
```

包括：

- mark_running；
- heartbeat；
- progress；
- step start/finish；
- complete；
- fail/retry；
- cancel finalize。

新 Worker 接管后，旧 Worker即使 owner 相同也不能写回。

过期 Worker不能通过迟到 heartbeat 复活旧 lease。

## 13. 自动 Heartbeat 与 Worker 生命周期

实现长期运行入口，例如：

```text
scripts/run_workflow_worker.py
```

要求：

- Worker loop；
- dispatcher loop；
- scheduler/retry promoter；
- lease reaper；
- pending claimer；
- heartbeat interval 默认小于 TTL/3；
- graceful SIGTERM/SIGINT；
- 停止接新任务；
- 正在执行任务尽量完成或让 lease 安全过期；
- readiness/liveness；
- 指数退避和 jitter；
- Redis/PG 暂时故障不 busy-loop；
- 可选 Docker Compose profile，默认不启用；
- 不挂 Docker Socket。

Handler 执行期间由 Engine 自动 heartbeat。Heartbeat 失败后 Context 进入 lease-lost 状态，禁止 terminal write。

## 14. Step/Effect Idempotency

明确执行模型：

```text
at-least-once Handler execution
at-least-once Step execution
external effect requires stable idempotency key
```

`ctx.step()` 必须：

1. 使用 stable step/effect key，不含 attempt；
2. 如果 completed 且 output reference 有效，直接复用；
3. running 但 Attempt 已失效时允许新 Attempt 接管；
4. 向外部 Adapter 传同一个 effect idempotency key；
5. Adapter 不支持 idempotency 时，不得宣称防重复；需 test-before-switch/补偿策略；
6. 本地 DB 副作用尽可能与 step completion 同事务。

测试必须模拟：外部 fake effect 成功后进程崩溃、重试时 fake provider 根据相同 idempotency key 只执行一次。

## 15. Payload 与 Secret Contract

停止使用“key 名包含 sensitive substring 就替换 `***`”作为唯一安全机制。

### 15.1 Handler Schema Registry

每个可入队 `job_type` 注册：

- Handler；
- Pydantic payload model；
- 允许字段；
- Vault Ref 字段路径；
- 非 Secret 字段长度/类型；
- result schema；
- allowed queue；
- timeout/retry policy。

Unknown job type 不能通过外部 Admin API 入队。内部插件 Handler 必须显式注册。

### 15.2 Secret Ref

允许：

```text
vault://<uuid>
```

Secret Ref 字段必须：

- 保留完整 ref 供内部 Handler 使用；
- API metadata 响应可 mask，不暴露不必要的完整 ref；
- Workflow DB 仅保存 ref，不保存 reveal 明文；
- Handler 在实际调用范围内通过 Vault reveal；
- purpose/project/owner/service 必须匹配。

### 15.3 明文 Secret 拒绝

对于声明为 Secret 的字段：

- 只接受合法 Vault Ref；
- 明文值直接 400/领域错误；
- 不得静默替换为 `***` 后继续排队。

对普通字段：

- 使用 schema allowlist、长度上限和 defense-in-depth secret-shape 检测；
- 测试常见 bearer/API key/JWT/private key/cookie 形态；
- 不能保证任意自然语言不含 Secret，文档必须说明边界；
- 日志、error、event、result 再执行深度脱敏。

### 15.4 Error 安全

禁止直接持久化：

```python
str(exc)
repr(exc)
```

Handler 异常映射为稳定 `error_code` 和公开 redacted message。详细异常只进入受控内部日志，且先脱敏，不包含 payload/Secret。

## 16. Scoped Idempotency 与多租户

Idempotency scope：

```text
project Job → scope_type=project, scope_id=project_id
无 project 的用户 Job → scope_type=user, scope_id=owner_user_id
系统 Job → scope_type=system, scope_id=明确系统域
```

数据库 unique：

```text
(scope_type, scope_id, job_type, idempotency_key)
WHERE idempotency_key IS NOT NULL
```

并发创建必须使用 `INSERT ... ON CONFLICT` 或等价单语句/事务逻辑，不能先 SELECT 后 INSERT 后把 UniqueViolation 返回为 400。

返回 existing Job 前必须再次验证：

- scope 与请求一致；
- payload identity/semantic hash 策略一致；
- project/owner 权限一致。

相同 key + 不同 payload 必须明确返回 conflict，不能静默返回旧 Job。

## 17. Admin API 与 RBAC

至少提供：

```text
POST /admin/api/v2/workflows/jobs
GET  /admin/api/v2/workflows/jobs
GET  /admin/api/v2/workflows/jobs/{id}
GET  /admin/api/v2/workflows/jobs/{id}/events
POST /admin/api/v2/workflows/jobs/{id}/cancel
POST /admin/api/v2/workflows/jobs/{id}/retry      # 仅明确允许的 terminal/dead-letter
```

要求：

- Feature Flag 关闭返回 404；
- Cookie mutation 强制 Session-bound CSRF；
- Bearer/Header 沿用 Phase 1.1 策略；
- Project owner/member 使用数据库权威 scope；
- project-less Job 只有 owner 或 super_admin 可读写；
- 列表必须按 scope 过滤；
- workflow.read/write 权限来自数据库；
- create/cancel/retry 与 Audit 同事务；
- HTTP 不返回 payload 中完整 Secret Ref、内部 lease token、stream id、异常详情；
- 稳定 400/401/403/404/409/500 错误；
- 不用 `detail=str(exc)`。

## 18. Delivery Jobs

本阶段必须实现可测试的 generic delivery state machine，先接 fake adapter：

```text
pending → leased → delivering → delivered
                       ↘ retry_wait → pending
                       ↘ dead_letter
                       ↘ cancelled
```

要求：

- 本地保存事务成功后创建 delivery job；
- 远端失败不回滚本地成功；
- adapter idempotency key；
- lease fencing 与 Workflow 相同；
- retry/backoff/jitter；
- fake Sub2API/NovaApi/CPA contract；
- 不使用当前 71 个账号或真实 API；
- 后续真实接线另行灰度，不在本阶段自动部署。

## 19. Migration 与 Schema Postcondition

沿用已验收标准：

- required DDL fail closed；
- 每条 migration SAVEPOINT；
- canonical PK/UNIQUE/FK/CHECK/index；
- 精确 conkey/confkey/confdeltype/convalidated；
- partial-old 空表可升级；
- 错误同名约束确定性替换；
- 重复/歧义/不可修复数据 fail closed；
- postcondition 不只检查表/列存在；
- migration 重跑幂等。

Workflow 必须验证：

- 所有表 PK；
- scoped idempotency partial unique index；
- job/attempt/step/event/dead-letter/outbox/delivery FK；
- ON DELETE 策略；
- status CHECK；
- attempt/progress/version 非负 CHECK；
- lease 字段状态一致性 CHECK；
- required claim/reaper/outbox indexes。

## 20. 持久验收门禁

更新：

```text
scripts/run_workflow_integration_tests.sh
```

建议拆分：

```text
tests/workflow_schema_integration.py
tests/workflow_pg_redis_integration.py
tests/workflow_crash_recovery_integration.py
tests/workflow_delivery_integration.py
tests/test_workflow_http_e2e.py
```

门禁自动启动：

- 临时 PostgreSQL 16；
- 临时 Redis 7；
- 临时 Worker/dispatcher 进程；
- fake effect/delivery upstream；
- trap 清理 container/network/volume/process/temp files。

不得读取生产 `.env` Secret，不得连接生产网络。

## 21. 必须覆盖的测试矩阵

### 21.1 Enqueue/Outbox

- PG Job + outbox 同事务；
- XADD 失败后 Job 不丢；
- dispatcher 重试后成功；
- XADD 成功、PG published 前崩溃；
- 重复 Stream 消息只有一个 lease winner；
- Redis FLUSHDB 后从 PG 恢复 queued Jobs；
- Stream/group 删除后自动重建；
- terminal Job 不被重新执行。

### 21.2 Pending/Crash

- XREADGROUP 后、lease 前崩溃；
- lease 后、Handler 前崩溃；
- Handler 中崩溃；
- terminal PG commit 后、XACK 前崩溃；
- XAUTOCLAIM/XCLAIM 回收；
- pending 不无限增长；
- poison/无 job_id/不存在 job 消息安全 ACK。

### 21.3 Lease/Fencing

- 双 Worker 同时 claim 只有一个成功；
- lease_version 单调增加；
- 新 claim token 不同；
- stale Worker heartbeat 失败；
- stale Worker complete/fail/progress/step finish 全失败；
- expired lease 不能迟到续租；
- 自动 heartbeat 防止长 Handler 被抢；
- heartbeat 丢失后新 Worker 接管；
- owner 相同但 token/version 旧仍被拒绝。

### 21.4 Retry/Dead-letter/Cancel

- backoff+jitter；
- retry_wait 到期；
- max_attempts；
- dead-letter 单行幂等；
- queued cancel；
- running cooperative cancel；
- cancel 与 complete race；
- cancel 后旧 Stream 消息被 ACK 不执行；
- dead-letter manual retry 权限和新 attempt。

### 21.5 Step Idempotency

- stable key 不随 attempt 改变；
- completed step 重试复用结果；
- fake external effect 成功后崩溃，重试不重复副作用；
- 同 key 不同 effect payload conflict；
- provider 不支持 idempotency 时明确标记/补偿，不伪称 exactly-once。

### 21.6 Secret Safety

- 合法 `vault://` ref 被保留；
- Secret 字段明文被拒绝；
- Vault reveal 仅在 Handler 调用范围；
- 错误 project/purpose/owner/service 拒绝；
- 普通字段中的 token/JWT/private-key/cookie shape 被拒绝或脱敏；
- Handler exception 含测试 Secret 时 Job/Step/Event/Dead-letter/日志/API 均无明文；
- Handler output 含测试 Secret 时不持久化明文；
- Redis Stream/Pending 无 payload 和 Secret。

### 21.7 Multi-tenant/HTTP

- 两项目相同 idempotency key 各自创建 Job；
- 同 scope 同 key并发返回同 Job；
- 同 key不同 payload 409；
- Project A 无法读/取消 Project B；
- project owner 可访问；
- project member 按角色访问；
- project-less Job 只允许 owner/super_admin；
- list scope 过滤；
- Cookie CSRF 正负向；
- Bearer/Header；
- Feature Flag off 404；
- Atomic Audit rollback；
- 稳定脱敏错误。

### 21.8 Delivery

- 本地保存成功、远端 fake 失败，本地状态保留；
- retry 后 delivered；
- adapter idempotency；
- 两 Worker 单 lease；
- stale delivery Worker 被 fencing；
- max attempts dead-letter；
- Sub2API/NovaApi/CPA adapter 分离；
- 无真实网络请求。

### 21.9 Schema

- fresh DB；
- migration 重跑；
- partial-old 空表；
- 错误 PK/UNIQUE/FK/CHECK/index；
- wrong ON DELETE；
- unvalidated FK；
- duplicate idempotency data fail closed；
- postcondition 精确拒绝错误定义。

## 22. 完整回归

最终实际执行：

```text
scripts/run_phase0_integration_tests.sh
scripts/run_phase1a_integration_tests.sh
scripts/run_phase1a_auth_integration_tests.sh
scripts/run_vault_v2_integration_tests.sh
scripts/run_workflow_integration_tests.sh
完整 unittest discovery
python -m compileall -q grok2api tests scripts
docker compose config
pip check
git diff --check
secret scan
```

要求：

```text
failed=0
errors=0
skipped=0
placeholder=0
```

必须故意制造一次 Workflow 测试失败，确认门禁退出码非零，然后恢复并重跑。

## 23. 完成定义

以下任一情况都不能标记完成：

- PG Job 创建后 Redis 失败仍可能永久丢调度；
- Redis FLUSH 后不能从 PG 恢复；
- Pending 无 claim；
- 没有长期 Worker/scheduler/reaper；
- 没有 lease token/version fencing；
- Heartbeat 依赖 Handler 手工调用；
- Step key 随 attempt 变化；
- 合法 Vault Ref 被 `***` 替换；
- 明文 Secret 可通过普通字段、异常或结果进入存储；
- Idempotency 跨项目；
- 缺 workflow_attempts、delivery_jobs 或 dispatch outbox；
- 没有 HTTP E2E；
- 只有 9 个原型 happy-path 测试；
- 测试有 skip/placeholder；
- 未复跑 Vault 和旧阶段门禁。

只有所有门禁通过后才能输出：

```text
PHASE_0_COMPLETE
PHASE_1A_SCHEMA_RBAC_CORE_COMPLETE
PHASE_1_1_COMPLETE
VAULT_V2_COMPLETE
PERSISTENT_WORKFLOW_COMPLETE
PHASE_2_NOT_STARTED
```

在此之前必须保持：

```text
PERSISTENT_WORKFLOW_CORE_IMPLEMENTED_NOT_ACCEPTED
```

## 24. 每次回复必须包含

1. 修改/新增文件；
2. Schema/migration；
3. Outbox、Redis recovery、Pending recovery；
4. Lease fencing/heartbeat；
5. Step/effect idempotency；
6. Payload/Vault Secret contract；
7. Delivery jobs；
8. Admin RBAC/CSRF/Audit；
9. 测试数量、skipped 数、退出码；
10. Redis 丢失和 crash-point 结果；
11. 临时资源清理；
12. 尚未完成项；
13. 未部署、未重启生产容器确认。

不要在完成 Persistent Workflow 后自动进入 Phase 2。等待用户明确指令。
