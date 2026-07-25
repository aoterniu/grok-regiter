# OmniBridge AI Gateway 架构设计

- 文档状态：Draft
- 新产品名：**OmniBridge AI Gateway**
- 简称：**OmniBridge**
- 建议仓库名：`omnibridge-ai-gateway`
- 现有项目/兼容基线：`HM2899/grokcli-2api`
- 当前基线：v1.9.91（含本地定制）
- 对应需求：[`chatgpt-multimodal-expansion-requirements.md`](./chatgpt-multimodal-expansion-requirements.md)
- 架构版本：0.1
- 文档日期：2026-07-19

## 1. 架构目标

本架构将现有 Grok 专用网关扩展并重新命名为 **OmniBridge AI Gateway**，形成 ChatGPT/OpenAI 与 Grok 统一 AI 网关，同时支持注册、文本、多模态、搜索、知识库、文件任务、iCloud/Outlook 邮箱和 Vue 3 管理台。

主要目标：

1. 不破坏现有 Grok API、71 个账号、PostgreSQL/Redis 和 Sub2API 链路。
2. 使用统一 provider 模型接入 OpenAI、Grok SSO 和 xAI OAuth。
3. Web 请求、长任务、浏览器任务和定时任务物理隔离。
4. 所有重要任务具备持久状态、幂等、取消、重试和故障恢复能力。
5. Solver、Castle、iCloud、WARP 等高风险或高资源组件使用 sidecar 隔离。
6. Vue 3 管理台与旧管理台并行迁移。
7. 支持单机 Docker Compose，并为未来多实例部署保留边界。
8. 通过品牌兼容层把展示名称迁移到 OmniBridge，不破坏现有包名、环境变量、响应头和容器网络。

### 1.1 当前代码实现快照

2026-07-19 对 `/home/aoterniu/grokcli-2api` 核对后，当前代码并非只有 legacy Grok，已包含以下在建基础设施：

```text
grok2api/api_v2.py
grok2api/features.py
grok2api/providers/base.py
grok2api/providers/openai/repository.py
grok2api/providers/openai/runtime.py
grok2api/domain/routing/router.py
grok2api/security/vault.py
grok2api/media/__init__.py
tests/test_expansion_routing.py
tests/test_openai_refresh_lock.py
tests/test_openai_repository.py
```

已实现或部分实现：

- `/admin/api/v2/openai/*` 账号/模型管理；
- `/openai/v1/models`、`/openai/v1/chat/completions`；
- OpenAI 账号 PostgreSQL 存储及凭据加密；
- Redis Refresh Token 分布式锁；
- cooldown 恢复；
- capability-aware OpenAI/Grok 模型路由；
- 同名跨 provider 模型冲突时要求显式选择；
- Feature Flag 与基础测试。

当前局限：

- OpenAI Runtime 目前是“向配置的 OpenAI-compatible upstream 转发”，不等同于完整 ChatGPT 注册和运行时；
- 当前 Vault 使用基于主密钥派生的 Fernet，是可用骨架，但尚未达到本文设计的 envelope encryption、key version rotation 和 reveal audit；
- `media` 仍为空骨架；
- Outlook、iCloud、Castle、实页 Captcha、Workflow Worker 和 Vue 尚未实现；
- 当前管理台仍是静态 HTML/CSS/JS，但已有深色青色极客视觉基础。

后续实现必须复用并完善这些代码，避免创建第二套重复 Provider、Vault 或路由系统。

### 1.2 品牌与技术标识分层

```text
产品展示名：OmniBridge AI Gateway
产品简称：OmniBridge
建议仓库：omnibridge-ai-gateway
现有 Python 包：grok2api（兼容期保留）
现有环境变量：GROK2API_*（兼容期保留）
新环境变量：OMNIBRIDGE_*
现有响应头：X-Grok2API-*（兼容期保留）
新响应头：X-OmniBridge-*
现有 Docker alias：grokcli-2api（兼容期保留）
新 Docker alias：omnibridge-api
```

品牌改名不能与代码包重构同时一次性完成。显示层先改名，技术标识采用双读/双写兼容后再逐步弃用旧名称。

## 2. 架构决策摘要

| 编号 | 决策 | 原因 |
|---|---|---|
| ADR-001 | 采用模块化单体，不立即拆成大量微服务 | 复用现有 FastAPI、降低部署复杂度 |
| ADR-002 | API、Worker、Scheduler 使用同一 Python 镜像、不同进程角色 | 共享领域代码，隔离运行负载 |
| ADR-003 | PostgreSQL 是权威数据源，Redis 只存队列、锁、租约和热状态 | 防止状态分裂和本地 JSON 回退 |
| ADR-004 | 使用 Redis Streams 或等价可靠队列 | 支持 ack、pending、claim 和崩溃恢复 |
| ADR-005 | Captcha、Castle、iCloud 为内部 sidecar | 隔离浏览器、Node 和 Apple 凭据 |
| ADR-006 | 统一 `/v1` 根据模型能力路由，同时保留 `/grok/v1`、`/openai/v1` | 兼容旧客户端并支持显式 provider |
| ADR-007 | 凭据使用 envelope encryption | 支持密钥轮换和数据库备份安全 |
| ADR-008 | 新 Vue 管理台先挂载 `/admin-v2` | 支持渐进迁移和快速回退 |
| ADR-009 | 现有 Grok 模块通过 adapter 接入，不一次性重写 | 降低生产迁移风险 |
| ADR-010 | 媒体文件不存 PostgreSQL bytea | 防止数据库膨胀，改用对象存储 |

## 3. 架构风格

采用以下组合：

```text
模块化单体 API
+ 同代码库后台 Worker
+ Redis 持久任务分发
+ PostgreSQL 权威状态
+ 浏览器/Apple/网络 Sidecar
+ 可插拔 Provider Adapter
```

不采用：

- 每个 provider 一个独立微服务；
- 将任务状态仅保存在线程内；
- 数据库失败时静默切换本地 JSON；
- API 进程直接运行长时间浏览器任务；
- 一次性替换现有 Grok 账号表和运行时。

## 4. 系统上下文

```mermaid
flowchart LR
    Client[OpenAI/Anthropic SDK] --> Gateway[OmniBridge AI Gateway]
    Web[Vue 3 管理台 / Web Chat] --> Gateway
    Admin[管理员] --> Web

    Gateway --> OpenAI[ChatGPT/OpenAI 上游]
    Gateway --> GrokSSO[Grok SSO Runtime]
    Gateway --> XaiOAuth[xAI CLI OAuth]
    Gateway --> Search[搜索 Provider]
    Gateway --> Storage[对象存储/WebDAV/R2]

    Gateway --> Workflow[后台任务系统]
    Workflow --> Captcha[实页 Captcha Solver]
    Workflow --> Castle[Castle SDK Runner]
    Workflow --> ICloud[iCloud Privacy Mail]
    Workflow --> Mail[其他邮箱 Provider]
    Workflow --> Proxy[WARP/代理组/Privoxy]

    Gateway --> Sub2API[Sub2API/NovaApi]
    Gateway --> CPA[CLIProxyAPI/CPA]
```

## 5. 容器部署拓扑

### 5.1 标准生产拓扑

```mermaid
flowchart TB
    Internet((Client)) --> ReverseProxy[Nginx/Caddy]
    ReverseProxy --> API1[api-1 :3000]
    ReverseProxy --> API2[api-2 :3000 可选]

    API1 --> PG[(PostgreSQL)]
    API2 --> PG
    API1 --> Redis[(Redis)]
    API2 --> Redis

    Worker[general-worker] --> PG
    Worker --> Redis
    RegWorker[registration-worker] --> PG
    RegWorker --> Redis
    MediaWorker[media-worker] --> PG
    MediaWorker --> Redis
    Scheduler[scheduler] --> PG
    Scheduler --> Redis

    RegWorker --> Captcha[captcha-solver :8877]
    RegWorker --> Castle[castle-runner :8890]
    RegWorker --> ICloud[icloud-privacy-mail :8787]
    RegWorker --> Privoxy[privoxy :8118]
    Privoxy --> Warp[warp-proxy :1080]

    API1 --> ObjectStorage[(Local/WebDAV/S3/R2)]
    MediaWorker --> ObjectStorage
    FileWorker[file-worker] --> ObjectStorage
    FileWorker --> PG
    FileWorker --> Redis

    Flare[flaresolverr :8191] --> Privoxy
    Worker --> Flare
```

### 5.2 Compose 服务建议

```yaml
services:
  api:
    image: grokcli-2api:local
    command: ["python", "-m", "grok2api.entrypoints.api"]

  worker:
    image: grokcli-2api:local
    command: ["python", "-m", "grok2api.entrypoints.worker", "--queues", "default,oauth,delivery"]

  registration-worker:
    image: grokcli-2api:local
    command: ["python", "-m", "grok2api.entrypoints.worker", "--queues", "registration,mail"]

  media-worker:
    image: grokcli-2api:local
    command: ["python", "-m", "grok2api.entrypoints.worker", "--queues", "image,video,audio"]

  file-worker:
    image: grokcli-2api:local
    command: ["python", "-m", "grok2api.entrypoints.worker", "--queues", "file,rag,ppt,psd"]

  scheduler:
    image: grokcli-2api:local
    command: ["python", "-m", "grok2api.entrypoints.scheduler"]

  postgres:
    image: postgres:16-alpine

  redis:
    image: redis:7-alpine

  captcha-solver:
    profiles: ["realpage-captcha"]

  ohmycaptcha:
    build:
      # bundled 默认 ./sidecars/ohmycaptcha；sibling 使用 ../ohmycaptcha；
      # custom 可传任意目录。相对路径以 Compose 项目根为基准。
      context: ${OMNIBRIDGE_OHMYCAPTCHA_BUILD_CONTEXT:-./sidecars/ohmycaptcha}
    image: ${OMNIBRIDGE_OHMYCAPTCHA_IMAGE:-omnibridge/ohmycaptcha:0b543d5}
    profiles: ["ohmycaptcha"]
    environment:
      CLIENT_KEY_FILE: /run/secrets/ohmycaptcha_client_key
      SERVER_PORT: "8000"
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:8000/api/v1/health"]
    read_only: true
    tmpfs:
      - /tmp

  castle-runner:
    profiles: ["registration"]

  icloud-privacy-mail:
    profiles: ["icloud"]

  warp-proxy:
    profiles: ["warp"]

  privoxy:
    profiles: ["warp"]

  flaresolverr:
    profiles: ["clearance"]
```

### 5.3 网络划分

建议创建：

```text
frontend-network   # 反向代理到 API
backend-network    # API、Worker、PG、Redis
solver-network     # registration-worker、Captcha、Castle
mail-network       # registration-worker、iCloud
proxy-network      # Worker、WARP、Privoxy、FlareSolverr
sub2api-network    # API/Worker 与 Sub2API/NovaApi
```

