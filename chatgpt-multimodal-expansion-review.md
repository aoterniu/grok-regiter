# chatgpt-multimodal-expansion 代码审查

## 范围
- 目录：`/home/aoterniu/grokcli-2api`
- 重点文件：`grok2api/api_v2.py`、`grok2api/features.py`、`grok2api/providers/openai/*`、`grok2api/domain/routing/router.py`、`grok2api/app.py`、`grok2api/store/pg.py`

## 结论
本次改动把 OpenAI provider、统一路由和 PG schema 先搭起来了，但当前实现里有几处会直接影响生产可用性/灰度安全的缺陷，建议先修复再合并。

## 发现

### 1. `cooldown` 账号不会自动恢复，池子会被一次性错误永久耗尽
- 严重级别：高
- 位置：`grok2api/providers/openai/repository.py:134-150, 168-174`
- 问题：`select_account()` 只选择 `status='active'` 的账号；但 `mark_failure()` 对 429/5xx/网络错误会把账号状态改成 `cooldown`。`cooldown_until` 到期后，没有任何地方把 `cooldown` 再切回 `active`。
- 影响：任意一次瞬时失败都会把账号永久踢出轮询，随着时间推移 OpenAI 账号池会越来越小，直到全部不可用。
- 建议：
  - 不要把瞬时失败写成独立的非活跃状态；保留 `status='active'`，只靠 `cooldown_until` 控制冷却；或
  - 在选账号前/后台任务里把 `cooldown_until <= now()` 的账号原子恢复成 `active`。

### 2. Token 刷新没有分布式锁，多 worker 下会并发刷新同一账号
- 严重级别：高
- 位置：`grok2api/providers/openai/runtime.py:34-57`
- 问题：`_refresh_if_needed()` 在发现 token 即将过期后会直接发 refresh 请求，并回写新 token；这里没有任何 Redis/PG 锁。
- 影响：多请求命中同一过期账号时会并发刷新，若上游 refresh token 是轮换型，后到的刷新可能覆盖先到的结果，甚至把账号打成失效。
- 建议：复用现有项目的分布式锁思路，为 `account_id` 增加 refresh lock；拿不到锁时短暂等待并回读最新 token，避免重复 refresh。

### 3. 文档声明“统一路由需单独开关”，但代码实际上只要开 OpenAI runtime 就会改写旧 `/v1/*`
- 严重级别：中
- 位置：`grok2api/features.py:12-13`，`grok2api/app.py:4013-4023, 4213-4230`
- 问题：代码注释写的是“Unified routing is opt-in”，`.env.example` 也提供了 `FEATURE_UNIFIED_ROUTER`，但实际没有使用这个开关；只要 `FEATURE_OPENAI_RUNTIME=1`，`/v1/models` 和 `/v1/chat/completions` 就会进入统一模型/路由逻辑。
- 影响：灰度期无法只开放 `/openai/v1/*` 而保持旧 `/v1/*` 完全不变，和“增量上线、不影响 Grok 旧客户端”的目标不一致。
- 建议：补一个独立的 `unified_router_enabled()`，仅在该开关开启时接管旧 `/v1/*` 路径。

### 4. 同名模型跨 provider 冲突时，路由结果不可配置且会静默选中排序第一项
- 严重级别：中
- 位置：`grok2api/domain/routing/router.py:27-43`
- 问题：`all_models()` 明确保留了重复 `id`，但 `resolve()` 遇到精确匹配时直接返回 `exact[0]`。也就是说，只要 OpenAI 和 Grok 暴露同名模型，最终命中哪个 provider 取决于排序顺序，而不是策略配置。
- 影响：统一 `/v1/chat/completions` 下会出现“同一个 model 名称在不同环境路由到不同 provider”的不可预测行为，和需求文档里“同名模型冲突必须可配置处理”相违背。
- 建议：
  - 冲突时强制要求显式 provider / alias；或
  - 引入 provider 优先级策略并在冲突时明确决策，同时把决策暴露到管理配置中。

## 备注
- 审查时未发现与这些新模块对应的自动化测试用例；上述问题都值得补最少的单元/集成测试后再继续扩展。

## MD 文档审查补充

### 建议
需求文档和架构文档目前把“现有已实现基线”和“本轮新增目标”混写在一起，阅读时容易误判范围。建议改成 checklist 形式，把仓库里已经存在的能力先打勾，再把新增项保持未勾选，这样更利于排期、验收和回归。

### 按当前仓库现状可直接打勾的已实现能力

