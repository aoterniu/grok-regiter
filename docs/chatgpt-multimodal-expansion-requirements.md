# OmniBridge AI Gateway 产品扩展需求规格

- 文档状态：Draft
- 新产品名：**OmniBridge AI Gateway**
- 简称：**OmniBridge**
- 建议仓库名：`omnibridge-ai-gateway`
- 现有项目/兼容基线：`HM2899/grokcli-2api`
- 当前基线：v1.9.91（含本地定制）
- 文档日期：2026-07-19
- 参考项目：`AuuCoder/gptGrok2api` v1.0.4
- 架构设计：[`chatgpt-multimodal-expansion-architecture.md`](./chatgpt-multimodal-expansion-architecture.md)

## 1. 项目背景

当前 grokcli-2api 已具备：

- Grok OIDC、Device Code、SSO 和协议注册；
- Grok 多账号池、Token 续期、模型健康检查及故障切换；
- OpenAI Chat Completions、Responses、Anthropic Messages 兼容接口；
- PostgreSQL 持久化、Redis 热状态及多 Worker 协调；
- 本地 Camoufox Turnstile Solver 与 YesCaptcha；
- MoeMail、YYDS、GPTMail、CFMail 邮箱来源；
- Sub2API、CLIProxyAPI 导入和投递；
- 当前已有账号及注册流程必须保持兼容。

本次扩展目标是在不破坏现有 Grok 能力的前提下，将项目升级为 ChatGPT 与 Grok 统一网关，并补充多模态、搜索、可编辑文件任务、增强注册风控、Outlook 邮箱池和 Vue 3 管理台。

### 1.1 产品重新命名

原名称 `grokcli-2api` 已不能准确覆盖 OpenAI、Grok、多模态、Agent、知识库、注册、邮箱和统一路由等目标能力，因此新产品名称确定为：

```text
OmniBridge AI Gateway
```

名称含义：

- `Omni`：统一接入多种 AI provider、模型和能力；
- `Bridge`：连接客户端、账号池、注册系统、媒体、工具和外部平台；
- `AI Gateway`：明确产品是统一 AI 网关，而不是单一 Grok 转换器。

重命名必须渐进执行：

- 第一阶段只修改产品展示、文档和 Vue 品牌；
- Python 包 `grok2api`、`GROK2API_*` 环境变量、`X-Grok2API-*` 响应头和 Docker 网络别名继续兼容；
- 新增 `OMNIBRIDGE_*` 环境变量和 `X-OmniBridge-*` 响应头时，旧名称至少保留两个大版本；
- 不因品牌改名迁移或重建现有 PostgreSQL 数据库；
- 镜像、Compose service、仓库目录和外部系统分组名在独立迁移窗口处理。

### 1.2 当前代码实现基线（2026-07-19 核对）

除 legacy Grok 能力外，当前工作区已经出现以下扩展骨架：

- `grok2api/api_v2.py`：显式 `/openai/v1/*` 和 `/admin/api/v2/openai/*`；
- `grok2api/providers/base.py`：`ModelSpec` 和 Provider contract；
- `grok2api/providers/openai/`：OpenAI 账号仓库、Token 刷新和 chat 转发；
- `grok2api/domain/routing/router.py`：基于能力的 OpenAI/Grok 路由和同名模型冲突保护；
- `grok2api/security/vault.py`：新 provider 凭据加密骨架；
- `provider_accounts`、`provider_account_tokens`、`provider_model_specs`、`media_tasks` PostgreSQL 表；
- Redis Token refresh lock、OpenAI cooldown 恢复和对应测试；
- Feature Flags：OpenAI Runtime、统一路由、媒体、搜索、实页 Captcha、Castle、Outlook、iCloud、Vue。

尚未完成：

- Outlook 邮箱 provider、批量供应和邮箱池；
- iCloud sidecar、Apple 登录和 iCloud IMAP；
- Vue 3 前端；
- Castle 与实页 Turnstile；
- 图片/视频/搜索/PPT/PSD 的可用实现；
- 完整持久工作流和通用 Credential Vault key rotation。

因此需求中的“支持”均表示目标能力，不能把已有 Feature Flag 或空模块视为已经完成。

## 2. 总体目标

1. 增加 ChatGPT/OpenAI 账号注册、导入、OAuth、账号池和 API 运行时。
2. 统一 ChatGPT、Grok SSO、xAI OAuth 的模型目录与请求分流。
3. 增加图片生成、图片编辑、视频生成、联网搜索能力。
4. 增加 PPT、PSD 等可编辑文件异步任务能力。
5. 增加 Castle SDK 设备指纹和实页 Turnstile Solver。
6. 增加 Outlook Token 邮箱凭据池和 Microsoft Alias 支持。
7. 使用 Vue 3 重构管理台，同时保留现有后端接口兼容层。
8. 增加内置 iCloud Privacy Mail sidecar，支持 Apple 登录、2FA、隐私邮箱创建、IMAP 取码与定时创建。
9. 增加 WARP、Privoxy、FlareSolverr 和代理组组成的可观测稳定出口体系。
10. 引入持久工作流、统一邮箱编排、凭据保险库、容量治理和灾难恢复能力。
11. 保留 PostgreSQL + Redis 的生产架构、现有 71 个 Grok 账号和 Sub2API 链路。

## 3. 核心原则

### 3.1 向后兼容

- 现有 `/v1/chat/completions`、`/v1/responses`、`/v1/messages` 不得失效。
- 现有 Grok 账号、API Key、账号池状态、任务日志和用量数据不得丢失。
- 现有管理 API 在 Vue 3 前端迁移完成前继续可用。
- 保留当前普通 Sub2API 推送能力，不强制切换到魔改 NovaApi。
- 新数据表通过增量 migration 创建，禁止清空或覆盖现有表。

### 3.2 模块隔离

新增能力应拆分为独立模块：

```text
grok2api/providers/openai/       # ChatGPT/OpenAI 运行时
grok2api/providers/grok/         # 现有 Grok 运行时适配层
grok2api/registration/openai/    # ChatGPT 注册
grok2api/registration/grok/      # Grok 注册兼容层
grok2api/captcha/                # Captcha provider 抽象
grok2api/mail/                   # 邮箱 provider 抽象
grok2api/media/                  # 图片和视频
grok2api/search/                 # 搜索
grok2api/tasks/editable_files/   # PPT/PSD 异步任务
web-vue/                         # Vue 3 管理台
```

不得继续把所有新功能堆叠到 `grok_build_adapter.py` 或单个路由文件中。

### 3.3 安全要求

- Access Token、Refresh Token、SSO、邮箱密码、IMAP App Password 必须加密存储。
- API 返回和任务日志必须统一脱敏。
- Vue 前端不得持久化明文管理凭据。
- Captcha Solver 必须具备 SSRF 防护，不允许默认访问私有、回环、链路本地地址。
- 导入文件必须进行类型、大小和内容验证。
- 遵守上游服务条款、适用法律以及各依赖项目许可证。

## 4. ChatGPT/OpenAI 支持

### 4.1 账号类型

系统至少支持以下 OpenAI 账号来源：

- OAuth Access Token + Refresh Token 导入；
- Device Code 或浏览器 OAuth 授权；
- ChatGPT 协议注册产生的账号；
- JSON/批量文本导入；
- 从 Sub2API/NovaApi 导入；
- 可选 CPA 账号文件导入。

每个账号至少记录：

```text
id
platform=openai
account_type=oauth|session|protocol
email
access_token（加密）
refresh_token（加密）
expires_at
account_id
plan_type
status
enabled
group_id
proxy_binding
tags
quota_snapshot
last_refresh_at
last_probe_at
last_error
created_at
updated_at
```

### 4.2 OpenAI 账号池

- 支持 round-robin、random、least-used、sticky 调度。
- 支持账号分组、标签、权重、节点并发限制。
- 支持 Token 自动刷新和刷新失败退避。
- 支持 401、403、429、5xx 分类冷却。
- 支持按账号和模型记录健康状态。
- OpenAI 和 Grok 账号状态相互隔离。
- Redis 继续承担粘性、锁、限流计数和短期状态；PostgreSQL 为权威数据源。

### 4.3 统一模型目录与路由

根 `/v1/models` 合并以下来源：

- ChatGPT/OpenAI 模型；
- Grok SSO Runtime 模型；
- xAI CLI OAuth 模型。

请求按模型和显式 provider 自动分流：

```text
/v1/*            # 统一入口
/openai/v1/*     # 显式 OpenAI 入口
/grok/v1/*       # 显式 Grok 入口
```

分流规则必须可配置，并能处理同名模型冲突。建议使用数据库模型表中的 `provider`、`capabilities` 和 `priority` 字段，不使用硬编码字符串判断作为唯一依据。

## 5. 多模态 API

### 5.1 图片生成

新增或完善：

```text
POST /v1/images/generations
```

需求：

- 支持 OpenAI 和 Grok 图片模型；
- 支持 `prompt`、`model`、`size`、`quality`、`n`、`response_format`；
- 支持 URL 和 base64 返回；
- 生成结果可选择保存到本地或 WebDAV/S3/R2；
- 支持管理台查看、下载、标记和删除。

### 5.2 图片编辑

新增：

```text
POST /v1/images/edits
```

需求：

- 支持 multipart 上传、URL、base64 输入；
- 支持多张参考图；
- 支持可选 mask；
- 自动按模型能力路由到 OpenAI 或 Grok；
- 严格限制文件类型、像素和大小。

### 5.3 视频生成

新增：