规则：

- PostgreSQL 和 Redis 只加入 backend-network；
- Captcha、OhMyCaptcha、Castle、iCloud 不加入 frontend-network；
- Solver 和管理端口不映射公网；
- API 不直接访问 Docker Socket；
- sidecar 通过内部 Token 认证。

## 6. 代码仓库结构

```text
grokcli-2api/
├── grok2api/
│   ├── entrypoints/
│   │   ├── api.py
│   │   ├── worker.py
│   │   └── scheduler.py
│   ├── api/
│   │   ├── public/
│   │   ├── admin/
│   │   └── internal/
│   ├── domain/
│   │   ├── accounts/
│   │   ├── models/
│   │   ├── routing/
│   │   ├── usage/
│   │   ├── workflows/
│   │   └── credentials/
│   ├── providers/
│   │   ├── base.py
│   │   ├── openai/
│   │   ├── grok_sso/
│   │   ├── xai_oauth/
│   │   ├── search/
│   │   ├── storage/
│   │   └── notifications/
│   ├── registration/
│   │   ├── openai/
│   │   ├── grok/
│   │   ├── captcha/
│   │   ├── castle/
│   │   └── mail/
│   ├── media/
│   │   ├── images/
│   │   ├── videos/
│   │   └── audio/
│   ├── files/
│   │   ├── parsing/
│   │   ├── rag/
│   │   ├── ppt/
│   │   └── psd/
│   ├── workflows/
│   ├── security/
│   ├── observability/
│   └── store/
├── sidecars/
│   ├── captcha-solver/
│   ├── ohmycaptcha/
│   │   ├── LICENSE
│   │   ├── UPSTREAM.md
│   │   ├── Dockerfile
│   │   ├── src/
│   │   └── patches/
│   ├── castle-runner/
│   └── icloud-privacy-mail/
├── web-vue/
├── migrations/
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── contract/
│   └── e2e/
└── deploy/
```

### 6.1 现有代码迁移映射

| 现有模块 | 目标位置 | 策略 |
|---|---|---|
| `grok2api/upstream/grok_build_adapter.py` | `registration/grok/legacy_adapter.py` | 保留兼容，逐步拆分 |
| `grok-build-auth/xconsole_client` | `registration/grok/protocol/` | 包装为 provider，不立即复制重写 |
| `turnstile-solver/` | `sidecars/captcha-solver/legacy/` | 保留 local_legacy |
| `grok2api/upstream/moemail.py` | `registration/mail/providers/` | 拆成独立 provider |
| `grok2api/upstream/sub2api_client.py` | `providers/delivery/sub2api.py` | 保持接口兼容 |
| `grok2api/pool/` | `domain/accounts/` | 增加 provider 维度 |
| `grok2api/store/` | 保留并扩展 | 继续 PostgreSQL/Redis |
| `static/admin/` | legacy 管理台 | Vue 稳定前保留 |

## 7. 领域模块边界

### 7.1 Account Domain

负责：

- 账号身份与 provider 分类；
- Token、SSO 和 Cookie 引用；
- 分组、标签和权重；
- 健康、额度、冷却和禁用；
- 账号选择和粘性；
- 生命周期审计。

不负责：

- 直接发起媒体任务；
- 保存秘密明文；
- 邮箱领取；
- Captcha 求解。

### 7.2 Provider Runtime

每个 provider 实现统一能力接口：

```python
class AIProvider(Protocol):
    name: str

    async def list_models(self) -> list[ModelSpec]: ...
    async def chat(self, ctx: RequestContext, request: ChatRequest) -> ChatResult: ...
    async def responses(self, ctx: RequestContext, request: ResponsesRequest) -> ResponseResult: ...
    async def messages(self, ctx: RequestContext, request: MessagesRequest) -> MessageResult: ...
    async def generate_image(self, ctx: RequestContext, request: ImageRequest) -> MediaResult: ...
    async def edit_image(self, ctx: RequestContext, request: ImageEditRequest) -> MediaResult: ...
    async def create_video(self, ctx: RequestContext, request: VideoRequest) -> TaskRef: ...
    async def transcribe(self, ctx: RequestContext, request: AudioRequest) -> AudioResult: ...
```

provider 可以声明不支持的能力，路由器不得调用未声明能力。

### 7.3 Registration Domain

负责：

- 邮箱租约；
- 注册 HTTP Session；
- 代理 sticky lease；
- Castle、Captcha；
- 验证码；
- 账号创建；
- OAuth 授权；
- 本地持久化；
- 外部投递。

每个阶段都是独立 workflow step，保存输入摘要和输出引用。

### 7.4 Workflow Domain

负责：

- Job 创建；
- 队列分发；
- step 状态；
- heartbeat 和 lease；
- 重试和死信；
- 取消；
- 事件订阅；
- 幂等。

### 7.5 Media/File Domain

负责：

- 媒体任务；
- 文件解析；
- 对象存储；
- 元数据和标签；
- 生命周期；
- 知识库索引；
- PPT/PSD 结果。

## 8. 统一模型目录

### 8.1 ModelSpec

```python
@dataclass
class ModelSpec:
    id: str
    provider: str
    upstream_id: str
    display_name: str
    capabilities: set[str]
    context_window: int | None
    max_output_tokens: int | None
    supports_stream: bool
    supports_tools: bool
    supports_vision: bool
    supports_search: bool
    supports_reasoning: bool
    enabled: bool
    priority: int
    metadata: dict
```

能力枚举：

```text
chat
responses
messages
vision
tools
search
reasoning
image_generation
image_edit
video_generation
speech_to_text
text_to_speech
embeddings
files
```

### 8.2 模型路由流程

```mermaid
sequenceDiagram
    participant C as Client
    participant G as API Gateway
    participant R as Model Router
    participant A as Account Selector
    participant P as Provider
    participant U as Usage/Audit

    C->>G: POST /v1/chat/completions
    G->>R: model + request capabilities + identity
    R->>R: resolve alias/policy/provider
    R->>A: select eligible account
    A-->>R: account lease
    R->>P: normalized request
    P-->>R: stream/result
    R->>U: usage + latency + route decision
    R-->>G: normalized response
    G-->>C: OpenAI-compatible response
```

### 8.3 路由优先级

1. 显式路径 provider：`/grok/v1` 或 `/openai/v1`；
2. API Key/项目策略；
3. 模型别名绑定；
4. 模型目录 provider；
5. 能力匹配；
6. 健康、额度、延迟、成本权重；
7. fallback 策略。

禁止只通过模型名称包含 `grok` 或 `gpt` 作为唯一判断。

## 9. 账号选择架构

### 9.1 选择过程

```text
读取候选账号 ID
→ 批量读取 PostgreSQL 状态缓存/Redis 热状态
→ 过滤 provider/platform/capability
→ 过滤 disabled/cooldown/quota/model-block
→ 应用项目/API Key 绑定
→ 应用 conversation affinity
→ 按策略排序
→ 创建短期 account lease
→ 返回 provider account context
```

### 9.2 Account Lease

Redis key：

```text
g2a:lease:account:{account_id}:{request_id}
```

包含：

```json
{
  "request_id": "req_xxx",
  "account_id": "acc_xxx",
  "provider": "openai",
  "worker_id": "api-1",
  "expires_at": 0
}
```

用于并发限制，不替代 PostgreSQL 状态。

### 9.3 Token 刷新锁

```text
g2a:lock:token-refresh:{account_id}
```

- 使用带 owner token 的分布式锁；
- 续期过程定期 renew；
- 仅 owner 可以释放；
- 刷新成功后原子更新加密 Token 和 expires_at；
- 其他 Worker 等待短时间后重新读取，不重复刷新。

## 10. OpenAI/ChatGPT Provider 架构

### 10.1 子模块

```text
providers/openai/
├── account_adapter.py
├── auth.py
├── token_refresh.py
├── models.py
├── chat.py
├── responses.py
├── images.py
├── audio.py
├── files.py
└── errors.py
```

### 10.2 账号来源归一

所有来源转换为 `ProviderAccount`：

```text
oauth_import
protocol_registration
device_code
sub2api_import
cpa_import
manual_json
```

来源只写 metadata，不影响运行时统一接口。

### 10.3 Chat 请求处理

- 入站 OpenAI schema 校验；
- 内容策略；
- 模型路由；
- 账号租约；
- provider request 转换；
- 流式事件归一；
- usage 归一；
- 错误分类；
- 账号健康反馈；
- 审计和 metrics。

## 11. Grok Provider 兼容架构

### 11.1 双运行时

```text
grok_sso  → 现有 cookie/SSO Runtime
grok_oauth → xAI CLI OAuth Runtime
```

统一模型目录可以同时暴露二者，但账号和 Token 存储分开。

### 11.2 现有兼容层

第一阶段保留：

- 当前 `/v1/chat/completions` 实现；
- 当前账号池；
- 当前 Token 维护；
- 当前模型健康；
- 当前 Sub2API Client。

新增路由器通过 `LegacyGrokProviderAdapter` 调用现有代码，测试稳定后再拆分内部实现。

## 12. 持久工作流架构

### 12.1 数据与队列职责

| 组件 | 职责 |
|---|---|
| PostgreSQL `workflow_jobs` | Job 权威状态和最终结果 |
| PostgreSQL `workflow_events` | 持久事件和审计 |
| Redis Stream | 待执行消息和 consumer group |
| Redis lease | Worker heartbeat 和执行所有权 |
| SSE Pub/Sub | 实时 UI 更新，可丢失 |
| Dead Letter Stream | 超过重试上限的任务 |

### 12.2 Job 状态机

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> leased
    leased --> running
    running --> waiting_external
    waiting_external --> running
    running --> completed
    running --> retry_wait
    retry_wait --> queued
    running --> failed
    running --> cancel_requested
    cancel_requested --> cancelled
    leased --> queued: lease expired
    failed --> dead_letter: retry exhausted