#### 现有基线能力（建议在需求文档中标记为已具备）
- [x] Grok OIDC / Device Code 登录链路（`grok2api/pool/accounts.py`、`grok2api/upstream/oidc_auth.py`）
- [x] SSO 导入、导出、持久化与设备流转换（`grok2api/admin/admin_routes.py`、`grok2api/pool/accounts.py`）
- [x] OpenAI Chat Completions 兼容接口（`grok2api/app.py`）
- [x] OpenAI Responses 兼容接口（`grok2api/app.py`、`grok2api/protocol/openai_responses.py`）
- [x] Anthropic Messages 兼容接口（`grok2api/app.py`、`grok2api/protocol/anthropic_compat.py`）
- [x] PostgreSQL + Redis hybrid 架构（`README.md`、`grok2api/store/pg.py`、`grok2api/store/redis_client.py`）
- [x] 多账号池轮询、冷却、禁用、配额踢出（`grok2api/pool/account_pool.py`、`grok2api/admin/settings_store.py`）
- [x] Token 自动续期与失败清理（`grok2api/pool/token_maintainer.py`、`grok2api/pool/auth.py`）
- [x] 模型健康探测与自动踢出（`grok2api/pool/model_health.py`）
- [x] 会话粘性 / Prompt Cache affinity（`grok2api/pool/conversation_affinity.py`）
- [x] 协议注册主流程（`grok2api/upstream/grok_build_adapter.py`）
- [x] 本地 Turnstile Solver + YesCaptcha（`turnstile-solver/`、`grok2api/upstream/grok_build_adapter.py`、`grok2api/captcha/`）
- [x] MoeMail / YYDS / GPTMail / CFMail 邮箱来源（`grok2api/upstream/moemail.py`）
- [x] Sub2API 对接（`grok2api/upstream/sub2api_client.py`、`scripts/push_to_sub2api.sh`）
- [x] CLIProxyAPI 导入/导出/推送（`grok2api/upstream/cliproxyapi_client.py`、`grok2api/pool/accounts.py`）
- [x] 现有静态管理台 `/admin` 与管理 API（`grok2api/app.py`、`grok2api/admin/admin_routes.py`）
- [x] `/health`、`/metrics`、任务日志、用量统计（`grok2api/app.py`、`grok2api/admin/usage_stats.py`、`grok2api/store/task_logs_pg.py`）
- [x] 出站代理池基础能力（`grok2api/upstream/proxy_pool.py`、`grok2api/admin/settings_store.py`）

#### 本轮扩展中已经落地的骨架
- [x] `provider_accounts` / `provider_account_tokens` / `provider_model_specs` / `media_tasks` 增量表（`grok2api/store/pg.py`）
- [x] OpenAI provider 基础仓储与运行时骨架（`grok2api/providers/openai/`）
- [x] `/openai/v1/*` 与 `/admin/api/v2/openai/*` 增量路由（`grok2api/api_v2.py`）
- [x] capability-aware 路由原型（`grok2api/domain/routing/router.py`）
- [x] feature flags 基础实现（`grok2api/features.py`）
- [x] 新 provider 凭据脱敏 / vault 初始实现（`grok2api/security/redaction.py`、`grok2api/security/vault.py`）

### 按当前仓库现状仍应保持未勾选的事项
- [ ] Vue 3 管理台 / `web-vue/`
- [ ] 图片生成 / 图片编辑 / 视频任务公共 API
- [ ] 独立 `/v1/search` 与 web search tool 统一实现
- [ ] PPT / PSD / editable-file-tasks
- [ ] Outlook 邮箱池（含 `mail_credentials` / `mail_aliases` / `mailbox_leases`）
- [ ] Outlook 参考路线已文档化：`lzc-shake/create-outlook-mail`（半自动个人号，外部参考，非内置实现）
- [x] Outlook 负面参考已文档化：`SeseydOw/Hotmail-Outlook-Create-Account-Register-Auto`（stub only，README≠源码）
- [ ] iCloud privacy mail sidecar
- [ ] Castle runner / 真实 `castleRequestToken`
- [ ] real-page Turnstile solver
- [ ] 持久工作流主实现（`workflow_jobs` / `workflow_events` 等）
- [ ] WARP / Privoxy / FlareSolverr 运行时编排
- [ ] 多用户 / 项目 / RBAC
- [ ] 知识库 / RAG / 文件上传生命周期