```text
POST /v1/videos
GET  /v1/videos/{video_id}
GET  /v1/videos/{video_id}/content
```

需求：

- 使用异步任务模型；
- 支持创建、轮询、取消、失败重试和下载；
- 支持文本生成视频和可选参考图片；
- 保存任务使用的账号、模型、代理、耗时和错误；
- 避免在数据库中直接存储大文件。

### 5.4 媒体存储

支持以下后端：

- local；
- WebDAV；
- S3/R2 兼容对象存储。

媒体元数据保存到 PostgreSQL，文件保存到配置的存储后端。必须支持：

- 生命周期清理；
- 容量统计；
- 缩略图；
- 内容类型校验；
- 管理台批量删除和下载。

## 6. 搜索能力

新增：

```text
POST /v1/search
```

并支持 Chat Completions/Responses 中的 web search tool。

需求：

- 统一搜索结果结构：标题、URL、摘要、来源、时间；
- 支持流式与非流式回答中的引用；
- 支持模型原生搜索和外部搜索 provider；
- 配置搜索超时、结果数、域名白名单/黑名单；
- 防止任意内网 URL 抓取；
- 管理台可配置搜索 provider 和凭据。

## 7. PPT/PSD 可编辑文件任务

新增：

```text
POST /v1/ppt/generations
POST /v1/psd/generations
POST /v1/editable-file-tasks
GET  /v1/editable-file-tasks/{task_id}
POST /v1/editable-file-tasks/{task_id}/cancel
GET  /v1/editable-file-tasks/{task_id}/download
```

任务状态：

```text
queued
running
waiting_upstream
processing_file
completed
failed
cancelled
expired
```

需求：

- 后台异步执行，HTTP 请求不得长时间阻塞；
- 支持提示词、参考图片、模板、页面/画布参数；
- 支持任务恢复、取消、超时和有限重试；
- 任务状态存 PostgreSQL，队列和锁使用 Redis；
- 结果文件保存到媒体存储；
- PPT/PSD 文件必须可编辑，不得仅返回扁平图片冒充可编辑文件；
- 管理台展示进度、错误、预览和下载入口。

## 8. Castle SDK 支持

### 8.1 目标

为 Grok 注册和必要的 OAuth/会话流程生成真实 Castle device fingerprint token，替换当前固定空 `castleRequestToken` 的方式。

### 8.2 实现要求

- 新增隔离的 Node.js runner 或浏览器执行模块；
- 支持动态加载并缓存当前 Castle SDK；
- 支持配置或自动发现 Castle publishable key；
- 每次注册生成独立 token，不跨账号复用；
- 设备指纹、HTTP Session、注册代理尽量保持一致；
- runner 超时、崩溃时必须清理子进程；
- Castle 失败需返回独立错误阶段，不得统一显示为 Turnstile 失败；
- 允许配置降级策略，但默认不得静默提交伪造 token。

建议接口：

```python
class CastleProvider:
    def create_request_token(
        self,
        *,
        page_url: str,
        proxy: str | None,
        user_agent: str,
        timeout: float,
    ) -> str:
        ...
```

## 9. 实页 Turnstile Solver

### 9.1 Provider 抽象

Captcha provider 至少支持：

- `local_legacy`：现有 Camoufox createTask/getTaskResult；
- `local_realpage`：新增实页浏览器 Solver；
- `ohmycaptcha_local`：本地/自托管 OhMyCaptcha，兼容 createTask/getTaskResult；
- `yescaptcha`；
- `2captcha`；
- `custom`：兼容 createTask/getTaskResult；
- 不加入 Telegram Bot provider。

统一接口：

```python
class TurnstileProvider:
    def solve(
        self,
        *,
        website_url: str,
        sitekey: str,
        action: str | None,
        cdata: str | None,
        proxy: str | None,
        timeout: float,
    ) -> CaptchaResult:
        ...
```

### 9.2 实页模式

- 使用真实 xAI/OpenAI 页面，不仅注入占位 HTML；
- 等待并调用页面 `window.turnstile.render()`；
- 使用 callback 捕获 token；
- 支持人工化鼠标轨迹和 iframe 点击；
- 支持 pre-actions，例如点击、填写、等待；
- 可选在同一浏览器会话执行 post-fetch；
- Solver 浏览器和注册 HTTP Session 应使用同一代理出口；
- 每次请求显式传入代理，不依赖全局 `proxies.txt` 随机选择；
- 保留旧 Solver 作为回退，不直接删除。

### 9.3 Solver API

建议新增：

```text
GET  /health
GET  /status
GET  /logs
POST /solve
```

要求：

- 支持 Bearer Token；
- localhost 可按配置免认证；
- URL 必须进行 SSRF 校验；
- 限制任务并发和排队长度；
- 支持取消和超时；
- 日志不得输出完整 token、Cookie 或代理密码。

### 9.4 OhMyCaptcha 本地过盾

OmniBridge 必须支持把 OhMyCaptcha 作为正式的本地/自托管 Captcha provider，而不是伪装成普通云端 YesCaptcha 配置。

Provider 标识：

```text
ohmycaptcha_local
```

默认内部服务发现：

```text
http://ohmycaptcha:8000
```

#### 源码来源决策

默认选择源码内置，同时支持用户把 OhMyCaptcha 下载到 OmniBridge 项目的同级目录。任何模式都不得依赖固定的 `/home/aoterniu` 绝对路径。

```text
上游仓库：https://github.com/shenhao-stu/ohmycaptcha
固定基线提交：0b543d5436700fa3455e634583e2642a8a64159f
许可证：MIT
运行形态：独立 Docker sidecar，不导入 API 主进程
```

支持四种来源模式：

| 模式 | 路径/来源 | 用途 |
|---|---|---|
| `bundled` | `${PROJECT_ROOT}/sidecars/ohmycaptcha` | 默认；用户无需下载 |
| `sibling` | `${PROJECT_ROOT}/../ohmycaptcha` | 用户自行把仓库下载到主项目同级目录 |
| `custom` | `OMNIBRIDGE_OHMYCAPTCHA_SOURCE_DIR` | 任意绝对或相对路径 |
| `image` | `OMNIBRIDGE_OHMYCAPTCHA_IMAGE` | 不使用本地源码，直接启动固定镜像 |

当 OmniBridge 与 OhMyCaptcha 克隆目录位于同一个父目录时，`sibling` 模式始终解析为：

```text
${PROJECT_ROOT}/../ohmycaptcha
```

无论项目安装在用户 HOME、`/opt`、`/srv`、WSL 还是其他目录，都不写死绝对路径。

配置：

```text
OMNIBRIDGE_OHMYCAPTCHA_SOURCE_MODE=bundled|sibling|custom|image
OMNIBRIDGE_OHMYCAPTCHA_SOURCE_DIR=
OMNIBRIDGE_OHMYCAPTCHA_IMAGE=
OMNIBRIDGE_OHMYCAPTCHA_EXPECTED_COMMIT=0b543d5436700fa3455e634583e2642a8a64159f
```

提供安装辅助命令：

```bash
# 默认克隆到当前 OmniBridge 项目的同级目录 ../ohmycaptcha
./scripts/setup-ohmycaptcha.sh --mode sibling

# 用户指定任意目录
./scripts/setup-ohmycaptcha.sh --mode custom --dir /opt/ohmycaptcha

# 检查但不下载
./scripts/setup-ohmycaptcha.sh --check
```

安装器要求：

- 从脚本所在项目根目录计算相对路径，不依赖执行用户的 HOME；
- 目录不存在时才 clone，已存在时不覆盖本地修改；
- 校验 `origin`、固定提交、MIT LICENSE、`main.py`、`src/` 和 requirements；
- commit 不匹配时默认停止并提示，不自动强制 reset；
- 支持 `--update` 显式更新并在更新前显示差异；
- 不读取或复制源仓库中的 `.env`、缓存、日志、虚拟环境和真实密钥；
- 输出 Compose 可使用的规范化 build context；
- Windows/WSL、Linux 和自定义项目目录使用同一相对路径语义。

内置/构建要求：

- `bundled` 保留上游 `LICENSE`、版权和来源 NOTICE；
- 在 `sidecars/ohmycaptcha/UPSTREAM.md` 记录上游 URL、固定提交、本地 patch 和同步日期；
- 使用固定提交或 release，不在生产构建时动态下载 main 分支；
- 主仓库提供独立 Dockerfile、Compose profile、healthcheck 和资源限制；
- `sibling/custom` 只影响镜像 build context，运行时统一通过 `http://ohmycaptcha:8000` 访问；
- 后续上游升级通过受控 subtree/vendor 同步和 contract test 完成；
- OhMyCaptcha 浏览器、模型依赖和任务队列保持进程隔离；
- API/Worker 通过内部 HTTP contract 调用，不直接 import `src.services.*`。

#### 当前源码能力与缺口

当前基线已提供：

- FastAPI；
- YesCaptcha 风格 `createTask/getTaskResult/getBalance`；
- `/api/v1/health`；
- Playwright Chromium；
- Turnstile、reCAPTCHA v2/v3、hCaptcha、图片识别和分类共 19 种任务类型；
- 进程内异步 TaskManager，任务 TTL 10 分钟。

内置前必须补齐：

- 请求级 proxy 字段及 Playwright context proxy；
- task cancel API；
- Worker/inflight/queue 指标；
- 按站点成功率与 circuit breaker；
- token、client key 和页面调试日志脱敏；
- sidecar 重启后的外层 workflow 重试与 attempt 对账；
- 并发 semaphore 和最大队列长度；
- xAI/OpenAI 实页 canary；
- 生产 Dockerfile 非 root、read-only rootfs、tmpfs 和资源限制。