```

### 12.3 Workflow Job 字段

```text
id
job_type
queue
status
priority
idempotency_key
owner_user_id
project_id
payload_encrypted_or_redacted
result_reference
current_step
progress_current
progress_total
attempt
max_attempts
next_run_at
lease_owner
lease_expires_at
cancel_requested
last_error_code
last_error_redacted
created_at
updated_at
finished_at
```

### 12.4 Worker 处理协议

1. 从 consumer group 读取消息；
2. PostgreSQL 条件更新 `queued → leased`；
3. 写 lease owner 和 heartbeat；
4. 执行 step；
5. 每个有副作用的 step 使用独立 idempotency key；
6. 更新 PostgreSQL 后再 ACK Redis；
7. 失败时按错误策略进入 retry_wait 或 dead-letter；
8. Worker 崩溃后 reclaimer 接管 pending message。

### 12.5 取消

取消信号同时写入：

- PostgreSQL `cancel_requested=true`；
- Redis cancel key；
- Pub/Sub 即时通知。

Worker 在以下点检查：

- HTTP 重试前；
- 邮箱轮询每次循环；
- Captcha 轮询；
- 浏览器 pre-action；
- 视频轮询；
- 文件处理阶段边界。

## 13. 注册工作流

### 13.1 Grok 注册 Saga

```mermaid
sequenceDiagram
    participant W as Registration Worker
    participant M as Mail Orchestrator
    participant P as Proxy Manager
    participant C as Castle Runner
    participant T as Turnstile Solver
    participant X as accounts.x.ai
    participant DB as PostgreSQL
    participant O as OAuth Worker
    participant D as Delivery Worker

    W->>M: acquire mailbox lease
    W->>P: acquire sticky proxy lease
    W->>X: bootstrap/signup metadata
    W->>C: create Castle token with proxy
    W->>X: send email code
    W->>M: wait code
    W->>T: solve real-page Turnstile with same proxy
    W->>X: verify code + create account
    W->>DB: persist SSO/account atomically
    W->>O: enqueue Device OAuth
    O->>DB: persist encrypted OAuth tokens
    O->>D: enqueue configured deliveries
    D->>D: Sub2API/NovaApi/CPA
```

### 13.2 补偿动作

| 阶段 | 失败补偿 |
|---|---|
| 邮箱创建 | 释放 lease 或标记 provider 失败 |
| Castle | 释放浏览器资源，保留邮箱短租约 |
| Captcha | 释放浏览器，按策略重试或切 provider |
| 邮箱验证码 | 根据错误释放、冷却或消费邮箱 |
| 创建账号未知 | 保存 submission_unknown 快照，不自动重复提交 |
| SSO 提取失败 | 保存邮箱/密码/响应引用，进入人工恢复 |
| OAuth 失败 | 保留 SSO 账号，可独立重试 OAuth |
| 外部投递失败 | 本地账号不回滚，创建 delivery retry |

### 13.3 OpenAI 注册 Saga

OpenAI 注册实现独立 workflow，但复用：

- Mailbox Lease；
- Proxy Lease；
- Captcha Provider；
- Credential Vault；
- Account Store；
- Delivery Worker。

不得把 OpenAI 状态机硬编码进 Grok adapter。

## 14. Captcha 与 Castle 架构

### 14.1 Captcha Provider

```python
class CaptchaProvider(Protocol):
    async def health(self) -> HealthResult: ...
    async def solve_turnstile(self, request: TurnstileRequest) -> CaptchaResult: ...
    async def cancel(self, task_id: str) -> None: ...
```

provider：

```text
local_legacy     127.0.0.1:5072 createTask/getTaskResult
local_realpage   captcha-solver:8877 /solve
ohmycaptcha_local ohmycaptcha:8000 createTask/getTaskResult
yescaptcha       createTask/getTaskResult
2captcha         createTask/getTaskResult
custom           configurable paths/headers
```

### 14.2 CaptchaResult

```text
task_id
token
provider
method
proxy_fingerprint
user_agent
created_at
expires_at
elapsed_ms
metadata_redacted
```

Token 只在内存和必要 workflow step 中存在，不持久化完整值。

### 14.3 实页 Solver 内部

```text
FastAPI Server
→ URL/SSRF Validator
→ Concurrency Queue
→ Browser Context Factory
→ Proxy Binding
→ Real Page Navigator
→ Turnstile Renderer
→ Humanized Click
→ Callback Collector
→ Browser Cleanup
```

### 14.4 OhMyCaptcha Local Provider

OhMyCaptcha 作为独立内部 sidecar：

```text
registration-worker
→ Captcha Policy Router
→ ohmycaptcha:8000
→ /createTask
→ /getTaskResult
```

配置模型：

```text
provider_id=ohmycaptcha_local
base_url=http://ohmycaptcha:8000
client_key_ref=secret://captcha/ohmycaptcha/client-key
request_timeout
solve_timeout
poll_interval
max_concurrency
queue_limit
site_capabilities
proxy_mode=request|service|none
```

`client_key_ref` 只保存 Vault reference；Worker reveal 后仅在内部请求中短暂使用。

#### 14.4.1 内置源码决策

```text
review_source=<local-checkout-used-for-design-review>  # 不进入运行配置
upstream=https://github.com/shenhao-stu/ohmycaptcha
upstream_commit=0b543d5436700fa3455e634583e2642a8a64159f
license=MIT
bundled_path=${PROJECT_ROOT}/sidecars/ohmycaptcha
sibling_path=${PROJECT_ROOT}/../ohmycaptcha
runtime=separate-sidecar
```

Source Resolver：

```python
class OhMyCaptchaSourceResolver:
    def resolve(self, project_root: Path, config: SourceConfig) -> ResolvedSource:
        # bundled -> project_root / "sidecars/ohmycaptcha"
        # sibling -> project_root.parent / "ohmycaptcha"
        # custom  -> configured path, relative paths resolved from project_root
        # image   -> no source path
        ...
```

来源模式：

```text
bundled  默认，主仓库内置源码
sibling  用户克隆到 OmniBridge 同级 ../ohmycaptcha
custom   OMNIBRIDGE_OHMYCAPTCHA_SOURCE_DIR
image    OMNIBRIDGE_OHMYCAPTCHA_IMAGE
```

无论项目安装在哪个目录，sibling 都由 `project_root.parent / "ohmycaptcha"` 计算，不依赖用户 HOME 或固定绝对路径。

导入/解析策略：

- bundled 使用固定提交源码到 `sidecars/ohmycaptcha/`；
- sibling/custom 不把源码复制进运行容器挂载，而只作为受控 Docker build context；
- image 模式跳过源码解析，验证镜像 digest/tag；
- 原 MIT `LICENSE` 随 bundled 源码保留；
- `UPSTREAM.md` 记录上游提交、本地 patch、同步命令和差异；
- 主仓库提供生产 Dockerfile 或 build overlay；
- 更新上游时先运行 API contract、19 类 task registry、Turnstile canary 和安全测试；
- OhMyCaptcha 不与 OmniBridge Python 包直接 import，共享仅限 HTTP schema；
- 内置表示“源码和镜像构建随主仓库”，不表示与 API 运行在同一进程；
- 运行时始终使用 Docker DNS `http://ohmycaptcha:8000`，不感知宿主机源码路径。

Setup Script：

```text
scripts/setup-ohmycaptcha.sh
├── --mode bundled|sibling|custom|image
├── --dir PATH
├── --check
├── --update
└── --expected-commit SHA
```

脚本从自身定位 `PROJECT_ROOT`，校验 git origin、commit、LICENSE、入口和依赖；绝不硬编码用户名、HOME 或 `/home/aoterniu`。

当前基线事实：

- API 为 `/createTask`、`/getTaskResult`、`/getBalance`、`/api/v1/health`；
- 支持 19 种任务类型；
- TaskManager 为进程内内存队列，TTL 10 分钟；
- Playwright 浏览器为共享 Browser + 每任务 Context；
- 当前 Turnstile task schema 和 Browser Context 没有请求级 proxy；
- 当前源码没有标准根目录 Compose，仅有 `Dockerfile.render`；
- 外层 Workflow 必须把 sidecar 重启视为可分类 attempt failure。

#### 14.4.2 健康模型

```text
process_health     HTTP /api/v1/health
protocol_health    createTask/getTaskResult contract
site_health        xAI/OpenAI/other canary or recent production window
capacity_health    workers/queue/inflight
```

最终健康状态取最差维度。HTTP 200 不能把无法解 xAI Turnstile 的 provider 标记为 xAI-ready。

按站点维护：

```text
success_rate_5m
success_rate_1h
p50_ms
p95_ms
consecutive_failures
circuit_state
last_success_at
last_error_code
```

#### 14.4.3 Policy Router

```python
class CaptchaPolicyRouter:
    async def solve(self, request: TurnstileRequest, policy: CaptchaPolicy) -> CaptchaResult:
        ...
```

Policy Router：

- 根据目标站点、任务类型、Proxy Lease、成功率和熔断状态选 provider；
- 支持 OhMyCaptcha 为 primary 或 fallback；
- 每次 fallback 创建新的 attempt，并关联同一 workflow step；
- token 为空、超时、unsolvable、provider down 分别分类；
- 已获得 token 后立即停止后续 provider；
- 不把 OhMyCaptcha endpoint 写入通用 YesCaptcha 环境变量作为唯一配置，避免 provider 身份和指标混淆。

#### 14.4.4 Proxy Alignment

- 当前上游提交尚无请求级 proxy，内置 patch 必须扩展 task model、solver method 和 `browser.new_context(proxy=...)`；
- `proxy_mode=request`：在 task 中传当前 Proxy Lease；
- `proxy_mode=service`：OhMyCaptcha 使用预配置代理池，并把出口指纹返回给 Router；
- `proxy_mode=none`：明确记录与注册出口不一致；
- 需要同 IP 的注册策略只能选择已验证 `proxy_alignment=true` 的 provider。

#### 14.4.5 网络与秘密

- 只加入 solver-network；
- 默认不映射宿主机端口；
- API 主进程不能直接访问，只允许 registration-worker；
- client key 从 Docker Secret/KMS/Vault 注入；
- `/logs`、metrics 和 task result 统一脱敏；
- 设置 CPU/内存/PID 和队列上限；
- 容器重启不应丢失 PostgreSQL 中的 workflow attempt 状态。

### 14.5 Castle Runner

建议独立 Node sidecar：

```text
POST /v1/castle/token
GET  /health
```

请求：

```json
{
  "page_url": "https://accounts.x.ai/sign-up",
  "publishable_key": "reference-to-config",
  "proxy_lease_id": "proxy_123",
  "user_agent": "...",
  "timeout_ms": 20000
}
```

响应不记录完整 token 日志。

Castle Runner 与 Captcha Solver 从 Proxy Manager 获取相同 lease，而不是各自随机选代理。

## 15. 邮箱架构

### 15.1 Mail Orchestrator

```mermaid
flowchart LR
    Reg[Registration Workflow] --> Orchestrator[Mail Orchestrator]
    Orchestrator --> Policy[Provider Policy]
    Policy --> CF[CFMail]
    Policy --> GPT[GPTMail]
    Policy --> YYDS[YYDS]
    Policy --> MOE[MoeMail]
    Policy --> Outlook[Outlook Token]
    Policy --> ICloud[iCloud Sidecar]
    Orchestrator --> Lease[(Mailbox Lease)]
    Orchestrator --> Health[(Provider Health)]
```

### 15.2 Provider 接口

```python
class MailProvider(Protocol):
    async def health(self) -> MailHealth: ...
    async def acquire(self, request: MailboxRequest) -> Mailbox: ...
    async def wait_code(self, mailbox: Mailbox, query: CodeQuery) -> CodeResult: ...
    async def commit(self, mailbox: Mailbox, result: MailCommit) -> None: ...
    async def release(self, mailbox: Mailbox, reason: str) -> None: ...
```