### 文档层面的具体修改建议
1. 把 `docs/chatgpt-multimodal-expansion-requirements.md` 第 1、2 节拆成“当前已具备”与“本次新增目标”两栏。
2. 把 `docs/chatgpt-multimodal-expansion-architecture.md` 中已存在的现网能力标注为“复用现有实现”，避免给人“一切都未开始”的印象。
3. 对 `Outlook / iCloud / Vue 3 / Workflow / Media` 这类尚未落地的大模块，建议单独标注“规划中”。
4. 验收标准建议区分：
   - 现有基线回归项；
   - 本轮新增能力验收项；
   - 远期扩展项（不进入本轮 blocking 条件）。

## 注册链路运行验证补充

### 验证目标
尝试按以下链路验证现网可用性：
- 发验证码 → IMAP 收码 → 验证 → OhMyCaptcha 求解 → 创建账号 → SSO
- 同时覆盖：
  1. Captcha Solver
  2. 注册协议（Grok Registration）
  3. 邮箱系统（Mail Provider）
  4. 代理系统
  5. 架构与部署

### 实际验证结果

#### 1. Captcha Solver
- [x] 本地 inline Turnstile solver 可用。
- [x] `/health` 与 `/admin/api/status` 显示 `registration.available=true`、`local_solver_ready=true`。
- [x] 容器内 `http://127.0.0.1:5072/health` 可正常返回状态。
- [ ] OhMyCaptcha 端到端未验证通过；当前仅确认 Docker DNS `ohmycaptcha` 可解析，直接探测 `http://ohmycaptcha:8000/health` 返回 404，说明至少健康检查路径未与当前部署对齐，不能据此认定 OhMyCaptcha 已可用于真实求解。

#### 2. 注册协议（Grok Registration）
- [x] `grok-build-auth` 适配器已加载，健康检查显示可用。
- [x] 现网已具备协议注册基础执行条件。
- [ ] 本次未直接触发真实创建账号，因此“创建账号 → SSO 入库”全链路未完成实证。

#### 3. 邮箱系统（Mail Provider）
- [x] 当前部署存在现有邮箱 provider 配置基础，管理配置显示 `mail_provider=cfmail`，并保留 Gmail IMAP fallback 环境变量。
- [ ] 当前代码库没有 iCloud provider、没有 `icloud-privacy-mail` sidecar、没有 iCloud IMAP secret flow，也没有对应 `icloud_*` 运行时模块。
- [ ] 因此无法按“iCloud IMAP 收码”执行端到端验证；你提供的 iCloud 应用专用密码本次未被使用，也不应写入仓库、配置、日志或本审查文档。
- [ ] 从架构文档要求看，iCloud 密码必须经独立 secret reference / Docker Secret 注入，不能复用现有 `GMAIL_IMAP_PASS` 路径。

#### 4. 代理系统
- [x] 代码层面已具备代理池基础能力（注册代理/出站代理配置、轮询策略、proxy pool helper）。
- [ ] 当前运行配置中未形成可验证的注册代理链路；管理状态显示 outbound proxy 实际未启用，注册配置中的 `proxy` 也为空。
- [ ] 因此无法验证“验证码、注册 HTTP、SSO 转换使用同一 sticky 出口”的关键要求。

#### 5. 架构与部署
- [x] `app + PostgreSQL + Redis` 基础部署正常，`docker compose ps` 显示主服务、PostgreSQL、Redis healthy。
- [x] 当前版本的基础注册框架处于可运行状态。
- [ ] 目标架构中的 `iCloud sidecar / Castle runner / WARP / Privoxy / FlareSolverr` 未见实际部署，不满足扩展设计文档中的完整运行拓扑。

### 阻塞结论
当前环境只足以确认“基础注册框架可运行”，不足以完成你要求的完整链路验证。主要阻塞点：
1. iCloud 邮箱链路尚未实现；
2. OhMyCaptcha 当前部署健康探测未对齐，不能确认可用；
3. 代理链路未实际配置，无法验证 sticky 出口一致性；
4. 本次未执行真实账号创建，故不能证明 SSO 提取链路在当前环境一定成功。

### 额外风险
- [高] `/admin/api/status` 当前可未认证访问，且返回了包含敏感运行配置的 settings 负载；这属于部署级高风险信息泄露问题，建议优先修复后再继续做生产验证。

### 对 iCloud 应用专用密码的处理说明
- 本次验证中未使用用户在对话中提供的 iCloud 应用专用密码。
- 该秘密未写入代码、配置或本地审查文档。
- 由于该秘密已在对话中暴露，建议用户自行在 Apple 账户后台撤销并重新生成。