需求：

- 使用 YesCaptcha 兼容的 `/createTask`、`/getTaskResult`；
- client key 通过 Credential Vault 或 Docker Secret 注入，不写入文档和 Compose 明文；
- 支持 `/health`、版本、队列、Worker 和最近成功率探测；
- HTTP 存活不等于可用，必须提供真实 Turnstile canary 或按站点统计的能力健康；
- 支持任务取消、超时、并发上限、排队长度和熔断；
- 支持 `websiteURL`、`websiteKey`、`action`、`cdata`；
- 当前上游基线不支持请求级代理；OmniBridge 内置 patch 必须新增 task proxy 并传入 Playwright context，完成前标记 `proxy_alignment=false`；
- xAI、OpenAI 等站点分别统计成功率，某站点连续失败时只熔断该站点能力；
- 支持作为主 provider 或 fallback provider；
- 不允许在 OhMyCaptcha 失败时静默返回空 token；
- 与现有 `local_legacy:5072` 和 `local_realpage:8877` 并存，不强制删除任何一种本地过盾。

建议策略示例：

```text
xAI: local_realpage → ohmycaptcha_local → local_legacy → yescaptcha
其他兼容站点: ohmycaptcha_local → local_realpage → yescaptcha
```

策略顺序必须由管理台配置，不能硬编码。每次 fallback 写入 trace 和用量统计。

### 9.5 OhMyCaptcha 管理台

提供：

- 服务地址和 Secret 状态；
- 测试连接；
- 真实 canary 测试；
- Worker、队列、成功率、P50/P95 耗时；
- 按站点成功率与熔断状态；
- 最近任务的脱敏日志；
- provider 优先级和 fallback 顺序；
- 启停和并发配置；
- 不显示完整 client key 或 Captcha token。

## 10. Outlook Token 邮箱池

### 10.1 导入格式

至少支持：

```text
email----password----client_id----refresh_token
```

并允许 JSON/CSV 导入。所有凭据必须加密存储。

### 10.2 取码通道

优先支持：

1. Microsoft Graph OAuth；
2. IMAP OAuth2；
3. 配置允许时的受控回退。

需求：

- 自动刷新 Microsoft Access Token；
- 识别失效 Refresh Token、需要重新登录、限流和网络超时；
- 防止并发任务重复领取同一个邮箱；
- 支持状态：available、in_use、used、failed、token_invalid、login_required；
- 注册失败但未消费邮箱时可释放回池；
- 保存最近使用时间、失败原因和失败次数；
- 支持手动重置和清理失效凭据。

### 10.3 Microsoft Alias

- 可选为一个主邮箱展开多个 Alias；
- 支持 alias 前缀和每个主邮箱 alias 数量限制；
- 主邮箱、Alias 和 Token 必须建立关联；
- 验证码查询必须按实际收件人地址过滤；
- 防止同一个 Alias 同时用于多个注册任务。

### 10.4 管理台

提供：

- 批量导入；
- 脱敏预览；
- 可用/占用/已用/失效数量；
- 测试 Graph 和 IMAP；
- 重置失败状态；
- 清理无效 Token；
- 导出时默认不包含秘密字段。

### 10.5 Outlook/Microsoft 365 批量供应并自动入池

本功能区分“组织授权供应”和“个人 Outlook 导入”。

#### 术语与账号边界

本项目中的 `Outlook Provider` 是微软邮件能力的产品级统称，不表示下列账号类型完全相同：

- **Microsoft 365/Entra 组织账号**：由组织租户管理员通过 Microsoft Graph 创建 Entra 用户；只有在分配包含 Exchange Online 的有效许可证并完成邮箱 provisioning 后，才成为可收信的 Exchange Online 邮箱。该模式支持官方批量供应；
- **Outlook.com/Hotmail 个人账号**：属于 Microsoft 消费者账号，邮箱由 Outlook.com 托管。Microsoft 没有面向消费者账号的官方批量创建 API，只能通过 OAuth 2.0 + PKCE 接入用户已有且有权使用的账号；
- **个人号半自动 Web 注册（外部参考）**：社区工具（如 `lzc-shake/create-outlook-mail`、`LainsNL/OutlookRegister`）用浏览器自动化打开 Outlook 注册页，常需人工过盾；**不属于** OmniBridge 官方供应实现，也不得复制其无许可证源码；仅可在合规前提下作为外部产能参考，产出账号经 OAuth/凭据导入后再入池；
- **负面参考（stub only）**：`SeseydOw/Hotmail-Outlook-Create-Account-Register-Auto` 等仓库可能以高 star README 宣传全自动注册，但源码仅为空壳 UI；**禁止**当作实现依赖（详见 §10.15）；
- **Outlook 桌面/Web 客户端**：只是访问邮箱的客户端或界面，不是独立的批量邮箱供应类型。

两类邮箱都可在权限和账号类型允许时使用 Microsoft Graph Mail API 或 IMAP OAuth2 读信，但 tenant、audience、scope、可用授权模式和 IMAP host 不同。统一 Channel Router 默认优先 Graph，仅在 capability probe 和错误分类允许时回退 IMAP。

#### A. Microsoft 365/Entra 组织账号批量供应

允许拥有合法租户管理员授权的用户，通过 Microsoft Graph/Entra 官方管理接口批量创建组织邮箱账号，并自动加入 Outlook 邮箱池。

任务配置至少包含：

```text
tenant_id
verified_domain
name_prefix 或 naming_template
start_index
count
usage_location
password_policy
force_change_password
license_sku_ids（可选）
group_ids（可选）
auth_mode=app_only|delegated
pool_id
concurrency
```

流程：

```text
验证租户权限和域名
→ 预览将创建的 UPN/邮箱
→ 用户确认
→ 创建持久批量任务
→ Graph 创建用户
→ 可选分配 Exchange Online/Microsoft 365 License
→ 等待邮箱服务就绪
→ 验证 Graph 或 IMAP 取件能力
→ 创建 mail credential/mailbox 记录
→ 原子加入指定 Outlook 邮箱池
→ 输出成功、失败和待处理清单
```

要求：

- 只使用 Microsoft 官方 Graph/Entra 管理接口；
- 创建前必须预览并二次确认；
- 支持 dry-run，不发起真实创建；
- `count`、并发和速率受管理员策略限制；
- 每个用户创建操作使用稳定幂等键；
- Graph 已创建但入池失败时保存 `provisioned_not_pooled`，后台继续修复，禁止自动重复创建；
- 默认不因后续步骤失败而自动删除已创建的组织用户；
- 分配 License 属于独立可重试 step；
- 使用 app-only Graph 读取邮件时，必须配置 Application Access Policy 或等价范围限制，避免应用读取整个租户；
- 所有初始密码、client secret、证书和 Token 经凭据保险库存储；
- 管理 API 和日志不得回传初始密码明文；
- 支持暂停、恢复、取消、失败重试和 CSV 结果导出。

#### B. 个人 Outlook.com/Hotmail 账号官方接入

- 支持批量导入用户已经拥有且有权使用的凭据；
- 支持逐账号 Microsoft OAuth 2.0 + PKCE 交互授权并自动入池；
- 支持 `tenant=consumers`、`/common` 和配置的合法 Azure App；
- 支持 Graph `Mail.Read` 和 IMAP `IMAP.AccessAsUser.All` 两套最小权限预设；
- 授权前展示 scope，授权后校验 audience、scope、tenant 和 refresh token；
- Microsoft 当前没有公开的个人 Outlook 消费者邮箱批量供应 API，因此“官方自动批量供应”落在 Microsoft 365/Entra 组织账号模式；个人账号采用官方 OAuth 批量接入现有账号；
- 不保存用户未明确授权的第三方邮箱凭据。

#### C. 自动入池规则

- 每个成功账号绑定一个 `mail_credential_id` 和至少一个 mailbox；
- 支持 delegated refresh token 或受限 app-only credential reference；
- 入池前执行唯一性、域名、授权范围和取件测试；
- 默认状态为 `available`，未完成邮箱服务就绪检查的账号为 `provisioning`；
- 支持自动创建 Alias，但 Alias 数量受租户策略限制；
- 多 Worker 通过 PostgreSQL 唯一约束和租约防止重复入池。

### 10.6 批量供应 API

建议新增：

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

### 10.7 Microsoft OAuth Token 工具

参考 `outlookEmailPlus` 的 OAuth 工具能力，新增独立授权向导：

- Authorization Code + PKCE；
- 自动生成 authorize URL；
- 本机回调和远程部署“粘贴回调 URL”两种模式；
- state、code_verifier 和 callback session 有效期管理；
- Graph、IMAP 两套 scope 预设，避免把不同资源 scope 错误混用；
- 支持强制 consent；
- Token 换取后验证 refresh token 是否可用；
- 诊断 JWT audience、tenant、scope、过期时间和账号类型；
- 识别 `unauthorized_client`、`invalid_grant`、`AADSTS70000`、`AADSTS9002331` 等常见配置错误并给出可执行提示；
- 授权成功可选择创建新邮箱池账号或更新已有账号；
- Token 工具只向前端返回授权结果状态，不返回已保存 refresh token；
- OAuth flow 临时状态存 Redis，使用后立即删除。

建议接口：