### 15.3 Mailbox Lease 状态

```mermaid
stateDiagram-v2
    available --> leased
    leased --> used
    leased --> available: safe release
    leased --> cooling: retryable failure
    leased --> invalid: credential/domain failure
    cooling --> available: cooldown expired
```

### 15.4 Outlook Token Provider

内部组件：

```text
Credential Importer
Token Refresher
Graph Mail Reader
IMAP OAuth Reader
Alias Manager
Mailbox Lease Adapter
Credential State Manager
Tenant Provisioning Adapter
Mailbox Readiness Probe
Pool Enrollment Service
```

凭据状态：

```text
provisioning
available
in_use
used
failed
token_invalid
login_required
rate_limited
provisioned_not_pooled
disabled
```

Graph 和 IMAP 错误必须映射为统一错误码，但保留 provider 原始错误的脱敏摘要。

#### 15.4.1 两种接入模式

`Outlook Token Provider` 是统一抽象，不表示 Microsoft 365 组织邮箱与 Outlook.com 个人邮箱是相同账号体系：

| 类型 | 身份系统与邮箱后端 | 是否可官方批量创建 | 读信通道 | 主要限制 |
|---|---|---|---|---|
| Microsoft 365/Entra 组织邮箱 | Entra ID + Exchange Online | 是；Graph 创建用户后还需分配有效 Exchange Online License 并等待 mailbox ready | Graph delegated/app-only（受限范围）或 `outlook.office365.com` IMAP XOAUTH2 | tenant 管理授权、许可证、Application Access Policy/等价范围限制 |
| Outlook.com/Hotmail 个人邮箱 | Microsoft consumer account + Outlook.com | 否；只接入用户已有账号 | Graph delegated 或 `outlook.live.com` IMAP XOAUTH2 | OAuth 2.0 + PKCE、消费者 tenant、用户明确授权 |
| Outlook Desktop/Web | 客户端/界面 | 不适用 | 不是独立 Provider | 不作为批量供应边界 |

统一取码流程不依赖 Gmail 转发：邮件直接进入对应的 Exchange Online 或 Outlook.com 邮箱，Channel Router 默认优先 Graph Mail API，并只在 scope/audience/capability 与错误类型允许时回退 IMAP OAuth2。

```text
Personal Import
  用户已有 Outlook.com/Hotmail
  → 批量凭据导入或交互 OAuth
  → delegated token
  → 邮箱池

Tenant Provisioning
  Microsoft 365/Entra 管理员授权
  → Graph 创建组织用户
  → 可选 License/Group
  → 邮箱就绪检查
  → delegated 或受限 app-only 读信
  → 邮箱池
```

个人消费者账号不进入自动创建 workflow；系统不实现绕过 Captcha、手机验证或微软风控的批量注册。

#### 15.4.2 TenantProvisioningProvider

```python
class TenantProvisioningProvider(Protocol):
    async def validate_tenant(self, profile: ProvisioningProfile) -> TenantValidation: ...
    async def preview(self, request: ProvisioningRequest) -> list[PlannedIdentity]: ...
    async def create_user(self, item: ProvisioningItem) -> ProvisionedIdentity: ...
    async def assign_licenses(self, identity: ProvisionedIdentity, sku_ids: list[str]) -> None: ...
    async def add_groups(self, identity: ProvisionedIdentity, group_ids: list[str]) -> None: ...
    async def probe_mailbox(self, identity: ProvisionedIdentity) -> MailboxReadiness: ...
```

实现仅允许 Microsoft Graph/Entra 官方管理接口。

#### 15.4.3 批量供应工作流

```mermaid
sequenceDiagram
    participant A as Admin/Vue
    participant API as Admin API
    participant W as Provisioning Worker
    participant G as Microsoft Graph
    participant V as Credential Vault
    participant P as Outlook Pool
    participant DB as PostgreSQL

    A->>API: preview tenant/domain/template/count
    API->>G: validate permissions/domain/SKU
    API-->>A: dry-run identities and warnings
    A->>API: confirm + create job
    API->>DB: persist job/items/idempotency keys
    W->>DB: lease one provisioning item
    W->>G: create organization user
    G-->>W: object id + UPN
    W->>G: assign license/group (optional)
    W->>G: probe mailbox readiness
    W->>V: seal initial password/token/certificate ref
    W->>P: enroll mailbox atomically
    P->>DB: credential + mailbox + pool membership
    W->>DB: item completed
```

#### 15.4.4 幂等与故障恢复

- Job idempotency：`tenant_id + verified_domain + profile_id + request_key`；
- Item idempotency：`tenant_id + normalized_upn`；
- 创建前查询 UPN 是否存在；
- Graph 创建成功后立即保存 object id，再执行 License 和入池；
- `provisioned_not_pooled` 只重试就绪检查和入池，不再次创建用户；
- 默认不自动删除 Graph 已创建用户；
- 每个 step 独立 retry policy；
- 初始密码只在 Worker 内存和 Vault seal 过程中出现；
- Graph app-only 权限必须通过 Application Access Policy 或等价机制限制邮箱范围。

#### 15.4.5 数据模型

```text
outlook_tenants
outlook_provisioning_profiles
outlook_provisioning_jobs
outlook_provisioning_items
mail_credentials
mailboxes
mailbox_pool_memberships
```

`outlook_provisioning_items` 保存 Graph object id、UPN、step、状态和脱敏错误，不保存初始密码明文。

#### 15.4.6 OAuth Token 工具架构

```text
Vue OAuth Wizard
→ OAuth Flow Service
→ Redis PKCE/State Session
→ Microsoft Authorize Endpoint
→ Callback/Manual Redirect Parser
→ Token Exchange
→ Audience/Scope/Tenant Validator
→ Credential Vault
→ Pool Enrollment
```

OAuth Flow Service：

- 为每次授权生成 state、PKCE verifier/challenge；
- flow 状态保存在 Redis，TTL 10–15 分钟；
- 支持本地自动 callback 和远程手动粘贴 redirect URL；
- Graph 和 IMAP 使用独立 scope preset；
- Token 保存前执行最小权限、audience、账号类型和 refresh 测试；
- 错误转换为稳定错误码和配置建议；
- flow 完成或失败后删除 verifier、code 和临时状态。

#### 15.4.7 Graph/IMAP Channel Router

```python
class MailReadChannel(Protocol):
    name: str
    async def probe(self, credential_ref: str) -> ChannelCapability: ...
    async def list_messages(self, mailbox: Mailbox, query: MessageQuery) -> list[Message]: ...
    async def get_message(self, mailbox: Mailbox, message_id: str) -> Message: ...
```

路由器输入：

```text
account_type
credential audience/scope
last_successful_channel
channel cooldown
requested folder
message query
```

路由器输出：

```text
graph
imap_office365
imap_live
```

Channel capability 缓存存 PostgreSQL，Redis 保存短期故障冷却。Graph 瞬时网络错误不应永久切换；scope/audience 不匹配可以切换到已验证的另一通道。

#### 15.4.8 项目隔离邮箱池

```mermaid
sequenceDiagram
    participant C as Caller/Extension
    participant API as External Mail API
    participant P as Pool Service
    participant DB as PostgreSQL
    participant M as Mail Provider

    C->>API: claim(project_key, caller_id, task_id)
    API->>P: idempotent claim
    P->>DB: exclude same-project success history
    P->>DB: lease available mailbox FOR UPDATE SKIP LOCKED
    alt pool empty and policy permits
        P->>M: provision/create mailbox
        M-->>P: mailbox
        P->>DB: insert + lease
    end
    P-->>C: lease token + masked descriptor
    C->>API: verification(lease token)
    API-->>C: code/link
    C->>API: complete(success|failure)
    API->>P: transition + project history
```

长期邮箱成功后可回到 available，但写入 `mailbox_project_success`，同项目后续领取时排除。临时邮箱保持一次性销毁/used 策略。

#### 15.4.9 验证码提取引擎

```text
Message Normalizer
→ MIME/Text/HTML Decoder
→ Sender/Time/UID Filter
→ Group Regex Rules
→ Generic Code/Link Rules
→ Confidence Evaluator
→ Optional AI Fallback
→ Result Shaper(code|link)
→ Extraction Metrics
```

固定结果契约：

```json
{
  "verification_code": null,
  "verification_link": null,
  "confidence": 0.0,
  "source": "rule|group_rule|ai",
  "message_id": "...",
  "received_at": "...",
  "reason": "redacted"
}
```

不把完整邮件正文发送给 AI，除非管理员明确配置且经过最小化/脱敏策略。

#### 15.4.10 Mail Provider Plugin Host

插件采用 manifest + JSON Schema + 受限执行器：

```text
plugins/mail/{provider}/manifest.json
plugins/mail/{provider}/provider.py
plugins/mail/{provider}/schema.json
```

Plugin Host 负责：

- 版本和兼容性校验；
- hash/签名；
- 配置 schema；
- 超时和取消；
- provider contract test；
- 进程隔离；
- 日志脱敏；
- 启停和健康。

插件只通过 contract 访问系统，不直接访问主数据库和 Vault master key。

#### 15.4.11 浏览器扩展与外部 API

扩展使用独立 `mail-pool` scope API Key，不使用管理员 session：

```text
Browser Extension
→ POST /api/v2/mail-pool/claim
→ GET verification/code/link
→ POST complete/release
```

安全：

- Manifest V3；
- 最小 host permissions；
- extension id allowlist；
- Key 保存到 extension storage，不注入网页 DOM；
- 后端限制 project、group、provider、IP 和速率；
- 所有调用写 request id 和 audit event。

### 15.5 iCloud Sidecar

内部模块：

```text
Apple SRP Auth
2FA Pending Session
Apple Account Client
iCloud Web Client
Session Keepalive
Privacy Mailbox Creator
IMAP Reader
Creation Scheduler
File Store / Migration
Internal HTTP API
```

主系统只保存：

- sidecar account reference；
- mailbox metadata；
- platform labels；
- workflow references。

Apple 密码、Cookie 和 IMAP App Password 优先留在 sidecar 加密存储，不在两个系统间反复传递。

#### 15.5.1 iCloud 应用专用密码输入流

```mermaid
sequenceDiagram
    participant U as User
    participant V as Vue Secret Form
    participant API as Admin API
    participant I as iCloud Sidecar
    participant IMAP as imap.mail.me.com
    participant Vault as Credential Vault

    U->>V: 输入 Apple 应用专用密码
    V->>API: TLS POST（仅本次提交）
    API->>I: test credential
    I->>IMAP: authenticate
    IMAP-->>I: success/failure
    alt success
        API->>Vault: seal password
        Vault-->>API: secret_ref
        API->>I: bind secret_ref/account
        API-->>V: configured=true + mask
    else failure
        API-->>V: 脱敏错误，不保存新密码
    end
```

架构约束：

- 密码来源只能是用户秘密输入、Docker Secret、受控环境变量或外部 KMS；
- 不允许源码、镜像、Compose、Markdown、默认配置或数据库 migration 包含真实密码；
- 前端输入使用 password field，禁止 localStorage/sessionStorage 持久化；
- GET 配置接口只返回 `configured`、`last_test_at`、`status` 和不可逆 mask；
- 更新采用 test-before-switch，测试失败不覆盖现有 secret_ref；
- 一个 Apple/iCloud 账号可绑定一个独立 secret_ref；
- sidecar 使用 secret_ref 请求短时 reveal，普通业务 API 不获取明文；
- 撤销后清理 secret_ref 并把 IMAP 状态置为 `login_required`。

#### 15.5.2 当前部署兼容

现有 `docker-compose.yml` 只有可选 `GMAIL_IMAP_USER/GMAIL_IMAP_PASS`，当前代码没有 iCloud provider。新增 iCloud 时必须使用独立变量/secret reference，禁止复用 Gmail 密码字段，也禁止把本次用户提供的具体密码写进配置或文档。

## 16. 稳定出口与 Proxy Manager

### 16.1 Proxy Manager 职责

- 节点导入和格式归一；
- 代理组；
- 健康检查；
- 并发计数；
- sticky lease；
- 故障反馈；
- 出口 IP 指纹；
- WARP/Privoxy 节点；
- 账号绑定。

### 16.2 Proxy Lease

```text
id
proxy_node_id
purpose
account_id
workflow_id
exit_ip
country
user_agent_hash
status
lease_owner
expires_at
created_at
```

### 16.3 出口一致性

注册 workflow 将 `proxy_lease_id` 传给：

- HTTP Session；
- Castle Runner；
- Captcha Solver；
- OAuth Worker；
- 首次账号 Probe。

sidecar 通过内部 API 使用 lease ID 查询代理 URL，避免敏感代理密码出现在普通任务 payload。

## 17. 媒体架构

### 17.1 异步媒体任务

```mermaid
sequenceDiagram
    participant C as Client
    participant API as API
    participant DB as PostgreSQL
    participant Q as Redis Stream
    participant W as Media Worker
    participant P as AI Provider
    participant S as Object Storage

    C->>API: POST /v1/videos
    API->>DB: create media_task
    API->>Q: enqueue task id
    API-->>C: task id + queued
    W->>Q: claim
    W->>P: create upstream task
    loop polling
        W->>P: query status
        W->>DB: update progress
    end
    W->>S: save output
    W->>DB: completed + asset id
    C->>API: GET /v1/videos/{id}
    API-->>C: status/result
```

### 17.2 MediaAsset

```text
id
owner_user_id
project_id
provider
model
kind=image|video|audio|document
storage_backend
storage_key
mime_type
size_bytes
sha256
width
height
duration_ms
prompt_encrypted_or_redacted
parameters_json
parent_asset_id
created_at
expires_at
deleted_at
```

### 17.3 Storage Provider

```python
class ObjectStorage(Protocol):
    async def put(self, stream, metadata) -> StoredObject: ...
    async def get(self, key, byte_range=None): ...
    async def delete(self, key): ...
    async def signed_url(self, key, ttl): ...
    async def health(self): ...
```

实现：

```text
local
webdav
s3
r2
```

## 18. 文件、RAG、PPT 和 PSD 架构

### 18.1 文件处理流水线

```text
上传
→ MIME/扩展名/大小校验
→ 安全扫描接口
→ 对象存储
→ 文本/媒体解析
→ OCR（需要时）
→ 分块
→ Embedding
→ 向量索引
→ 可检索
```

### 18.2 RAG 检索

```text
Query Rewrite
→ Keyword Search
→ Vector Search
→ Metadata Filter
→ Merge
→ Rerank
→ Context Builder
→ Model Request
→ Citation Mapper
```

### 18.3 向量存储

首选 PostgreSQL + pgvector，原因：

- 复用现有 PostgreSQL；
- 简化单机部署；
- 事务内维护文件和索引关系。

当数据量超过单库能力时，通过 `VectorStore` 接口接入外部数据库。

### 18.4 PPT/PSD 任务

PPT/PSD provider 只负责生成结构化编辑模型，渲染器负责输出文件：

```text
Prompt/References
→ Planning JSON
→ Slide/Layer Model
→ Asset Generation
→ File Renderer
→ Structural Validation
→ Preview
→ Object Storage
```

验收必须检查元素、文本或图层可编辑，不能只验证扩展名。

## 19. 搜索、工具与 Agent 架构

### 19.1 Search Provider

```python
class SearchProvider(Protocol):
    async def search(self, query, options) -> list[SearchHit]: ...
```

SearchHit：

```text
title
url
snippet
source
published_at
score
metadata
```

### 19.2 Tool Sandbox

工具执行分级：

| 等级 | 示例 | 执行策略 |
|---|---|---|
| L0 | 纯计算、格式转换 | API/Worker 内受限执行 |
| L1 | 外部只读 HTTP | Network policy + allowlist |
| L2 | 写外部系统 | 人工确认 + 幂等键 |
| L3 | 文件/代码执行 | 隔离容器，默认关闭 |

### 19.3 MCP Gateway

MCP 配置保存：

- server id；
- transport；
- command/URL；
- credential reference；
- allowed tools；
- timeout；
- enabled projects；
- health status。

禁止将任意 MCP command 直接交给宿主机 shell。

## 20. 用户、项目和权限架构

### 20.1 权限模型

```text
User
→ Membership
→ Project
→ Role
→ Permission
```

角色：

```text
super_admin
admin
operator
developer
auditor
viewer
```

权限示例：

```text
accounts.read
accounts.write
credentials.manage
registration.run
models.route.manage
media.generate
workflows.cancel
audit.read
system.update
```

### 20.2 Bootstrap Root 管理员

#### 全新安装

当 `users` 表为空时，由单实例 migration/bootstrap lock 创建：

```text
username=root
initial_password=OmniBridge
role=super_admin
must_change_password=true
status=active
```

默认值可以通过以下配置覆盖：

```text
OMNIBRIDGE_BOOTSTRAP_ADMIN_USERNAME=root
OMNIBRIDGE_BOOTSTRAP_ADMIN_PASSWORD_FILE=/run/secrets/bootstrap_admin_password
```

如果没有 password secret，才使用全新安装默认密码 `OmniBridge`。

#### 已有安装升级

当前实现没有管理员用户名，密码 hash 保存在 settings store。迁移流程：

```text
读取现有 admin_password_hash/admin_password_salt
→ 创建 users(username=root, must_change_password=false)
→ 把现有 hash 算法和参数保存到 password credential
→ 登录成功后按需升级到新密码 hash
→ 保留旧 login API 兼容层
```

不得把现有管理员密码重置为 `OmniBridge`。

#### 登录策略

- 新接口要求 username + password；
- 旧接口缺少 username 时映射为 root；
- 使用默认密码首次登录后 session 标记 `password_change_required`；
- 改密前访问其他管理 API 返回 `403 password_change_required`；
- 默认密码登录、失败、锁定、改密写审计；
- 支持失败次数限制、指数退避和可选 MFA；
- 唯一 super_admin 不允许删除或降级；
- 密码采用 Argon2id，迁移期兼容现有 PBKDF2 hash 并在成功登录时升级。

### 20.3 API Key

API Key 绑定：

- user；
- project；
- scopes；
- model allowlist；
- quota；
- expires_at；
- IP restrictions；
- rate limit。

数据库只保存 Key hash 和可识别前缀。

## 21. 凭据保险库

### 21.1 Envelope Encryption

```mermaid
flowchart LR
    Master[Master Key / KMS] --> KEK[Key Encryption Key]
    KEK --> DEK[Encrypted Data Key]
    DEK --> Secret[Encrypted Credential]
    DB[(PostgreSQL)] --- DEK
    DB --- Secret
```

建议算法：

- AES-256-GCM 或 ChaCha20-Poly1305；
- 每条秘密独立随机 nonce；
- AAD 包含 credential id、type 和 owner；
- 密文记录 key version。

### 21.2 凭据访问

只有领域服务通过 `CredentialVault` 获取短时明文：

```python
with vault.reveal(secret_ref, purpose="token_refresh") as value:
    refresh(value)
```

要求：

- 明文不写日志；
- 不放 Redis；
- 不进入任务事件；
- 使用后释放引用；
- 每次 reveal 写审计事件。

### 21.3 密钥轮换

```text
创建新 key version
→ 新写入使用新 key
→ 后台分批重加密
→ 校验完成
→ 旧 key 进入只读
→ 备份验证
→ 人工决定撤销旧 key
```

## 22. 数据架构

### 22.1 核心关系

```mermaid
erDiagram
    USERS ||--o{ PROJECT_MEMBERS : joins
    PROJECTS ||--o{ PROJECT_MEMBERS : has
    PROJECTS ||--o{ API_KEYS : owns
    PROVIDER_ACCOUNTS }o--|| ACCOUNT_GROUPS : belongs
    PROVIDER_ACCOUNTS ||--o{ ACCOUNT_TOKENS : has
    PROVIDER_ACCOUNTS ||--o{ ACCOUNT_HEALTH : reports
    MODEL_SPECS ||--o{ ROUTING_POLICIES : referenced
    WORKFLOW_JOBS ||--o{ WORKFLOW_EVENTS : emits
    WORKFLOW_JOBS ||--o| MAILBOX_LEASES : uses
    MAIL_CREDENTIALS ||--o{ MAIL_ALIASES : owns
    ICLOUD_ACCOUNTS ||--o{ ICLOUD_MAILBOXES : creates
    MEDIA_TASKS ||--o| MEDIA_ASSETS : produces
    KNOWLEDGE_BASES ||--o{ KNOWLEDGE_FILES : contains
    KNOWLEDGE_FILES ||--o{ KNOWLEDGE_CHUNKS : splits
```

### 22.2 表分组

#### 身份与权限

```text
users
projects
project_members
roles
permissions
role_permissions
api_keys
admin_sessions
```

#### 账号与模型

```text
provider_accounts
provider_account_tokens
provider_account_groups
provider_account_tags
provider_account_health
provider_account_quota
provider_model_blocks
model_specs
model_capabilities
model_aliases
routing_policies
```

#### 注册与邮箱

```text
registration_profiles
mail_credentials
mail_aliases
mailboxes
outlook_tenants
outlook_provisioning_profiles
outlook_provisioning_jobs
outlook_provisioning_items
mailbox_pool_memberships
mailbox_leases
mail_provider_health
mail_provider_plugins
oauth_flow_audits
mail_channel_capabilities
mailbox_project_success
verification_extract_logs
external_mail_api_keys
icloud_accounts
icloud_login_states
icloud_mailboxes
icloud_creation_schedules
captcha_tasks
proxy_nodes
proxy_groups
proxy_group_members
proxy_leases
```