```text
POST /admin/api/v2/mail/outlook/oauth/prepare
GET  /admin/api/v2/mail/outlook/oauth/callback
POST /admin/api/v2/mail/outlook/oauth/exchange
POST /admin/api/v2/mail/outlook/oauth/verify
POST /admin/api/v2/mail/outlook/oauth/save-to-pool
GET  /admin/api/v2/mail/outlook/oauth/scopes
```

### 10.8 Graph/IMAP 能力路由

每个 Outlook 邮箱记录可用通道：

```text
graph
imap
both
unknown
```

调度要求：

- 默认优先 Graph，失败时只在错误类型允许的情况下回退 IMAP；
- 缓存账号的通道能力和最近成功通道；
- Graph/IMAP Token 的 resource/audience 必须匹配；
- IMAP host 支持 `outlook.office365.com` 和 `outlook.live.com`，按账号类型和探测结果选择；
- XOAUTH2 认证失败、文件夹不存在、Token scope 错误分别分类；
- 支持 Inbox、Junk Email、Deleted Items 的 provider 文件夹映射；
- 批量刷新使用分布式锁、限流、超时和 SSE 进度；
- 通道状态不得因一次瞬时失败永久失效。

### 10.9 项目隔离邮箱池

吸收 `outlookEmailPlus` 的项目维度语义，邮箱领取至少包含：

```text
project_key
caller_id
task_id
purpose
expected_sender
expected_field=verification_code|verification_link
lease_ttl
```

状态机：

```text
available → leased → success_reusable | used | cooling | invalid
```

要求：

- 同一项目已成功使用过的邮箱不再次分配给该项目；
- 长期 Outlook/iCloud 邮箱成功后可回到 `available`，允许其他项目复用；
- 临时邮箱可保持一次性语义；
- `claim-complete`、`claim-release` 都要求 lease token；
- lease 过期自动回收；
- caller/task 幂等，同一任务重复申请返回原 lease；
- 支持指定 provider、邮箱组、标签、域名和账号能力过滤；
- 池空时按策略触发 Entra 官方供应、iCloud 创建或临时邮箱 provider，不能无限创建。

外部接口：

```text
POST /api/v2/mail-pool/claim
POST /api/v2/mail-pool/{lease_id}/complete
POST /api/v2/mail-pool/{lease_id}/release
GET  /api/v2/mail-pool/{lease_id}/messages/latest
GET  /api/v2/mail-pool/{lease_id}/verification
```

### 10.10 验证码和验证链接提取

- 同时提取验证码与验证链接；
- 支持按任务指定只返回其中一种；
- 解析 subject、text、HTML 和常见编码；
- 支持 `AAA-BBB`、纯数字、字母数字等规则；
- 支持按邮箱组配置 sender、关键词、验证码长度和正则；
- 规则提取先执行，低置信或未命中时才调用可选 AI fallback；
- AI fallback 使用固定 JSON schema：code、link、confidence、reason；
- 记录提取通道、规则、耗时和置信度，不保存敏感完整正文；
- 支持按 received_after 和 message UID 防止返回历史验证码；
- 支持 Inbox/Junk 多目录并行或受控轮询；
- 每个 lease 保留已返回 message id，避免重复消费。

### 10.11 批量管理与号池维护

- 1 万级账号批量导入采用流式解析和后台任务，禁止把全量记录一次渲染到浏览器；
- 批量启用、禁用、分组、标签、测试、刷新、导出和删除；
- 失效账号检测支持 preview → confirm → execute；
- 刷新任务支持 selected/all、并发、暂停、取消和断线恢复；
- 提供账号 compact summary，列表不加载邮件和秘密字段；
- 虚拟滚动、服务端分页和查询索引；
- 提供池总量、available、leased、cooling、invalid、成功率和平均取码时长；
- 支持按 provider、项目、组、标签、状态和最近使用时间筛选。

### 10.12 邮箱 Provider 插件

定义统一插件契约：

```python
class MailProviderPlugin(Protocol):
    manifest: ProviderManifest
    config_schema: dict
    async def test_connection(self, config_ref: str) -> HealthResult: ...
    async def create_mailbox(self, request: MailboxRequest) -> Mailbox: ...
    async def list_messages(self, mailbox: Mailbox, query: MessageQuery) -> list[Message]: ...
    async def get_message(self, mailbox: Mailbox, message_id: str) -> Message: ...
    async def delete_mailbox(self, mailbox: Mailbox) -> None: ...
```

插件功能：

- 安装、卸载、启停、版本和健康检查；
- JSON Schema 驱动配置表单；
- provider 与域名选择解耦；
- 内置 Outlook Graph、通用 IMAP、CFMail、GPTMail、MoeMail；
- 第三方插件运行在受限 Worker/进程，不能任意 import 主程序内部模块；
- 安装包必须有来源、hash 和可选签名校验；
- 不提供从任意 URL 下载并立即执行未审核代码的默认路径。

### 10.13 浏览器扩展与外部接码 API

可选 Chrome/Edge Manifest V3 扩展：

- 从指定项目邮箱池领取邮箱；
- 一键复制邮箱；
- 查询验证码或验证链接；
- 完成/释放当前 lease；
- 本地保存当前任务和有限历史；
- 后端地址和 API Key 可配置；
- extension id/CORS allowlist；
- 不在页面 content script 中暴露管理员 Key；
- 使用独立最小权限外部 API Key。

外部 API 支持：

- API Key scope；
- project/caller 范围；
- 邮箱组和 provider 范围；
- IP allowlist；
- 速率限制；
- request id；
- Webhook 回调；
- 审计和用量统计。

### 10.14 通知、Webhook 与可观测性

- 邮箱收到目标邮件时可触发 Webhook、Email、企业微信、钉钉、Slack 等 adapter；
- 通知按用户、项目、邮箱组和关键词配置；
- Webhook 支持签名、Token、超时、重试和死信；
- Dashboard 提供邮箱池、验证码提取、外部 API、供应任务和系统活动视图；
- 记录 Graph/IMAP 成功率、Token 刷新、取码耗时、供应成功率、池命中率和重复使用率；
- 所有通知 payload 默认脱敏；
- Telegram 可作为普通通知 adapter，但不作为 Captcha provider。

### 10.15 参考项目采纳边界

#### `LainsNL/OutlookRegister`

- 核对提交：`f405a0a8d86fe2e3cc2680f6c8d9ac794407edde`；
- 使用 Outlook Web、Patchright/Playwright、代理和页面验证码创建个人账号；
- 可在注册后获取 OAuth Token；
- 仓库未提供许可证，因此不复制、移植或派生其源码；
- 仅用于理解输出格式、流程状态和用户需求，不作为 OmniBridge 官方供应实现。

#### `lzc-shake/create-outlook-mail`

- 仓库：https://github.com/lzc-shake/create-outlook-mail
- 核对提交：`9597f1e1d8a0231232cc49cfab4db9c936023747`；
- 技术：Node.js + Puppeteer + `puppeteer-extra` / stealth；本地 Chrome `executablePath`；
- 定位：**半自动** Outlook.com 消费者账号 Web 注册与登录，不是 Microsoft Graph/Entra 官方租户供应；
- 脚本：
  - `create_outlook.js`：按 `gmail.txt`（`firstName,lastName,password`）批量打开注册页，成功写入 `outlook.txt`；
  - `login_outlook.js`：按 `outlook.txt`（`email,password`）自动登录已有账号；
- 人机验证：README 明确验证码需**人工完成**（“人机验证那里看人品能不能爆发”），其余流程可自动；关闭浏览器后可继续；
- 许可证：仓库未提供许可证，因此**不复制、移植或派生其源码**；
- 采纳边界：
  - 仅作**外部半自动个人号注册路线参考**（流程阶段、输入输出格式、人工过盾断点）；
  - **不得**并入 OmniBridge 主进程或官方供应 Worker；
  - 若运维侧需要个人号产能，应以**独立 sidecar / 人工值守工具**运行，产出凭据经审核后走「个人 Outlook OAuth / 凭据导入入池」路径；
  - OmniBridge 官方批量供应仍只使用 Microsoft 365/Entra Graph 管理接口。

#### `SeseydOw/Hotmail-Outlook-Create-Account-Register-Auto`（**负面参考 / stub only**）

- 仓库：https://github.com/SeseydOw/Hotmail-Outlook-Create-Account-Register-Auto
- 宣传名：HotmailBot Pro；核对提交：`7024bb1615c2`（近期多为 `LOG` 占位提交）；
- README 声称：Hotmail/Outlook 批量创建、内置 captcha 绕过、指纹伪装、代理轮换、多线程（含夸张吞吐描述）；
- 许可证：MIT（`LICENSE` 存在）；
- **源码审查结论（stub only）**：
  - 仓库主体为 .NET Framework 4.8 WinForms 壳（`Hotmail/Program.cs`、`Form1.cs`）+ `IgyxUI` 皮肤包 + `.vs`/`obj` 缓存；
  - 有效业务逻辑几乎为空：`Start_Click` 仅 `MessageBox.Show("started")`，**无**注册 HTTP/浏览器自动化、**无** captcha solver、**无**代理池、**无**账号导出实现；
  - Languages 统计仅约 2–3KB C# 业务相关体量，与 README 功能清单严重不符；
- 采纳边界：
  - **仅作负面参考**：记录「营销 README ≠ 可运行注册机」，避免后续误采信 stars/forks；
  - **不得**依赖、vendoring、二次封装或作为 Outlook 产能来源；
  - **不得**因 MIT 许可而假定存在可复用实现——许可覆盖的是空壳 UI，不是注册引擎；
  - OmniBridge 官方路径不变：M365/Entra Graph 组织供应 + 个人号 OAuth/凭据导入；半自动个人号仅可参考有真实脚本的外部工具（如 `lzc-shake/create-outlook-mail`），且进程外运行。