#### 工作流和投递

```text
workflow_jobs
workflow_steps
workflow_events
workflow_dead_letters
external_delivery_targets
external_delivery_jobs
```

#### 产品数据

```text
conversations
conversation_messages
prompt_templates
prompt_versions
tool_definitions
mcp_servers
agent_runs
agent_steps
uploaded_files
knowledge_bases
knowledge_files
knowledge_chunks
media_tasks
media_assets
media_asset_tags
editable_file_tasks
usage_events
usage_rollups
budgets
notifications
webhook_endpoints
webhook_deliveries
audit_events
```

#### 安全

```text
credential_secrets
credential_key_versions
credential_access_audit
```

### 22.3 数据迁移原则

- 新表先建，不修改现有读取路径；
- 用 adapter 同时读取旧账号表；
- 后台 backfill 到新统一表；
- 双写只在短迁移窗口启用；
- 对账账号数量、Token 引用、状态和使用统计；
- 切换读取；
- 保留旧表至少一个发布周期；
- 最后再决定归档，不自动删除。

## 23. API 架构

### 23.1 公共 API

```text
GET  /v1/models
POST /v1/chat/completions
POST /v1/responses
POST /v1/messages
POST /v1/images/generations
POST /v1/images/edits
POST /v1/videos
GET  /v1/videos/{id}
POST /v1/audio/transcriptions
POST /v1/audio/speech
POST /v1/search
POST /v1/files
GET  /v1/files/{id}
POST /v1/ppt/generations
POST /v1/psd/generations
```

显式 provider：

```text
/openai/v1/*
/grok/v1/*
```

### 23.2 管理 API

```text
/admin/api/v2/accounts/*
/admin/api/v2/providers/*
/admin/api/v2/models/*
/admin/api/v2/routing/*
/admin/api/v2/registration/*
/admin/api/v2/mail/*
/admin/api/v2/icloud/*
/admin/api/v2/captcha/*
/admin/api/v2/proxies/*
/admin/api/v2/workflows/*
/admin/api/v2/media/*
/admin/api/v2/files/*
/admin/api/v2/knowledge/*
/admin/api/v2/prompts/*
/admin/api/v2/tools/*
/admin/api/v2/users/*
/admin/api/v2/projects/*
/admin/api/v2/usage/*
/admin/api/v2/audit/*
/admin/api/v2/backups/*
/admin/api/v2/system/*
```

认证与 bootstrap：

```text
POST /admin/api/v2/auth/login
GET  /admin/api/v2/auth/session
POST /admin/api/v2/auth/change-password
POST /admin/api/v2/auth/logout
```

全新安装登录名默认为 `root`，初始密码默认为 `OmniBridge`；现有安装沿用原密码 hash。默认密码首次登录后仅允许改密。

Outlook/Microsoft 365 批量供应：

```text
POST /admin/api/v2/mail/outlook/provision/preview
POST /admin/api/v2/mail/outlook/provision/jobs
GET  /admin/api/v2/mail/outlook/provision/jobs/{job_id}
POST /admin/api/v2/mail/outlook/provision/jobs/{job_id}/pause
POST /admin/api/v2/mail/outlook/provision/jobs/{job_id}/resume
POST /admin/api/v2/mail/outlook/provision/jobs/{job_id}/cancel
POST /admin/api/v2/mail/outlook/provision/jobs/{job_id}/retry-failed
GET  /admin/api/v2/mail/outlook/provision/jobs/{job_id}/export
```

iCloud IMAP secret：

```text
POST   /admin/api/v2/icloud/accounts/{id}/imap-secret/test
PUT    /admin/api/v2/icloud/accounts/{id}/imap-secret
DELETE /admin/api/v2/icloud/accounts/{id}/imap-secret
GET    /admin/api/v2/icloud/accounts/{id}/imap-status
```

邮箱池外部接口：

```text
POST /api/v2/mail-pool/claim
POST /api/v2/mail-pool/{lease_id}/complete
POST /api/v2/mail-pool/{lease_id}/release
GET  /api/v2/mail-pool/{lease_id}/messages/latest
GET  /api/v2/mail-pool/{lease_id}/verification
```

OAuth 工具：

```text
POST /admin/api/v2/mail/outlook/oauth/prepare
GET  /admin/api/v2/mail/outlook/oauth/callback
POST /admin/api/v2/mail/outlook/oauth/exchange
POST /admin/api/v2/mail/outlook/oauth/verify
POST /admin/api/v2/mail/outlook/oauth/save-to-pool
```

`GET` iCloud 接口不得返回密码；`PUT` 使用 test-before-switch。外部邮箱池 API 使用独立 scope Key、IP/rate policy 和 lease token。

### 23.3 内部 API

```text
/internal/v1/captcha/*
/internal/v1/castle/*
/internal/v1/icloud/*
/internal/v1/proxy-leases/*
```

内部 API：

- 仅 backend/sidecar 网络；
- Bearer service token；
- 请求带 service identity、request id、workflow id；
- 可选 mTLS；
- 禁止浏览器访问。

### 23.4 错误模型

```json
{
  "error": {
    "code": "provider_rate_limited",
    "message": "Upstream provider is temporarily rate limited",
    "type": "provider_error",
    "param": null,
    "request_id": "req_xxx",
    "retryable": true,
    "retry_after": 30
  }
}
```

日志保留内部 cause，公共响应不得泄露 Token、Cookie、代理或账号详情。

## 24. Vue 3 前端架构

### 24.1 技术结构

```text
web-vue/src/
├── app/
├── router/
├── stores/
├── api/
├── components/
├── composables/
├── layouts/
├── modules/
│   ├── dashboard/
│   ├── chat/
│   ├── accounts/
│   ├── registration/
│   ├── mail/
│   ├── outlook/
│   ├── oauth-tool/
│   ├── mail-pool/
│   ├── mail-plugins/
│   ├── verification/
│   ├── icloud/
│   ├── workflows/
│   ├── models/
│   ├── routing/
│   ├── media/
│   ├── knowledge/
│   ├── prompts/
│   ├── tools/
│   ├── proxies/
│   ├── usage/
│   ├── audit/
│   └── settings/
└── types/
```

### 24.2 视觉架构：OmniBridge Cyber Observatory

Vue 3 使用“专业极客控制台”风格，继承当前静态管理台的实际视觉基础：

```text
现有背景：#09090b / #07090f
现有品牌青：#22d3ee
现有辅助色：#818cf8
现有字体：Geist / Inter
现有等宽字体：Geist Mono / JetBrains Mono
现有视觉：dark panel、mono chip、轻量 glow、高密度数据表
```

目标不是游戏化赛博朋克，而是：

```text
Cyber Observatory + Developer Console + AI Operations Cockpit
```

视觉层级：

```text
Foundation Tokens
→ Semantic Tokens
→ Primitive Components
→ Data/Operations Components
→ Feature Modules
→ Page Layouts
```

### 24.3 Design Token

```css
:root[data-theme="dark"] {
  --ob-bg-base: #09090b;
  --ob-bg-panel: #0f0f12;
  --ob-bg-elevated: #18181b;
  --ob-bg-terminal: #050507;
  --ob-border: rgba(255, 255, 255, 0.08);
  --ob-text: #fafafa;
  --ob-text-muted: #a1a1aa;
  --ob-brand: #22d3ee;
  --ob-brand-alt: #818cf8;
  --ob-success: #4ade80;
  --ob-warning: #fbbf24;
  --ob-danger: #f87171;
  --ob-radius-panel: 12px;
  --ob-shadow-panel: 0 16px 40px rgba(0, 0, 0, .45);
  --ob-glow-brand: 0 0 32px rgba(34, 211, 238, .10);
  --ob-font-sans: "Geist", "Inter", system-ui, sans-serif;
  --ob-font-mono: "Geist Mono", "JetBrains Mono", monospace;
}
```

必须同时提供经过独立设计的 light tokens，不允许通过 CSS filter 或简单反色生成亮色主题。

### 24.4 布局和专用组件

基础布局：

```text
AppShell
├── CollapsibleSidebar
├── GlobalCommandPalette (Ctrl/Cmd + K)
├── Environment/Health Bar
├── Context Header
└── Workspace
```

运维专用组件：

```text
MetricCard
HealthMatrix
ProviderBadge
AccountStatusChip
DenseDataGrid
WorkflowTimeline
WorkflowGraph
TerminalLogViewer
ProxyRouteGraph
CaptchaLiveStatus
SecretInput
SecretConfiguredBadge
CostSparkline
TraceWaterfall
DiffViewer
```

交互要求：

- 表格虚拟滚动、固定列、列显隐、键盘导航；
- 终端日志支持暂停、过滤、复制脱敏行和自动滚动；
- Workflow 使用时间线和有向图双视图；
- Outlook 批量供应先展示 dry-run 差异表，再允许确认；
- iCloud App Password 使用 `SecretInput`，保存后只显示 configured badge；
- 危险操作显示资源范围、不可逆影响和确认文本；
- glow 只用于焦点、健康状态和关键运行指标，不用于每张卡片；
- 动画遵守 `prefers-reduced-motion`；
- 状态同时使用颜色、图标、文本，满足 WCAG 2.1 AA。

### 24.5 前端状态原则

- 服务端状态使用 query cache；
- 表单草稿与服务端对象分离；
- 秘密字段只保存 `configured=true` 和 mask；
- 任务进度通过 SSE，断线后用 REST 补状态；
- URL 保存筛选、分页和 tab；
- 权限由后端判定，前端隐藏不是安全边界。

### 24.6 管理台迁移

```text
/admin       → 旧管理台
/admin-v2    → Vue 3
```

切换步骤：

1. Vue 登录和 Dashboard；
2. 账号、注册、设置功能对等；
3. 媒体、知识库和高级模块；
4. E2E 和权限测试；
5. `/admin` 指向 Vue；
6. `/admin-legacy` 保留一个版本周期；
7. 最后删除旧静态资源。

## 25. 可观测性架构

### 25.1 Trace

OpenTelemetry span：

```text
http.request
model.route
account.select
provider.request
stream.first_token
workflow.execute
mail.acquire
mail.wait_code
captcha.solve
castle.token
proxy.lease
storage.put
delivery.push
```

所有 span 使用 request_id/workflow_id 关联，不记录秘密值。

### 25.2 Metrics

```text
api_requests_total
api_request_duration_seconds
provider_requests_total
provider_first_token_seconds
account_select_failures_total
workflow_queue_depth
workflow_duration_seconds
workflow_retries_total
mail_code_wait_seconds
captcha_solve_duration_seconds
captcha_solve_success_total
proxy_node_health
media_storage_bytes
token_refresh_total
```

### 25.3 日志

日志类型：

```text
application
workflow
access
audit
security
solver
```

统一 JSON 字段：

```text
timestamp
level
service
worker_id
request_id
workflow_id
user_id_hash
project_id
provider
account_id_hash
error_code
message
```

## 26. 安全架构

### 26.1 信任边界

```text
公网客户端 → Reverse Proxy → API
API/Worker → 内部 Sidecar
Worker → 外部 AI/Mail/Search Provider
API/Worker → PostgreSQL/Redis/Object Storage
```

每个边界独立认证、超时、大小限制和审计。

### 26.2 SSRF

所有可配置 URL：

- 仅允许 http/https；
- DNS 解析后拒绝 loopback、private、link-local、reserved；
- 内部 provider 通过显式 allowlist 例外；
- 重定向后重新校验；
- 防止 DNS rebinding；
- 对 WebDAV、Webhook、搜索抓取、Solver URL 统一使用同一校验器。

### 26.3 文件安全

- MIME sniffing；
- 扩展名和内容一致性；
- 解压大小限制；
- 防 Zip Slip；
- 图片解码限制；
- 可选 ClamAV/外部扫描；
- 上传和下载权限校验；
- 对象存储 key 不使用用户原始路径。

### 26.4 浏览器 Sidecar

- 非 root；
- read-only root filesystem；
- 独立 tmpfs；
- CPU/内存/PID 限制；
- 禁止 Docker Socket；
- 出站网络按需限制；
- 每任务独立 context；
- 任务结束强制清理。

## 27. 高可用与灾难恢复

### 27.1 单机高可靠

- API 多 Worker；
- 独立任务 Worker；
- healthcheck/readiness；
- restart policy；
- Redis AOF 可选；
- PostgreSQL 定时备份；
- sidecar 独立重启。

### 27.2 多实例

- API 无本地会话状态；
- 管理会话存 Redis；
- 上传先写共享对象存储；
- Scheduler 使用 leader lock；
- Worker 使用 consumer group；
- migration 单实例执行；
- 不共享本地文件作为权威状态。

### 27.3 备份范围

```text
PostgreSQL
凭据密文和 key version 元数据
对象存储索引/必要文件
iCloud sidecar 加密数据卷
系统配置（不含明文秘密）
版本和 migration manifest
```

### 27.4 恢复目标

- RPO ≤ 15 分钟；
- RTO ≤ 60 分钟；
- 每月至少一次恢复演练；
- 恢复环境不得自动发送注册、Webhook 或投递任务；
- 恢复后先进入 maintenance mode 对账。

## 28. 性能与容量

### 28.1 队列隔离

```text
default       普通后台任务
oauth         Token 刷新
registration  注册
mail          邮箱同步
image         图片
video         视频
file          文件/RAG
audio         音频
delivery      外部投递
maintenance   清理/备份
```

### 28.2 默认并发建议（2 核/4 GB）

| 任务 | 默认并发 |
|---|---:|
| API Worker | 2 |
| 普通 Worker | 2 |
| 注册 | 1 |
| 实页 Captcha | 1 |
| Castle | 1 |
| 图片 | 2 |
| 视频轮询 | 4 |
| 文件解析 | 1 |
| Embedding | 2 |
| 邮箱同步 | 2 |

高资源浏览器服务必须设置容器内存上限。

### 28.3 背压

- 每队列最大深度；
- 每用户/项目 active job 上限；
- 队列满返回 429/503 和 Retry-After；
- 不无限创建浏览器；
- 媒体轮询使用调度时间，不占用线程 sleep；
- SSE 客户端断开不取消后台任务。

## 29. 故障处理矩阵

| 故障 | 行为 |
|---|---|
| PostgreSQL 不可用 | readiness=false，停止领取新任务，禁止本地回退写入 |
| Redis 不可用 | 拒绝需要锁/队列的写操作；只读可按策略继续 |
| OpenAI/Grok 429 | 账号/模型冷却，选择其他账号，受控 fallback |
| Refresh Token 失效 | 标记 expired/login_required，保留账号审计 |
| Captcha Solver 崩溃 | 当前 step retry，API 主服务不退出 |
| Castle Runner 崩溃 | 清理子进程，独立错误，不伪装为 Captcha 错误 |
| iCloud 失效 | 标记 login_required，停止创建，不删除邮箱 |
| Outlook Token 失效 | credential=token_invalid，切换邮箱 provider |
| WARP 不可用 | 节点 unhealthy；按策略换代理或拒绝，不静默直连 |
| 对象存储不可用 | 任务 retry_wait，不把大文件塞进数据库 |
| Sub2API 不可用 | 本地账号保留，delivery job 重试 |
| Worker 崩溃 | lease 到期后 reclaimer 接管 |
| Vue 构建损坏 | API 继续运行，可回退 legacy admin |

## 30. Migration 与实施路线

### 30.1 Phase A：安全基线和测试

- 冻结并备份现有数据库；
- 为当前 Grok API、账号池、注册和 Sub2API 增加回归测试；
- 引入 migration 工具；
- 引入 Credential Vault；
- 创建 feature flags。

### 30.2 Phase B：模块边界

- 建立 domain/provider/workflow 接口；
- Legacy Grok adapter；
- Mail provider 拆分；
- Sub2API adapter 拆分；
- 不改变生产路由。

### 30.3 Phase C：Vue 3、品牌与 v2 Admin API

- 产品显示名切换为 OmniBridge AI Gateway；
- 增加 `OMNIBRIDGE_*`/`X-OmniBridge-*`，同时兼容旧技术标识；
- `/admin-v2`；
- 落地 Cyber Observatory 设计令牌和组件库；
- 登录、Dashboard、账号、设置、日志；
- 旧管理台并行。

### 30.4 Phase D：OpenAI 文本运行时

- OpenAI 账号导入；
- Token 刷新；
- 模型目录；
- 统一路由；
- Chat/Responses/Messages。

### 30.5 Phase E：持久工作流

- Redis Streams；
- Workflow 表；
- Worker/Scheduler；
- 先迁移外部投递和测活，再迁移注册。

### 30.6 Phase F：注册基础设施

- Proxy Manager；
- Castle Runner；
- 实页 Captcha；
- OhMyCaptcha Local Provider、站点级健康、熔断和 fallback Policy Router；
- Outlook Token 导入；
- Microsoft OAuth 2.0 + PKCE Token 工具；
- Graph/IMAP Channel Router；
- Microsoft 365/Entra 官方批量供应、邮箱就绪检查和自动入池；
- project_key/caller_id/task_id 项目隔离邮箱池；
- 验证码/验证链接提取引擎和可选 AI fallback；
- Mail Provider Plugin Host；
- 外部邮箱池 API 和可选浏览器扩展；
- iCloud sidecar 与用户提供的 App Password secret flow；
- Mail Orchestrator。

### 30.7 Phase G：OpenAI 注册

- 小批量端到端；
- 本地持久化；
- OAuth；
- Sub2API/NovaApi 投递；
- 失败恢复和对账。

### 30.8 Phase H：多模态和文件

- 图片；
- 视频；
- 搜索；
- 音频；
- 文件和对象存储；
- RAG；
- PPT/PSD。

### 30.9 Phase I：产品功能

- Web Chat；
- Prompt；
- Agent/MCP；
- 多用户/RBAC；
- 用量和预算；
- 通知/Webhook；
- 备份更新。

### 30.10 Phase J：生产切换

- 压测；
- 故障注入；
- 安全审计；
- 数据对账；
- 恢复演练；
- Vue 替换旧管理台；
- 发布和回滚手册。

## 31. Feature Flag

```text
FEATURE_OPENAI_RUNTIME
FEATURE_OPENAI_REGISTRATION
FEATURE_UNIFIED_ROUTER
FEATURE_REALPAGE_CAPTCHA
FEATURE_OHMYCAPTCHA_LOCAL
FEATURE_CAPTCHA_POLICY_ROUTER
FEATURE_CASTLE_RUNNER
FEATURE_OUTLOOK_MAIL
FEATURE_OUTLOOK_TENANT_PROVISIONING
FEATURE_OUTLOOK_OAUTH_TOOL
FEATURE_MAIL_POOL_EXTERNAL_API
FEATURE_MAIL_PROVIDER_PLUGINS
FEATURE_MAIL_BROWSER_EXTENSION
FEATURE_VERIFICATION_AI_FALLBACK
FEATURE_ICLOUD_MAIL
FEATURE_OMNIBRIDGE_BRANDING
FEATURE_MEDIA_IMAGES
FEATURE_MEDIA_VIDEO
FEATURE_AUDIO
FEATURE_SEARCH
FEATURE_FILES
FEATURE_RAG
FEATURE_EDITABLE_PPT
FEATURE_EDITABLE_PSD
FEATURE_WEB_CHAT
FEATURE_AGENTS
FEATURE_MCP
FEATURE_MULTI_TENANT
FEATURE_CHECKOUT
FEATURE_VUE_ADMIN
```

默认策略：

- 新模块默认关闭；
- 测试环境逐项开启；
- 生产先灰度指定管理员/API Key；
- 出现异常可即时关闭，不回滚数据库。

## 32. 测试架构

### 32.1 测试层级

```text
Unit
→ Provider Contract
→ Repository Integration
→ Workflow Integration
→ API Compatibility
→ Sidecar Contract
→ E2E
→ Load/Chaos/Security
```

### 32.2 Contract Test

每个 provider 必须通过统一 contract：

- capabilities；
- health；
- timeout；
- cancellation；
- error mapping；
- redaction；
- retry classification。

### 32.3 生产回归基线

发布前必须验证：

- 现有 71 个 Grok 账号数量不变；
- active 状态不被重置；
- 原三个公共文本 API 兼容；
- 当前 CFMail + Gmail IMAP 可继续注册；
- legacy 5072 Solver 可选；
- 当前 Sub2API 71 账号可重新同步；
- 管理员密码和 API Key 保持有效；
- PostgreSQL/Redis 不暴露公网。

## 33. 开发规范

- 新模块必须使用类型注解；
- 路由不直接访问数据库实现，必须调用 service/domain；
- provider 不直接修改其他 provider 状态；
- workflow payload 不放秘密明文；
- 错误必须有稳定 `error_code`；
- 所有外部 HTTP 调用设置 connect/read/total timeout；
- 重试必须区分幂等和非幂等；
- 新表必须有 migration 和 rollback 说明；
- 新功能必须有 feature flag；
- Vue API 类型从 OpenAPI 或共享 schema 生成；
- 合并前必须运行单元、集成和前端构建。

## 34. 架构验收条件

架构实施完成应满足：