#### `ZeroPointSix/outlookEmailPlus`

- 核对提交：`ee8d76938dbc53d755d4d940004168294d02ba5a`；
- Apache-2.0；
- 可参考 OAuth PKCE、Graph/IMAP、邮箱池、项目隔离、验证码提取、插件、扩展、通知和可观测性设计；
- 如复用代码，必须保留许可证、版权和 NOTICE，并先做安全与依赖审查；
- OmniBridge 使用 PostgreSQL/Redis 和持久 Workflow 重构，不能直接照搬其 Flask/SQLite 运行模型。

## 11. iCloud Privacy Mail 模块

### 11.1 部署模型

新增 Go 或独立 Python sidecar，以 Compose 内部服务运行：

```text
icloud-privacy-mail:8787
```

要求：

- 默认不映射公网端口；
- 主服务通过 Docker 内部网络调用；
- sidecar 使用独立数据卷和 healthcheck；
- 支持单用户和多管理员 owner 隔离；
- sidecar 故障不得拖垮 API 主服务；
- 支持协议版本和数据库 schema 独立升级；
- 不允许在源码、需求文档、日志或 Git 中保存 Apple 密码和应用专用密码。

### 11.2 Apple 登录与会话

支持：

- Apple SRP 登录；
- 受信任设备或短信 2FA；
- Apple Account 管理接口登录态；
- iCloud Web 登录态；
- 登录状态检测、续期和保活；
- 多 Apple ID 独立会话；
- 登录态失效后明确标记 `login_required`，不得无限重试锁定账号。

Apple ID 密码、Cookie、SCNT、session ID、API token 和 IMAP 应用专用密码必须通过凭据保险库存储，不得进入普通配置 JSON。

### 11.3 隐私邮箱创建

- 支持 Apple Account 新接口和 iCloud Web 旧接口；
- 支持手动单个创建、批量创建和定时创建；
- 创建频率、每轮数量、累计上限均可配置；
- 实施每 Apple ID、每通道和全局三级限流；
- 遇到 429、502、503、504 进行有限退避；
- 每个邮箱记录来源 Apple ID、创建通道、创建时间和使用状态；
- 不以固定“每小时 20/5、累计 750”作为不可修改硬编码，应作为安全默认值；
- 支持创建计划暂停、恢复、取消及重启后恢复。

### 11.4 iCloud IMAP 取码

- 使用 `imap.mail.me.com:993`；
- 使用 Apple 应用专用密码认证；
- 应用专用密码必须由用户在管理台秘密输入框、Docker Secret 或受控环境变量中主动提供；
- 系统不得内置、硬编码、自动猜测或从仓库读取默认应用专用密码；
- 每个 Apple/iCloud 账号可以绑定独立的应用专用密码 secret reference；
- Vue 页面保存成功后只显示 `已配置` 和脱敏提示，不得回显原值；
- 用户更换密码时执行“新密码连接测试 → 加密保存 → 切换引用”，失败时保留旧引用；
- 支持用户主动撤销、替换和测试应用专用密码；
- 支持连接检测和凭据失效识别；
- 按收件人、发件人、关键词和接收时间过滤；
- 保存 IMAP UID 游标，避免重复扫描全部邮件；
- 支持批量同步多个隐私邮箱；
- 对验证码内容进行内存短暂处理，不持久化完整邮件正文；
- 应用专用密码只能通过环境变量、Docker Secret 或加密凭据表注入。

建议环境变量只保存秘密引用而非明文：

```text
ICLOUD_IMAP_APP_PASSWORD_FILE=/run/secrets/icloud_imap_app_password
ICLOUD_CREDENTIAL_KEY_ID=...
```

### 11.5 邮箱领取与平台标签

同一邮箱支持独立标签：

```text
openai_registered
grok_registered
reserved_openai
reserved_grok
disabled
```

需求：

- 同一邮箱允许分别用于 OpenAI 和 Grok，但同一平台只能成功使用一次；
- 领取使用数据库租约和唯一约束，避免多 Worker 重复领取；
- 失败任务按错误类别决定释放、冷却或禁用；
- 注册成功原子写入平台标签；
- 支持从现有账号邮箱反向回填标签；
- 管理台显示邮箱来源、状态、Apple ID、平台标签和最近取码时间。

## 12. 统一邮箱编排与故障切换

### 12.1 Provider 范围

除现有 MoeMail、YYDS、GPTMail、CFMail 和新增 Outlook/iCloud 外，接口应允许通过插件增加：

- Cloudflare Temp Email；
- Inbucket；
- DuckMail；
- TempMail.lol；
- 自建 HTTP 邮箱 API。

不要求首个版本全部实现，但 provider SDK 必须稳定。

### 12.2 统一接口

```python
class MailProvider:
    def health(self) -> ProviderHealth: ...
    def acquire(self, purpose: str, lease_ttl: int) -> MailboxLease: ...
    def wait_for_code(self, lease: MailboxLease, query: CodeQuery) -> str: ...
    def commit(self, lease: MailboxLease, result: RegistrationResult) -> None: ...
    def release(self, lease: MailboxLease, reason: str) -> None: ...
```

### 12.3 调度能力

- provider 优先级、权重和按平台启用；
- 健康探测、熔断、半开恢复；
- 邮箱创建失败或收码超时时自动切换下一个 provider；
- 每个 provider 独立并发和速率限制；
- 邮箱租约必须持久化，可在主进程重启后回收；
- 记录 provider 成功率、平均收码时间和失败原因；
- 支持按域名黑名单阻止被目标平台拒绝的邮箱域名；
- 任务切换邮箱时不得重复消费已经成功验证的地址。

## 13. 稳定出口与代理运行时

### 13.1 组件

可选 Compose 编排：

```text
warp-proxy   # SOCKS5 稳定出口
privoxy      # SOCKS5 转 HTTP
flaresolverr # Cloudflare clearance
proxy-agent  # 节点健康、租约和出口身份管理
```

### 13.2 代理管理

- 支持单代理、代理组、轮询、随机、sticky；
- 支持账号绑定、注册任务绑定和媒体任务绑定；
- 每节点并发上限、速率限制和故障冷却；
- 支持 HTTP、HTTPS、SOCKS5 以及用户名密码；
- 日志和 API 统一隐藏代理密码；
- 代理测试返回出口 IP、国家/地区、延迟和目标站连通性；
- 代理健康结果持久化到 PostgreSQL，短期租约放 Redis；
- 禁止后台健康检测无限并发扫描。

### 13.3 出口一致性

以下步骤默认应保持同一 sticky 出口：

```text
注册 HTTP Session
Castle SDK
实页 Turnstile
邮箱 API（按 provider 配置）
OAuth Consent
账号首次测活
```

如果业务步骤需要不同出口，必须在配置和任务日志中显式标明。代理切换后需要重新创建浏览器和 HTTP Session，禁止继续复用旧出口生成的指纹或 Cookie。

### 13.4 Clearance

- FlareSolverr 仅处理确实需要浏览器挑战的链路；
- Clearance 必须按域名、代理出口和 User-Agent 绑定；
- 过期自动刷新，失败有限重试；
- Cookie 加密存储且不得通过管理 API 明文返回；
- 不得将 FlareSolverr 暴露到公网。

## 14. 持久工作流与任务队列

### 14.1 适用任务

- OpenAI/Grok 注册；
- Device OAuth；
- Token 刷新；
- 图片和视频；
- 搜索聚合；
- PPT/PSD；
- iCloud 定时创建和 IMAP 同步；
- Sub2API/NovaApi/CPA 投递；
- 备份、清理和媒体迁移。

### 14.2 实现要求

- PostgreSQL 保存任务权威状态；
- Redis Streams、可靠队列或等价机制负责分发；
- 每个任务必须有 `idempotency_key`；
- 支持 lease、heartbeat、ack、retry、dead-letter；
- Worker 崩溃或部署重启后自动回收超时 lease；
- 用户取消必须能传递到浏览器、HTTP 轮询和子进程；
- 每类任务独立并发、超时和重试策略；
- 禁止在 Web Worker 内用不可恢复的普通线程作为唯一任务状态；
- 任务事件可通过 SSE/WebSocket 实时展示。

## 15. 凭据保险库、配额与扩展能力

### 15.1 凭据保险库

- 使用 envelope encryption：主密钥只从环境变量、Docker Secret 或 KMS 获取；
- 数据库仅保存密文、key id、版本和 nonce；
- 支持主密钥轮换和批量重加密；
- 按凭据类型和用途控制读取权限；
- 审计谁在何时读取或更新秘密；
- 应用专用密码、OAuth Token、SSO、Cookie、邮箱凭据和代理密码全部纳入保险库；
- 备份默认保持密文，恢复时验证 key id 可用性。

### 15.2 配额与成本治理

- 按用户/API Key/provider/账号/模型统计请求与 Token；
- 图片、视频、搜索和文件任务独立计量；
- 支持日/月配额、并发限制和预算告警；
- 支持达到阈值时拒绝新任务但允许查询已有任务；
- 账号余额、套餐和重置时间统一展示；
- 防止无限重试导致外部 Captcha、代理或存储费用失控。

### 15.3 进一步的 API 能力

在核心范围稳定后，增加：