1. API、Worker、Scheduler 可以独立扩缩容。
2. PostgreSQL 是所有关键状态的唯一权威数据源。
3. Worker 强制退出后任务可恢复且不可幂等操作不重复提交。
4. OpenAI/Grok 请求通过统一模型路由并可解释路由结果。
5. 现有 Grok 路径经 Legacy Adapter 无回归。
6. Castle、Captcha、iCloud、WARP 可独立启停和重启。
7. Registration、Castle、Captcha 使用同一 proxy lease。
8. 所有秘密由 Credential Vault 管理，日志/API 不出现明文。
9. Outlook 与 iCloud 邮箱具备持久租约和多 Worker 排他性。
10. Microsoft 365/Entra 管理员授权的批量供应通过 Graph 官方接口执行，支持 dry-run、幂等、邮箱就绪检查和自动入池。
11. 个人 Outlook 通过 Microsoft OAuth 2.0 + PKCE 接入已有账号，完成 Token、scope、audience 和通道能力验证后自动入池。
12. 邮箱池支持 project_key/caller_id/task_id 幂等租约、项目成功历史、跨项目复用和池空供应策略。
13. Graph/IMAP Channel Router、验证码/链接提取引擎、Provider Plugin Host、外部 API 和浏览器扩展边界清晰且可独立测试。
14. iCloud App Password 必须由用户秘密输入或 Secret 注入，经 test-before-switch 后加密绑定；源码和默认配置不存在硬编码密码。
15. 图片、视频、音频、文件、PPT、PSD 使用异步 Worker 和对象存储。
16. Vue 3 管理台覆盖旧管理台并可回退，视觉符合 OmniBridge Cyber Observatory 极客设计系统及 WCAG 2.1 AA。
17. 产品展示完成 OmniBridge 重命名，旧包名、环境变量、响应头和 Docker alias 在兼容期内继续工作。
18. Sub2API 普通版和 NovaApi 特殊逻辑通过不同 adapter 隔离。
19. OpenTelemetry 能关联 API、provider、workflow 和 sidecar。
20. 完成一次 RPO/RTO 范围内的恢复演练。
21. 当前 71 个 Grok 账号和现有 API Key 完整保留。
22. OhMyCaptcha 支持 bundled/sibling/custom/image 来源解析；同级目录通过 `${PROJECT_ROOT}/../ohmycaptcha` 自动发现，任意安装目录均不依赖 `/home/aoterniu`。
23. OhMyCaptcha 以独立 `ohmycaptcha_local` provider 部署，支持 canary、站点级健康、熔断、Proxy Alignment 和策略 fallback。
24. 全新数据库创建 `root / OmniBridge` bootstrap 管理员并强制首次改密；已有管理员 hash 映射到 root 且密码保持不变。

## 35. 不可违反的架构约束

1. 禁止在 Git、Markdown、日志、API 响应中写入任何真实密码或 Token。
2. 禁止以本地 JSON 作为 PostgreSQL 故障时的隐式写入后端。
3. 禁止 Web API 线程直接执行长时间浏览器或文件任务。
4. 禁止将 Docker Socket 暴露给 API、Worker 或 sidecar。
5. 禁止使用模型名称字符串作为唯一能力路由依据。
6. 禁止远程投递失败时删除或回滚已成功保存的本地账号。
7. 禁止多个 Worker 在无租约情况下使用同一邮箱、代理或 Refresh Token。
8. Outlook 自动供应使用 Microsoft 365/Entra Graph 管理接口；个人 Outlook 账号使用官方 OAuth 2.0 + PKCE 接入。
9. iCloud 应用专用密码不得硬编码、提交 Git、写入 Markdown、回显前端或复用 Gmail 密码配置字段。
10. 禁止直接移除 legacy Grok 和 legacy Solver，必须经过灰度及回归验证。
11. 禁止把对象存储的大文件写入 PostgreSQL。
12. 禁止 Checkout 功能默认开启或自动确认最终支付。
13. Bootstrap 默认密码只用于全新空数据库，禁止覆盖现有管理员密码或绕过首次改密状态。
14. OhMyCaptcha client key 和 Captcha token 禁止写入源码、文档、日志、普通任务 payload 或前端状态。

## 36. 后续详细设计文档

实施前还需分别编写：

```text
docs/design/provider-runtime.md
docs/design/workflow-engine.md
docs/design/credential-vault.md
docs/design/openai-runtime.md
docs/design/openai-registration.md
docs/design/grok-registration-v2.md
docs/design/captcha-castle.md
docs/design/ohmycaptcha-vendoring.md
docs/design/ohmycaptcha-proxy-and-health.md
docs/design/mail-orchestrator.md
docs/design/icloud-sidecar.md
docs/design/outlook-token-mail.md
docs/design/outlook-oauth-tool.md
docs/design/outlook-channel-router.md
docs/design/outlook-tenant-provisioning.md
docs/design/mail-pool-project-isolation.md
docs/design/verification-extraction.md
docs/design/mail-provider-plugin-host.md
docs/design/mail-browser-extension.md
docs/design/branding-migration.md
docs/design/proxy-manager.md
docs/design/media-storage.md
docs/design/rag-files.md
docs/design/vue-admin.md
docs/design/database-migration.md
docs/design/observability-security.md
```

每份详细设计需包含接口、表结构、状态机、失败处理、测试和回滚方案。

## 37. Outlook 参考项目审查结论

### 37.1 LainsNL/OutlookRegister

- 审查提交：`f405a0a8d86fe2e3cc2680f6c8d9ac794407edde`；
- 技术：Patchright/Playwright、Outlook Web 页面、代理、页面验证码、OAuth Token 获取；
- 定位：个人消费者 Outlook Web 自动化，不是 Microsoft Graph 官方租户供应；
- 许可证：仓库未发现许可证；
- 决策：不复制或移植源码，仅用于理解流程状态、输出格式和需求；
- OmniBridge 的自动批量供应实现使用 Microsoft 365/Entra Graph 官方管理接口。

### 37.2 lzc-shake/create-outlook-mail

- 仓库：https://github.com/lzc-shake/create-outlook-mail
- 审查提交：`9597f1e1d8a0231232cc49cfab4db9c936023747`；
- 技术：Puppeteer + stealth、本地 Chrome、`create_outlook.js` / `login_outlook.js`；
- 定位：**半自动** Outlook.com 个人号注册/登录工具；人机验证需人工介入，其余步骤可脚本化；
- 输入输出：`gmail.txt`（姓名+密码）→ `outlook.txt`（email,password）；
- 许可证：仓库未发现许可证；
- 决策：
  - **不复制、不移植、不 vendoring** 其源码；
  - 仅作为「个人号半自动注册」外部路线参考（断点、产出格式、与官方 Graph 供应的边界）；
  - 若需要对接，只能以**进程外工具**产出凭据，再经 OAuth/导入 API 入 Outlook 邮箱池；
  - OmniBridge 内置官方批量供应仍只走 Microsoft 365/Entra Graph。

### 37.3 SeseydOw/Hotmail-Outlook-Create-Account-Register-Auto（负面参考 / stub only）

- 仓库：https://github.com/SeseydOw/Hotmail-Outlook-Create-Account-Register-Auto
- 审查提交：`7024bb1615c2`；
- 宣传：HotmailBot Pro，全自动注册 + captcha bypass + 指纹/代理/多线程；
- 许可证：MIT；
- 源码事实：WinForms 空壳，`Start` 仅弹窗 `"started"`，无注册引擎；
- 决策：
  - **负面参考 only**——记录 README 与实现不符，防止误选型；
  - 不依赖、不 vendoring、不作为产能或设计蓝本；
  - MIT 不等于存在可复用业务代码。

### 37.4 ZeroPointSix/outlookEmailPlus

- 审查提交：`ee8d76938dbc53d755d4d940004168294d02ba5a`；
- 许可证：Apache-2.0；
- 可参考模块：OAuth PKCE、Graph/IMAP、账号与邮箱池、project_key 隔离、验证码提取、外部 API、临时邮箱插件、浏览器扩展、Webhook 和观测大盘；
- 复用要求：保留版权、Apache-2.0 和 NOTICE，并执行依赖、安全、数据库和并发审查；
- 架构差异：参考项目以 Flask/SQLite 为主，OmniBridge 需按 PostgreSQL/Redis、异步 Worker、Credential Vault 和多实例租约重新实现；
- 不直接导入其数据库或在主进程动态执行未经审核的插件代码。

## 38. 与 gptGrok2api 的架构增强对比

以下比较区分“OmniBridge 目标设计”和“当前已实现代码”，不能把设计文档等同于完成状态。

| 能力 | gptGrok2api v1.0.4 | OmniBridge 目标架构 | 增强点 |
|---|---|---|---|
| 核心定位 | GPT + Grok 综合网关 | 多 Provider AI Gateway | Provider contract、能力路由、策略解释 |
| 持久状态 | JSON 默认，可选数据库 | PostgreSQL 权威 + Redis Workflow | 多 Worker、lease、死信、恢复 |
| 本地 Captcha | 内置 CloakBrowser Solver | realpage + legacy + 内置 OhMyCaptcha | 3 类本地 provider、站点级策略与熔断 |
| Captcha 类型 | 8 类左右 | OhMyCaptcha 19 类 + realpage | 更广 task registry 与统一 Policy Router |
| Captcha 代理 | realpage 可按请求传代理 | 所有可用 provider 纳入 Proxy Lease | 强制记录 proxy alignment |
| Outlook | Token/邮箱池 | OAuth 工具 + Graph/IMAP + 官方 Entra 供应 | 批量供应、就绪检查、自动入池、项目隔离 |
| iCloud | 内置 sidecar | sidecar + Vault secret reference | 用户输入 App Password、test-before-switch |
| 邮箱池 | 多 provider | 持久租约和 project/caller/task 幂等 | 同项目排除、跨项目复用、池空供应 |
| 邮箱扩展 | 多邮箱 provider | 受限 Plugin Host + 浏览器扩展 | Schema、签名/hash、权限边界 |
| 凭据 | 各模块配置/存储 | 统一 Credential Vault | key version、轮换、reveal audit |
| 多租户 | 主要为单管理系统 | User/Project/RBAC | 项目配额、权限和审计 |
| 模型路由 | 模型自动分流 | capability + policy + conflict protection | alias、灰度、A/B、策略模拟 |
| 文件/RAG | 文件与可编辑任务 | 文件、RAG、引用、Agent/MCP | 知识库和受控工具执行 |
| 管理台 | Vue 3 | OmniBridge Cyber Observatory | Geek design system、命令面板、trace/workflow 视图 |
| 品牌兼容 | 独立项目 | 从 grokcli 渐进迁移 | 技术标识双读/兼容，不破坏现网 |

### 38.1 当前实现差距

当前 `/home/aoterniu/grokcli-2api` 已有 OpenAI Provider、PG 表、路由、Vault 骨架和测试，但以下仍停留在文档或空 Feature Flag：

- OhMyCaptcha vendoring 和 proxy patch；
- Vue 3；
- Outlook/Entra；
- iCloud；
- Castle/realpage；
- 持久 Workflow；
- 图片、视频、搜索、RAG、PPT/PSD 完整链路。

因此结论是：**目标架构和功能范围比 gptGrok2api 更广，但当前可运行实现尚未超过 gptGrok2api；需要按 Phase 逐步落地并通过验收。**