```text
POST /v1/audio/transcriptions
POST /v1/audio/speech
POST /v1/files
GET  /v1/files/{file_id}
DELETE /v1/files/{file_id}
```

并支持：

- 语音转文字和文字转语音；
- 文件上传、下载和生命周期；
- 对话会话复用；
- 工具调用和可配置 MCP/外部工具适配；
- provider capability 自动发现；
- 不支持的能力返回标准错误，不静默降级到错误模型。

## 16. 产品功能范围扩展

本节定义在 ChatGPT、Grok、多模态和注册能力之上的产品功能，目标是使最终功能范围成为参考项目的超集。各功能按优先级分为：

- P0：统一网关核心能力，首个正式版本必须具备；
- P1：生产管理与用户工作台能力；
- P2：高级自动化和生态能力，可在核心稳定后启用。

### 16.1 统一 Web 聊天工作台（P0）

提供无需额外客户端即可使用的 Web Chat：

- 新建、重命名、归档和删除会话；
- OpenAI/Grok 模型切换；
- 流式输出、停止生成、重新生成、编辑后重试；
- Markdown、代码高亮、公式、表格和 Mermaid；
- 推理内容折叠展示；
- 图片、音频、视频和普通文件附件；
- 联网搜索开关和引用卡片；
- 图片生成、图片编辑和视频生成入口；
- 工具调用过程和结果可视化；
- 会话导出 Markdown、JSON、PDF；
- 可配置会话保留周期和自动清理；
- 移动端自适应和可选 PWA。

会话数据支持仅本地保存、服务端加密保存和完全不保存三种策略。

### 16.2 Prompt 与模板中心（P1）

- 系统 Prompt、用户 Prompt 和团队 Prompt；
- 分类、标签、收藏和全文搜索；
- 变量模板，例如 `{{language}}`、`{{audience}}`；
- Prompt 版本管理、差异比较和回滚；
- 导入/导出 Markdown、JSON；
- 按模型和 provider 指定默认 Prompt；
- Prompt 使用次数、成功率和平均成本统计；
- 管理员可发布只读模板；
- 敏感模板内容加密保存。

### 16.3 Agent、工具调用与 MCP（P1）

- 兼容 OpenAI function calling；
- 兼容 Anthropic tool use；
- 支持 MCP Server 配置、启停和健康检查；
- 支持 HTTP/OpenAPI 工具适配；
- 每个工具配置超时、并发、权限和网络访问范围；
- 工具调用需在管理台展示入参、结果和耗时；
- 高风险工具支持人工确认；
- 工具执行进程隔离，禁止默认访问宿主机文件系统和 Docker Socket；
- 支持 Agent 最大步骤数、总超时和预算限制；
- Agent 中断后可以查看已完成步骤，不自动重复有副作用的工具。

### 16.4 文件、知识库与 RAG（P1）

新增：

```text
POST   /v1/files
GET    /v1/files
GET    /v1/files/{file_id}
DELETE /v1/files/{file_id}
POST   /v1/knowledge-bases
POST   /v1/knowledge-bases/{id}/files
POST   /v1/knowledge-bases/{id}/search
DELETE /v1/knowledge-bases/{id}
```

功能：

- PDF、DOCX、PPTX、XLSX、TXT、Markdown、HTML、图片等文件；
- 文本提取、OCR、分段和元数据；
- 可插拔 embedding provider；
- PostgreSQL pgvector 或外部向量数据库；
- 混合检索、重排、过滤和引用；
- 文件和知识库按用户、项目隔离；
- 支持增量更新、重建索引和删除传播；
- 回答必须能返回文件名、页码或段落引用；
- 文件解析和索引使用异步任务；
- 上传文件执行类型校验、病毒扫描接口和容量限制。

### 16.5 多模态创作工作区（P1）

在基础图片/视频 API 上增加：

- 图片和视频资产库；
- 文件夹、标签、收藏和全文搜索；
- 按模型、账号、尺寸、时间和任务状态过滤；
- 图片对比、历史版本和派生关系；
- 批量下载、删除、移动和重新生成；
- 图片编辑画布、mask 绘制、裁切和参考图排序；
- 视频任务时间线、封面和预览；
- Prompt、seed、模型参数和生成来源完整追踪；
- 内容去重和存储哈希；
- 可配置内容安全检查和人工复核状态。

### 16.6 语音与实时交互（P1）

- Speech-to-Text；
- Text-to-Speech；
- Web 端录音上传；
- 流式转写；
- 可选实时语音会话；
- 多语言和声线选择；
- 音频文件管理、时长和格式限制；
- 字幕导出 SRT/VTT；
- 语音任务独立计量和并发控制。

### 16.7 账号生命周期自动化（P0）

- OpenAI/Grok 账号统一视图及 provider 专属详情；
- 批量导入、导出、分组、标签、启停和删除；
- Token 到期预测和自动刷新；
- 额度、套餐和重置时间同步；
- 账号健康评分和调度优先级；
- 失效、风控、限流、无额度等状态分类；
- 清理操作先预览后执行；
- 支持自动禁用、自动恢复和人工锁定；
- 账号变更历史和审计；
- 支持将指定账号固定绑定到 API Key、用户或项目；
- 支持跨 provider 的备用模型策略，但不得把不兼容请求静默路由到错误能力。

### 16.8 模型路由与策略中心（P0）

- 模型别名，例如把内部模型映射到稳定公开名称；
- provider 优先级和权重；
- 按 API Key、用户、项目、时间段和地区应用策略；
- 按延迟、健康、剩余额度和成本动态路由；
- 主模型失败后按可配置顺序 fallback；
- 严格能力匹配：vision、tools、search、image、video、audio；
- 支持 A/B 测试和灰度发布；
- 路由决策可解释，并写入请求 trace；
- 管理台提供策略模拟器，不实际调用上游即可查看命中结果。

### 16.9 用户、项目和权限（P1）

- 多用户和多项目；
- RBAC：超级管理员、管理员、运营、开发者、只读审计；
- API Key 归属用户和项目；
- 项目独立配额、模型白名单、工具权限和存储空间；
- 用户邀请、禁用和会话撤销；
- 可选 OIDC/SAML 单点登录；
- 管理员操作需要审计；
- 危险操作支持二次确认和可选 MFA；
- 个人数据导出与删除流程。

#### 16.9.1 首次安装默认管理员

全新数据库首次启动时创建 bootstrap 管理员：

```text
username: root
password: OmniBridge
role: super_admin
```

规则：

- 只在用户表完全为空时创建一次；
- 现有 grokcli-2api 安装升级时，把已有管理员密码 hash 迁移/映射给 `root`，不得重置成默认密码；
- 可通过 `OMNIBRIDGE_BOOTSTRAP_ADMIN_USERNAME` 和 Docker Secret 覆盖默认值；
- 首次使用默认密码登录后必须立即修改密码；
- 修改前只允许访问改密、会话状态和基础健康接口；
- 管理台持续显示高优先级安全提示；
- 默认密码登录、改密和失败尝试写入审计；
- 密码只保存强哈希，不保存明文；
- 创建第二个 super_admin 前不能删除唯一 root；
- 生产模式可通过策略要求启动时必须提供自定义 bootstrap secret，但保留 `root / OmniBridge` 作为明确的全新安装默认值；
- 旧的仅密码登录接口在兼容期内视为 `username=root`，并逐步迁移到用户名+密码接口。

建议登录接口：

```text
POST /admin/api/v2/auth/login
POST /admin/api/v2/auth/change-password
GET  /admin/api/v2/auth/session
POST /admin/api/v2/auth/logout
```

### 16.10 用量、计费与报表（P1）

- 按时间、用户、项目、API Key、provider、模型和账号统计；
- 输入、输出、缓存 Token 分开统计；
- 图片、视频、音频、搜索、Captcha 和文件任务独立计量；
- 可配置内部单价和成本估算；
- 日报、周报、月报；
- CSV/JSON 导出；
- 预算阈值和异常用量告警；
- 管理台展示成功率、P50/P95、首 Token 时间和 fallback 次数；
- 原始用量事件保留周期可配置，聚合数据长期保存。

### 16.11 Checkout 与订阅辅助任务（P2，可选）

仅在合法授权、人工确认和上游允许的场景启用：

- 创建官方 Checkout Session；
- 提取并保存最终支付链接；
- 查询任务状态和过期时间；
- 支持 UPI/PIX 等 provider adapter，但各地区实现隔离；
- 支付步骤必须使用明确的 sticky 出口；
- 不保存银行卡号、CVV 等支付敏感数据；
- 不自动执行最终支付确认；
- 每次创建、重试和代理切换都写入审计；
- 通过功能开关默认关闭；
- Checkout 失败不得影响已注册账号保存。

### 16.12 第三方集成与通知（P1）

- 通用 Webhook，支持签名、重试和死信；
- 注册成功/失败通知；
- Token 失效、账号池低水位、预算和磁盘告警；
- Sub2API、NovaApi、CLIProxyAPI、CPA 多目标投递；
- 可选邮件、企业微信、钉钉、Slack 等通知 adapter；
- 通知模板和事件订阅；
- Webhook payload 默认脱敏；
- 外部投递支持幂等键和重放保护。

### 16.13 备份、恢复和更新中心（P1）

- 管理台创建、下载、验证和删除备份；
- PostgreSQL、配置、密文凭据、媒体元数据和 iCloud sidecar 联合备份；
- 本地、WebDAV、S3/R2 备份目标；
- 定时备份和保留策略；
- 恢复前兼容性检查和预览；
- GitHub Release 更新检查；
- 展示版本、更新日志和数据库 migration；
- 更新前自动备份；
- 支持回滚到上一镜像和上一兼容 schema；
- 禁止从未经配置和校验的任意 URL 下载更新包。

### 16.14 运营与内容安全（P1）

- 可配置关键词规则和内容策略；
- API Key、用户、IP 级速率限制；
- 滥用检测和异常请求告警；
- 图片、视频和文件内容审核接口；
- 误判支持人工复核；
- 管理员可查询但不得随意查看用户完整秘密内容；
- 数据保留、匿名化和删除策略；
- 安全事件导出和审计检索。

### 16.15 开发者体验（P1）

- 自动生成 OpenAPI 文档；
- Swagger/ReDoc；
- OpenAI/Anthropic 兼容示例；
- Python、JavaScript、curl 示例；
- API Key 权限和调用范围说明；
- 统一错误码、request id 和 retry-after；
- Webhook 和 provider SDK 文档；
- 沙箱/测试模式，避免真实消耗；
- 配置校验命令和部署前诊断；
- 完整升级、回滚和故障排查手册。

## 17. Vue 3 管理台

### 17.1 技术栈

- Vue 3；
- TypeScript；
- Vite；
- Vue Router；
- Pinia 或同类状态管理；
- 统一 API Client；
- 支持 SSE/WebSocket 实时任务进度。

### 17.2 视觉方向：专业极客风格

Vue 3 管理台必须延续现有代码中已经形成的视觉语言，而不是改成普通企业白色后台：

- 默认深色主题，背景基准接近现有 `#09090b` / `#07090f`；
- 主强调色使用现有青色 `#22d3ee`，辅助使用靛蓝/紫色；
- 字体沿用 Geist/Inter，账号 ID、Token mask、日志和指标使用 JetBrains Mono/Geist Mono；
- 使用克制的 cyan glow、网格、扫描线或微弱噪点，不使用影响阅读的强霓虹和持续动画；
- Dashboard 采用“运行控制台/可观测性驾驶舱”风格；
- 注册任务、Workflow、Proxy、Solver 使用节点图、时间线、状态灯和终端日志；
- 数据表保持高信息密度，支持固定列、虚拟滚动、快捷过滤和键盘操作；
- 提供全局命令面板 `Ctrl/Cmd + K`；
- 支持暗色、亮色和跟随系统；亮色不是简单反色；
- 状态不能只依赖颜色，必须同时显示图标和文字；
- 对比度满足 WCAG 2.1 AA，并支持 `prefers-reduced-motion`；
- 危险操作使用明确确认，不用炫酷动效掩盖风险。

建议设计关键词：

```text
Cyber Observatory
Developer Console
AI Operations Cockpit
Neo Terminal
High-density Data Grid
```

禁止：

- 大面积高饱和渐变；
- 每个卡片都发光；
- 牺牲可读性的纯视觉特效；
- 在前端源码硬编码账号、Token、密码或真实邮箱。

### 17.3 设计令牌

```text
color.bg.base       #09090b
color.bg.panel      #0f0f12
color.bg.elevated   #18181b
color.border        rgba(255,255,255,.08)
color.brand         #22d3ee
color.brand.alt     #818cf8
color.success       #4ade80
color.warning       #fbbf24
color.danger        #f87171
font.sans           Geist, Inter, system-ui
font.mono           Geist Mono, JetBrains Mono, monospace
radius.panel        12px
shadow.panel        0 16px 40px rgba(0,0,0,.45)
```

这些令牌作为初始基准，最终需通过主题系统实现，不允许散落在组件中。

### 17.4 页面范围

至少包含：

- 登录和首次设置；
- 总览 Dashboard；
- 统一 Web Chat、会话历史和附件；
- Prompt 与模板中心；
- Agent、工具和 MCP 管理；
- 文件与知识库管理；
- 多模态创作工作区；
- 音频和实时语音任务；
- OpenAI 账号管理；
- Grok SSO 账号管理；
- xAI OAuth 账号管理；
- 统一账号分组和标签；
- 注册中心；
- Outlook 邮箱池；
- Microsoft 365/Entra 批量供应预览、任务、进度、失败重试和自动入池结果；
- Microsoft OAuth Token 授权向导、Scope/Audience 诊断和自动入池；
- Graph/IMAP 通道能力、批量刷新和失败分类；
- 邮箱池项目隔离、外部 API Key、领取历史和租约；
- 验证码/验证链接规则、AI fallback 和提取日志；
- 邮箱 Provider 插件管理、配置 Schema 和健康检测；
- 浏览器扩展连接、权限和调用历史；
- iCloud Apple 账号、登录态、隐私邮箱、创建计划和 IMAP 状态；
- 统一邮箱 provider 健康、租约、熔断和成功率；
- Captcha Solver 状态；
- 持久工作流、死信任务和 Worker 状态；
- 凭据保险库状态与密钥轮换（永不显示秘密明文）；
- 模型目录；
- 图片和视频管理；
- PPT/PSD 任务；
- 代理配置和代理组；
- Sub2API/CLIProxyAPI/CPA 对接；
- API Key 管理；
- 用户、项目、RBAC 和登录会话；
- 模型路由策略与策略模拟器；
- Webhook、通知和第三方集成；
- 可选 Checkout/订阅任务；
- 用量、成本、预算、任务日志和实时监控；
- 内容安全、审计和数据保留；
- 系统设置、备份和更新。

### 17.5 迁移策略

- 第一阶段 Vue 3 只调用现有 API，不立刻删除旧静态管理台；
- 使用 `/admin-v2` 或构建开关并行测试；
- Vue 页面达到功能对等后再将 `/admin` 切换到新版；
- 至少保留一个版本周期的旧管理台回退入口；
- 所有秘密字段必须支持“已设置但不回传明文”的掩码语义。

## 18. 数据库需求

新增表建议：

```text
provider_accounts
provider_account_tokens
provider_account_groups
provider_model_capabilities
users
projects
roles
role_bindings
user_sessions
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
knowledge_base_files
knowledge_chunks
knowledge_citations
webhook_endpoints
webhook_deliveries
notification_rules
usage_budgets
checkout_tasks
mail_credentials
mail_aliases
outlook_tenants
outlook_provisioning_profiles
outlook_provisioning_jobs
outlook_provisioning_items
oauth_flow_audits
mail_channel_capabilities
mailbox_project_success
verification_extract_logs
external_mail_api_keys
mail_provider_plugins
mailbox_leases
mail_provider_health
icloud_accounts
icloud_login_states
icloud_mailboxes
icloud_creation_schedules
captcha_tasks
proxy_nodes
proxy_leases
clearance_sessions
credential_secrets
credential_key_versions
workflow_jobs
workflow_events
workflow_dead_letters
media_assets
media_asset_tags
media_asset_relations
media_tasks
audio_tasks
editable_file_tasks
external_delivery_jobs
audit_events
```

现有 Grok 表可以保留，通过 adapter 映射到统一 provider account 视图。禁止一次性重写现有账号表。

数据库 migration 要求：

- 可重复执行；
- 支持升级前备份；
- 支持回滚 schema；
- 不在 migration 日志输出秘密字段；
- 大表变更避免长时间锁表。

## 19. Sub2API、NovaApi 和 CPA

- 保留当前普通 Sub2API 的 Grok OAuth 推送实现；
- OpenAI OAuth 增加标准 Sub2API 推送；
- 对魔改 NovaApi 的特殊字段放入独立 adapter；
- 不允许把 NovaApi 特殊格式写死到通用 Sub2API Client；
- Grok/OpenAI 注册成功后可分别配置自动投递目标；
- 本地保存成功后再执行远程投递；远程失败不能导致本地账号丢失；
- 投递任务必须可重试并保存脱敏错误。

## 20. 可观测性与运维

- `/health` 展示数据库、Redis、OpenAI、Grok、Solver、iCloud、邮箱 provider 和代理运行时状态；
- `/metrics` 增加按 provider/模型/任务类型的指标；
- 使用 OpenTelemetry trace/span 贯通入口请求、账号选择、上游请求、Solver、邮箱和投递任务；
- 每次 API 调用记录 provider、账号、模型、首 Token 时间、总耗时和错误分类；
- 为文本、媒体、注册和工作流分别定义成功率、P95 延迟、队列等待等 SLI/SLO；
- 注册流程按阶段记录，不输出验证码、Token、Cookie 或完整邮箱凭据；
- 审计日志与业务日志分离，审计记录追加写且不可由普通管理员覆盖；
- 支持任务取消、超时、孤儿任务回收和死信告警；
- 支持 Prometheus 指标及可选 Grafana Dashboard；
- Docker Compose 默认不暴露 PostgreSQL、Redis、Solver、iCloud 和代理管理端口；
- 新增服务必须提供 healthcheck、readiness 和 restart policy。

## 21. 性能和可靠性要求

- Chat 请求不得因媒体任务阻塞主事件循环；
- 图片、视频、PPT、PSD 使用独立队列和并发限制；
- 注册、媒体、iCloud、投递和 Token 刷新使用不同的 Redis 锁空间；
- 多 Worker 下同一个 Refresh Token 不得并发刷新；
- 账号选择、状态更新和任务状态必须支持并发安全；
- 主进程重启后可恢复可恢复类型的异步任务；
- Solver、iCloud、WARP 或 FlareSolverr 崩溃不得导致 API 主服务退出；
- 支持至少两个 API Worker/实例共享 PostgreSQL 和 Redis；
- PostgreSQL 暂时不可用时停止领取新任务，禁止把状态静默回退到本地 JSON；
- Redis 暂时不可用时进入受控降级或拒绝需要分布式锁的写操作；
- 定义生产备份：PostgreSQL、媒体元数据、加密凭据、iCloud 数据卷和配置；
- 备份必须加密、校验、保留版本并定期执行恢复演练；
- 目标 RPO 不高于 15 分钟，目标 RTO 不高于 60 分钟；
- 支持滚动升级和数据库 migration 前置检查；
- 默认配置应适合 2 核/4 GB 环境，并提供高并发调优项。

## 22. 测试要求

### 22.1 单元测试

- OpenAI/Grok 模型分流；
- Token 刷新和冷却；
- Castle runner 输出解析；
- Captcha provider 和 SSRF 校验；
- Outlook Token 刷新、邮箱领取和释放；
- 图片/视频/PPT/PSD 状态机；
- Sub2API/NovaApi adapter；
- 秘密字段脱敏。

### 22.2 集成测试

- PostgreSQL + Redis 多 Worker；
- OpenAI/Grok 账号池故障切换；
- 实页 Solver 代理透传；
- Outlook Graph/IMAP 模拟服务；
- 媒体存储 local/WebDAV/S3；
- 注册成功后本地保存与远程投递；
- Vue 3 主要页面和权限检查。

### 22.3 回归测试

必须保证：

- 现有 71 个 Grok 账号可继续读取和调度；
- 原 `/v1/chat/completions`、`/v1/responses`、`/v1/messages` 行为兼容；
- 现有 API Key 和管理员密码不失效；
- 现有 Sub2API 推送脚本继续可用；
- 当前 CFMail + Gmail IMAP 链路继续可用；
- local legacy solver 仍可被选择。

## 23. 分阶段实施计划

### 阶段 0：重构准备

- 建立 provider、mail、captcha、task 抽象；
- 增加 migration 框架；
- 为现有 Grok API 和注册流程补齐测试；
- 建立功能开关和旧管理台回退机制。

### 阶段 1：Vue 3 管理台骨架

- 登录、Dashboard、账号、设置、日志页面；
- 对接现有 API；
- 与旧管理台并行运行。

### 阶段 2：OpenAI 账号与文本运行时

- OpenAI 账号导入/OAuth；
- OpenAI 账号池和 Token 刷新；
- 统一模型目录；
- Chat、Responses、Messages 自动分流。

### 阶段 3：增强注册、邮箱与网络基础设施

- Castle SDK runner；
- 实页 Turnstile Solver；
- Captcha provider 抽象；
- Outlook Token 邮箱池和 Alias；
- iCloud Privacy Mail sidecar、Apple 登录、2FA 和 IMAP；
- 统一邮箱租约、熔断和 provider 故障切换；
- 代理组、按任务 sticky 出口和可选 WARP/Privoxy；
- 凭据保险库和秘密迁移工具。

### 阶段 4：ChatGPT 协议注册

- 注册任务、进度、取消和恢复；
- 注册结果入 OpenAI 账号池；
- Sub2API/NovaApi 自动投递；
- 小批量验收后再开放批量注册。

### 阶段 5：图片、视频、搜索和文件

- 图片生成/编辑；
- 视频任务；
- 搜索及引用；
- 媒体存储和管理台；
- 文件上传、下载和生命周期；
- 可选语音转写和文字转语音。

### 阶段 6：PPT/PSD

- 可编辑文件任务；
- 任务恢复、预览和下载；
- 配额、清理和审计。

### 阶段 7：持久工作流、高可用和切换

- 将注册、媒体、iCloud、投递任务接入持久工作流；
- 压力测试；
- 多 Worker、Redis、PostgreSQL、Solver 和 sidecar 故障测试；
- 凭据轮换、备份恢复和灾难恢复演练；
- 安全审计；
- Vue 3 替换旧管理台；
- 发布迁移和回滚文档。

### 阶段 8：产品功能扩展

- 统一 Web Chat、会话和附件；
- Prompt 模板中心；
- Agent、工具调用和 MCP；
- 文件、知识库和 RAG；
- 多模态创作工作区；
- 语音与实时交互；
- 多用户、项目、RBAC 和用量报表；
- Webhook、通知、备份和更新中心；
- 可选 Checkout/订阅辅助任务。

## 24. 验收标准

### 必须通过

1. 原有 Grok API 和 71 个账号无数据丢失、无功能回退。
2. 至少一个 OpenAI 账号可导入、刷新、测活和完成文本请求。
3. `/v1/models` 能同时返回 OpenAI 和 Grok 模型，并正确分流。
4. 图片生成和编辑分别完成至少一次端到端请求。
5. 视频任务支持创建、轮询、完成和下载。
6. 搜索结果包含可追踪引用。
7. PPT 和 PSD 分别生成一个真正可编辑的结果文件。
8. Castle SDK 能生成非空、独立且不过度复用的 request token。
9. 实页 Turnstile 能从真实页面 callback 获取 token，并保持注册与 Solver 代理一致。
10. Outlook Token 邮箱池能导入、领取、取码、释放并识别失效 Token。
11. 经合法租户管理员授权后，Microsoft 365/Entra 批量供应能 dry-run 预览、批量创建、验证邮箱服务并自动加入指定池；重复执行相同幂等任务不得重复创建用户。
12. 个人 Outlook.com/Hotmail 能通过官方 OAuth 2.0 + PKCE 批量接入已有账号，完成 scope/audience 校验并自动入池；官方批量供应使用 Microsoft 365/Entra 租户模式。
13. Outlook 邮箱池支持 project_key/caller_id/task_id 幂等领取、同项目成功排除、跨项目复用和过期租约回收。
14. Graph/IMAP 能力路由、验证码/链接提取、插件 Provider、外部邮箱池 API 和浏览器扩展分别通过端到端测试。
15. Vue 3 管理台覆盖旧管理台全部核心功能，并通过专业极客风格、亮暗主题、响应式和 WCAG 2.1 AA 验收。
16. 产品界面显示 OmniBridge AI Gateway，同时旧包名、环境变量、响应头和 Docker 别名保持兼容。
17. 普通 Sub2API 现有 Grok 推送仍正常，OpenAI 推送可以独立配置。
18. 所有秘密字段在 API、日志和前端中正确脱敏。
19. 主服务重启后账号数据、任务记录和可恢复任务仍存在。
20. iCloud sidecar 能完成 Apple 登录状态检测、隐私邮箱创建和 IMAP 取码；应用专用密码由用户秘密输入或 Docker Secret 提供，系统无硬编码默认值且不得在页面回显。
21. 同一 iCloud 邮箱的 OpenAI/Grok 标签和租约在多 Worker 下不会冲突。
22. 邮箱 provider 故障时能熔断并切换，恢复后能自动进入半开探测。
23. 注册 HTTP、Castle 和实页 Turnstile 能使用同一 sticky 代理出口。
24. WARP、Privoxy、FlareSolverr 均可独立关闭，关闭后核心 API 仍正常运行。
25. 持久任务 Worker 被强制终止后，超时 lease 能被其他 Worker 回收且不重复提交不可幂等操作。
26. 主密钥轮换后历史凭据仍可读取，新写入凭据使用新 key id。
27. PostgreSQL、Redis、媒体目录和 iCloud sidecar 数据完成一次备份恢复演练。
28. Web Chat 能完成文本、附件、搜索、图片生成和会话导出。
29. Prompt 模板支持变量、版本和回滚。
30. Agent 工具具有权限、超时、步骤数和人工确认控制。
31. 知识库能够导入至少 PDF/DOCX/PPTX，并返回页码或段落引用。
32. 模型路由策略能按能力、健康和优先级选择 provider，并解释路由结果。
33. 多用户和项目权限隔离通过越权测试。
34. 用量报表能按用户、项目、API Key、provider 和模型导出。
35. Webhook 支持签名、幂等重试和死信处理。
36. 更新前自动备份并完成一次镜像回滚演练。
37. 可选 Checkout 功能默认关闭，且不保存支付卡敏感数据或自动确认最终支付。
38. OhMyCaptcha 支持 `bundled`、`sibling`、`custom`、`image` 四种来源；默认内置固定提交并保留 MIT LICENSE/NOTICE，`sibling` 能从任意 `${PROJECT_ROOT}/../ohmycaptcha` 构建，不硬编码 `/home/aoterniu`。
39. OhMyCaptcha 完成请求级 Proxy Lease、连接、canary、真实任务、熔断、fallback、取消和队列指标验收，且不暴露 client key/token。
40. 全新数据库可使用 `root / OmniBridge` 首次登录，登录后强制改密；已有安装升级后仍使用原管理员密码，不被默认密码覆盖。

## 25. 非目标范围

本期默认不包括：

- Telegram Bot 验证码 provider；
- 移除当前 PostgreSQL/Redis 架构；
- 强制迁移到 NovaApi；
- 删除 legacy local solver；
- 一次性替换现有 Grok 注册实现；
- 未经验证直接对现有生产数据库做破坏性迁移。

## 26. 参考与许可证要求

参考 `AuuCoder/gptGrok2api`、`yukkcat/chatgpt2api` 或其他开源项目时：

- 先核对文件级许可证和来源声明；
- 保留原始版权、MIT/Apache 等许可证文本；
- 不复制未知来源或许可证不兼容的代码；
- 在 NOTICE/文档中列明复用模块、原仓库和提交版本；
- 优先复用设计思想和标准接口，避免整段无审查复制。
