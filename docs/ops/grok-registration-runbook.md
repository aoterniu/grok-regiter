# Grok 协议注册运维手册（本机现网）

> 用途：以后查阅 **当前 WSL 上可跑的 Grok 注册全流程**、邮箱/Cloudflare/Gmail、过盾与入库配置。  
> 仓库：`/home/aoterniu/grokcli-2api`（运行中的是 **2api**，不是 `grokcli-3api` 副本）  
> 密钥明文：见 **gitignored** 文件 [`local-secrets.env`](./local-secrets.env)（模板见 [`local-secrets.example.env`](./local-secrets.example.env)）  
> 更新时间：2026-07-24

---

## 1. 一句话架构

```text
Admin 发起 register-email
  → 创建临时邮箱 *@aoterniu.online（cfmail sidecar :8112）
  → Cloudflare Email Routing 转发到 Gmail（可选建规则；现网可关）
  → Gmail IMAP 用「应用专用密码」收验证码
  → YesCaptcha 协议打独立 turnstile-solver（Camoufox）解 xAI Turnstile
  → xAI：发码 → 校验 → create_account → SSO → Device Flow → auth 入库
  →（可选）自动/手动 push 到 sub2api 账号组 grokcli-2api
```

**不是** Outlook 注册机；邮箱是 **自有域名 + CF + Gmail**。

---

## 2. 关键路径与端口

| 角色 | 路径 / 地址 | 说明 |
|------|-------------|------|
| 主服务代码 | `/home/aoterniu/grokcli-2api` | Docker `grokcli-2api` |
| 主服务 HTTP | `http://127.0.0.1:3000` | Admin + OpenAI 兼容 API |
| 注册适配器 | `grok2api/upstream/grok_build_adapter.py` | 协议注册核心 |
| 邮箱客户端 | `grok2api/upstream/moemail.py` | cfmail / moemail / yyds / gptmail + Gmail IMAP |
| 管理配置 | Admin `register-email/config` → PG `app_settings` | 运行时邮箱/captcha |
| 主环境变量 | `/home/aoterniu/grokcli-2api/.env` | 含 Gmail / captcha / 并发（**勿提交**） |
| CF + Gmail sidecar 环境 | `/home/aoterniu/.cfmail-cloudflare.env` | Cloudflare token、Zone、IMAP（**勿提交**） |
| 收信 sidecar 脚本 | `/home/aoterniu/cfmail-gmail-imap.py` | 进程监听 **:8112** |
| 独立过盾 | `/home/aoterniu/turnstile-solver-api/docker-compose.yml` | 宿主机 **:5073** → 容器 5072 |
| sub2api | `/home/aoterniu/sub2api-deploy` | `http://127.0.0.1:8080` |
| 密钥汇总（本机） | `docs/ops/local-secrets.env` | **gitignore**，仅本机查阅 |

### 端口速查

| 端口 | 服务 |
|------|------|
| 3000 | grokcli-2api |
| 5073 | turnstile-solver（宿主机） |
| 5072 | 容器内 solver；g2a 内联端口已映射但 **INLINE=0 不用** |
| 8112 | cfmail-gmail-imap（host 网络视角 `172.20.0.1:8112`） |
| 8080 | sub2api |

Docker 网：

- `grokcli-2api_default`：g2a ↔ turnstile-solver
- 推 sub2 常用 host 网关：`http://172.20.0.1:8080`（容器 DNS 曾不稳定）

---

## 3. 注册流程（逐步）

### 3.1 触发方式

1. Admin UI / API：`POST /admin/api/accounts/register-email`  
2. 先 `PUT /admin/api/accounts/register-email/config` 写邮箱与 captcha  
3. 批量：`count` + `concurrency` + `stagger_ms`  
4. 进度：`GET /admin/api/accounts/register-email/batches/{batch_id}`

### 3.2 单账号状态机（典型）

```text
visiting signup page
  → solving_turnstile     # YesCaptcha → turnstile-solver
  → sending email code
  → waiting_email         # cfmail → Gmail IMAP 解析验证码
  → verifying / create_account
  → SSO / device flow     # sso_to_auth / OIDC device
  → importing → imported  # 写入 PG accounts
  → probe（可选）         # 默认模型探测；free-usage 可能进 cooldown
  → sub2api push（若开启）
```

**关键顺序（代码已固定）**：先解 Turnstile，再发邮件验证码；避免验证码过期。

### 3.3 邮箱（cfmail + Gmail）

现网配置（Admin，脱敏）：

| 字段 | 值 |
|------|-----|
| `mail_provider` | `cfmail` |
| `cfmail_domain` / `domain` | `aoterniu.online` |
| `cfmail_base_url` / `base_url` | `http://172.20.0.1:8112` |
| `cfmail_api_key` | 与 sidecar 约定的 admin key（现网常用 `cfmail-admin-key`） |

sidecar 行为（`cfmail-gmail-imap.py`）：

| API | 作用 |
|-----|------|
| `POST /admin/new_address` 或 `/api/new_address` | 申请 `*@aoterniu.online`，可选创建 CF 转发规则 |
| `GET /api/parsed_mails` / `/api/mails` | 按地址从 Gmail IMAP 拉信/解析验证码 |
| `GET /health` 等 | 健康与配置摘要 |

Cloudflare 侧（环境见 secrets 文件）：

| 变量 | 含义 |
|------|------|
| `CLOUDFLARE_API_TOKEN` | Email Routing 等权限的 API Token |
| `CLOUDFLARE_ZONE_ID` | 域名 zone（现网 `aoterniu.online` 对应 zone 已写入 secrets） |
| `CFMAIL_DOMAIN` | `aoterniu.online` |
| `CFMAIL_FORWARD_TO` | 转发目标 Gmail（现网与 IMAP 用户一致） |
| `CFMAIL_CREATE_ROUTING_RULES` | `0/1` 是否自动建路由规则（规则数有上限，现网常关） |
| `CFMAIL_REQUIRE_CF_RULE` | 是否强制要求规则存在 |

Gmail 侧：

| 变量 | 含义 |
|------|------|
| `GMAIL_IMAP_USER` | 收信邮箱（应用专用密码所属账号） |
| `GMAIL_IMAP_PASS` | **Gmail 应用专用密码**（16 位，通常带空格写入时注意 trim） |

两处都会出现 Gmail 变量：

1. `/home/aoterniu/.cfmail-cloudflare.env`（sidecar 主用）  
2. `/home/aoterniu/grokcli-2api/.env`（g2a 容器内备用/镜像）

**明文只放 `docs/ops/local-secrets.env` 与上述 env 文件，不要写进本 runbook 正文。**

### 3.4 过盾（Turnstile）

| 项 | 现网 |
|----|------|
| `CAPTCHA_PROVIDER` / Admin `captcha_provider` | **`local`**（本地 solver） |
| `YESCAPTCHA_ENDPOINT` | `http://turnstile-solver:5072`（容器网） |
| 宿主机探测 | `http://127.0.0.1:5073/health` |
| `YESCAPTCHA_KEY` / Admin key | 本地占位如 `camoufox_local`（自建兼容接口） |
| `GROK2API_INLINE_SOLVER` | **`0`**（关闭 g2a 内联 api_solver） |
| 实现 | Camoufox，YesCaptcha 协议 `createTask` / `getTaskResult` |
| 稳定建议 | `TURNSTILE_LAZY=0`，`TURNSTILE_IDLE_SEC=1800`，`thread=2~3`，`MAX_ATTEMPTS=50` |

> ⚠️ **关键：`captcha_provider` 必须设为 `local`，不能设为 `yescaptcha`**
> 当设为 `yescaptcha` 时，`start_registration()` 代码会**删除** `YESCAPTCHA_ENDPOINT` 环境变量，
> 导致 YesCaptcha 客户端使用默认的云端地址，连接不到本地 solver。
> 应使用 `captcha_provider=local` + `local_solver_url=http://turnstile-solver:5072`。

xAI site（注册常用）：

- URL：`https://accounts.x.ai/sign-up?redirect=grok-com`  
- sitekey：以适配器探测/配置为准（常见 Turnstile sitekey 由页面返回）

冷启动易 `ERROR_CAPTCHA_UNSOLVABLE`：暖池 + 外层重试。

### 3.5 入库与 sub2api

| 系统 | 存储 | 说明 |
|------|------|------|
| grokcli-2api | PG `accounts` | SSO id 形如 `https://auth.x.ai::<uuid>`，`email` 为注册邮箱 |
| sub2api | PG `accounts` platform=`grok` | 组 `group_id=2` 名 `grokcli-2api` |

`app_settings.sub2api_config` 要点：

- `enabled=true`
- `base_url=http://172.20.0.1:8080`
- `auto_push_on_register=true`
- `group_id=2` / `group_name=grokcli-2api`

若 push 503：先查 sub2 **Postgres 密码是否与 compose `.env` 一致**（历史多次 `password authentication failed`），`ALTER USER` 后重建 `sub2api` 容器。

手动补推示例（容器内）：

```bash
docker exec -it grokcli-2api python -c \
  'from grok2api.upstream.sub2api_client import push_account; print(push_account("<account_id>"))'
```

### 3.6 并发与耗时（经验）

| 配置 | 说明 |
|------|------|
| `GROK2API_REG_CONCURRENCY` | 默认并发（现网 env 倾向 3；Admin 单批可覆盖） |
| `GROK2API_REG_GLOBAL_INFLIGHT` | 全局 inflight 上限（约 6） |
| `MAX_CONCURRENCY` | 硬顶 10（API `le=10`） |
| 串行 42 号 | 约 **65 分钟**（实测 ~3887s） |
| 并发 3 + 暖池 | 冲 **~30 分钟** 量级（受 xAI/过盾波动） |

YesCaptcha 路径 **可并行**；`local` 内联 solver 有锁，不适合高并发。

---

## 4. 密钥与凭据（查阅方式）

### 4.1 本机 secrets 文件

| 文件 | 权限建议 | 内容 |
|------|----------|------|
| `docs/ops/local-secrets.env` | `600` | CF Token、Gmail 应用专用密码等汇总 |
| `/home/aoterniu/.cfmail-cloudflare.env` | `600` | sidecar 启动加载 |
| `/home/aoterniu/grokcli-2api/.env` | `600` | 主栈 + 镜像 Gmail/captcha |

**切勿**把 `local-secrets.env` 提交 Git（已在 `.gitignore`：`docs/ops/*secrets*`）。

### 4.2 Cloudflare API Token

- **变量名**：`CLOUDFLARE_API_TOKEN`
- **用途**：Email Routing 规则读写（`ensure_cloudflare_route`）
- **Zone**：`CLOUDFLARE_ZONE_ID`（域名 `aoterniu.online`）
- **存放**：`.cfmail-cloudflare.env` + `docs/ops/local-secrets.env`
- **轮换**：Cloudflare Dashboard → My Profile → API Tokens；改后重启 sidecar

### 4.3 Gmail 应用专用密码

- **变量名**：`GMAIL_IMAP_PASS`
- **用户**：`GMAIL_IMAP_USER`（现网见 secrets；与 `CFMAIL_FORWARD_TO` 一致）
- **用途**：IMAP 拉取转发到 Gmail 的 xAI 验证码邮件
- **生成**：Google 账号 → 安全性 → 两步验证 → 应用专用密码
- **存放**：同上；g2a `.env` 可镜像一份供容器使用
- **注意**：曾在聊天中暴露过则应 **轮换** 后更新两处 env + secrets 文件

### 4.4 其它相关密钥（不在本文件展开明文）

| 项 | 位置 |
|----|------|
| grokcli Admin 密码 | `GROK2API_ADMIN_PASSWORD` in `.env` / settings |
| sub2api Admin | sub2api-deploy `.env` / `sub2api_config` |
| sub2api Postgres | sub2api-deploy `.env` ↔ 数据卷角色密码必须一致 |
| YesCaptcha 自建 key | `camoufox_local` 类占位，非云厂商账单 key |

---

## 5. 日常操作清单

### 5.1 启动 / 检查

```bash
# 主栈
cd /home/aoterniu/grokcli-2api && docker compose ps

# 独立 solver
cd /home/aoterniu/turnstile-solver-api && docker compose ps
curl -sS http://127.0.0.1:5073/health

# cfmail sidecar（若 8112 无监听）
# 依赖：source 或 env 文件
set -a; source /home/aoterniu/.cfmail-cloudflare.env; set +a
python3 -u /home/aoterniu/cfmail-gmail-imap.py

# 健康
curl -sS http://127.0.0.1:3000/health
curl -sS http://127.0.0.1:8112/health   # 若脚本暴露 health
curl -sS http://127.0.0.1:8080/health
```

确认：

- g2a：`GROK2API_INLINE_SOLVER=0`，`YESCAPTCHA_ENDPOINT=http://turnstile-solver:5072`
- solver：`lazy=false` 或至少 `pool_ready=true`（稳定档）
- 无内联：`docker exec grokcli-2api sh -c 'ps aux | grep api_solver | grep -v grep || echo NO_INLINE'`

### 5.2 开一批注册（示例）

```text
mail_provider=cfmail
cfmail_base_url=http://172.20.0.1:8112
domain=aoterniu.online
captcha_provider=local           # 必须为 local，不能是 yescaptcha
local_solver_url=http://turnstile-solver:5072
yescaptcha_key=camoufox_local
api_key=cfmail-admin-key         # 必须同时传 api_key 和 cfmail_api_key
cfmail_api_key=cfmail-admin-key
count=<N>
concurrency=3
stagger_ms=800~1500
```

> ⚠️ **请求体必须同时传 `api_key` 和 `cfmail_api_key`**
> `EmailRegistrationBody` 的 `api_key` 字段必须显式设置，否则 `resolved.get("api_key")` 返回 None，
> 导致 `_make_email_receiver()` 报 `Mail API key missing`。
> 即使 `cfmail_api_key` 已设置，`api_key` 也需一同传入。

### 5.3 对账

```bash
# g2a 账号数
docker exec grokcli-2api-postgres psql -U grok2api -d grok2api \
  -c 'SELECT COUNT(*) FROM accounts;'

# 某 batch
docker exec grokcli-2api-postgres psql -U grok2api -d grok2api \
  -c "SELECT COUNT(*) FROM accounts WHERE payload->>'registration_batch_id'='batch_xxx';"

# sub2 grok
docker exec sub2api-postgres psql -U sub2api -d sub2api \
  -c "SELECT status,COUNT(*) FROM accounts WHERE platform='grok' AND deleted_at IS NULL GROUP BY 1;"
```

---

## 6. 常见故障

| 现象 | 排查 |
|------|------|
| Turnstile `UNSOLVABLE` | 冷池；暖池 / 降并发 / 重试；看 solver health `owned` |
| 收不到验证码 | sidecar 8112 是否活着；Gmail 应用专用密码；转发是否进收件箱/垃圾箱；IMAP 用户是否一致 |
| CF 规则创建失败 | Token 权限；规则数量上限 → 可关 `CFMAIL_CREATE_ROUTING_RULES` 用通配/已有规则 |
| sub2 push 503 | Postgres 密码漂移；`ALTER USER` + recreate sub2api |
| 账号大量 cooldown | 多为 free-usage / probe `grok-4.5`，属额度而非注册失败 |
| 内联 solver 又起来 | 检查 `GROK2API_INLINE_SOLVER` 与 `entrypoint.sh` |
| `Mail API key missing` | 请求体缺少 `api_key` 字段，即使 `cfmail_api_key` 已传也需要同时传 `api_key` |
| `本地过盾未就绪: http://127.0.0.1:5072` | 容器内 `_local_solver_base_url()` 函数白名单不含 `turnstile-solver`，需手动修复（见 §9.1） |
| `ERROR_KEY_DOES_NOT_EXIST` 但 solver 健康 | `captcha_provider` 设为 `yescaptcha` 时代码会删除 `YESCAPTCHA_ENDPOINT`，导致连云端。应改为 `local` |
| SSO 获取成功但 Device Flow 失败 | xAI OIDC 设备流 IP 限速；调大 `GROK2API_SSO_DEVICE_GAP_SEC` 和 `GROK2API_SSO_DEVICE_RETRIES`，或使用代理 |

---

## 7. 相关代码与文档索引

| 主题 | 位置 |
|------|------|
| 协议注册 | `grok2api/upstream/grok_build_adapter.py` |
| 邮箱/IMAP | `grok2api/upstream/moemail.py` |
| sub2 推送 | `grok2api/upstream/sub2api_client.py` |
| 注册 Admin API | `grok2api/admin/admin_routes.py` |
| 配置归一 | `grok2api/admin/settings_store.py` |
| 独立 solver | `turnstile-solver/api_solver.py` + `~/turnstile-solver-api/` |
| Outlook 规划（非现网） | `docs/chatgpt-multimodal-expansion-requirements.md` §10 |
| Outlook 半自动参考 | 同上 §10.15 `lzc-shake/create-outlook-mail` |
| **本机密钥** | `docs/ops/local-secrets.env`（gitignore） |

---

## 8. 安全提醒

1. `CLOUDFLARE_API_TOKEN`、Gmail 应用专用密码、Admin/WSL 密码若曾在聊天泄露 → **轮换**并只写 gitignored env。  
2. 本 runbook **只写流程与变量名**；明文只在 `local-secrets.env`。  
3. 备份 secrets 时用加密介质，不要塞进公开 gist/截图。  
4. 轮换后同步：`.cfmail-cloudflare.env`、`grokcli-2api/.env`、`docs/ops/local-secrets.env`，并重启 sidecar / 相关容器。

---

## 9. 常见代码修复（容器内热补丁）

> 以下修复针对 Docker 镜像中的旧代码。重建镜像后这些修改会丢失，届时需重新打补丁或更新镜像。

### 9.1 `_local_solver_base_url` 白名单修复

**问题**：容器内 `grok2api/upstream/grok_build_adapter.py` 的 `_local_solver_base_url()` 函数只允许 `127.0.0.1` 和 `localhost` 作为 solver 地址，
不允许 `turnstile-solver` 主机名。当设置 `local_solver_url=http://turnstile-solver:5072` 时，函数强制回退到 `http://127.0.0.1:5072`。

**修复**：

```bash
docker exec -i grokcli-2api sh -c 'cat > /tmp/fix_solver.py' << 'PYEOF'
content = open("/app/grok2api/upstream/grok_build_adapter.py", "r").read()
old = """    if (
        not raw
        or "127.0.0.1" not in raw
        and "localhost" not in raw
    ):
        return "http://127.0.0.1:5072"
    return raw"""
new = """    if (
        not raw
        or not any(
            token in raw
            for token in ("127.0.0.1", "localhost", "turnstile-solver")
        )
    ):
        return "http://127.0.0.1:5072"
    return raw"""
if old in content:
    content = content.replace(old, new)
    open("/app/grok2api/upstream/grok_build_adapter.py", "w").write(content)
    print("Fixed successfully")
PYEOF
docker exec grokcli-2api python3 /tmp/fix_solver.py
docker compose restart grokcli-2api
```

### 9.2 `_normalize_registration_config` 硬编码修复

**问题**：容器内 `grok2api/admin/settings_store.py` 的 `_normalize_registration_config()` 函数硬编码了
`cfg["local_solver_url"] = "http://127.0.0.1:5072"`，不读取数据库配置中的 `local_solver_url`，
导致 `get_registration_config()` 始终返回 `127.0.0.1`。

**修复**：

```bash
docker exec -i grokcli-2api sh -c 'cat > /tmp/fix_normalize.py' << 'PYEOF'
content = open("/app/grok2api/admin/settings_store.py", "r").read()
old = 'if provider_raw == "local":\n        cfg["local_solver_url"] = "http://127.0.0.1:5072"'
new = 'if provider_raw == "local":\n        stored_url = str(src.get("local_solver_url") or "").strip()\n        cfg["local_solver_url"] = stored_url or "http://127.0.0.1:5072"'
if old in content:
    content = content.replace(old, new)
    open("/app/grok2api/admin/settings_store.py", "w").write(content)
    print("Fixed successfully")
PYEOF
docker exec grokcli-2api python3 /tmp/fix_normalize.py
docker compose restart grokcli-2api
```

### 9.3 `_make_email_receiver` 环境变量回退修复

**问题**：`_make_email_receiver()` 只检查 `api_key` 参数和 `MOEMAIL_API_KEY` 模块变量，
不检查 `os.environ`。当 `api_key` 参数为 None 且模块变量在进程启动时未正确加载时，
报 `Mail API key missing`。

**修复**：

```bash
docker exec -i grokcli-2api sh -c 'cat > /tmp/fix_email_key.py' << 'PYEOF'
content = open("/app/grok2api/upstream/grok_build_adapter.py", "r").read()
old = '    key = (api_key or MOEMAIL_API_KEY or "").strip()\n    if not key:'
new = '    import os as _os\n    _env_key = _os.environ.get("GROK2API_MOEMAIL_API_KEY", "") or _os.environ.get("MOEMAIL_API_KEY", "")\n    key = (api_key or _env_key or MOEMAIL_API_KEY or "").strip()\n    if not key:'
if old in content:
    content = content.replace(old, new)
    open("/app/grok2api/upstream/grok_build_adapter.py", "w").write(content)
    print("Fixed successfully")
PYEOF
docker exec grokcli-2api python3 /tmp/fix_email_key.py
docker compose restart grokcli-2api
```

### 9.4 数据库配置直接更新

当 Admin API 的 `PUT /register-email/config` 无法正确保存某些字段时（如 `local_solver_url`），
可以直接更新数据库：

```bash
docker exec grokcli-2api-postgres psql -U grok2api -d grok2api -c "
UPDATE app_settings 
SET value = jsonb_set(
    jsonb_set(value, '{local_solver_url}', '\"http://turnstile-solver:5072\"'),
    '{captcha_provider}', '\"local\"'
)
WHERE key = 'registration_config';
"
```

> ⚠️ 注意：`set_registration_config()` 也会从 `get_registration_config()` 读取配置并写回数据库，
> 可能会覆盖直接数据库更新。建议在修复代码后统一通过 Admin API 保存配置。

### 9.5 SSO 设备流限速参数

xAI 的 OIDC Device Flow 有 IP 级别限速。在 `.env` 中设置以下参数可缓解：

```bash
GROK2API_SSO_DEVICE_GAP_SEC=3.0      # 设备流请求间隔（默认 1.2s）
GROK2API_SSO_DEVICE_RETRIES=10       # 限速重试次数（默认 6）
GROK2API_SSO_DEVICE_BACKOFF_SEC=5.0  # 退避基值（默认 2.0*attempt）
GROK2API_SSO_POLL_TIMEOUT=120        # token 轮询超时（默认 45s）
```

修改后需重建容器使环境变量生效：

```bash
cd /home/aoterniu/grokcli-2api && docker compose up -d --force-recreate grokcli-2api
```

> ⚠️ `docker compose restart` 不会重新加载 `.env` 文件，必须用 `--force-recreate`。

### 9.6 一键修复脚本

将以上所有修复合并为一个脚本：

```bash
#!/bin/bash
# 修复容器内 grokcli-2api 的注册相关代码
set -e

docker exec -i grokcli-2api python3 << 'PYEOF'
import os

# 修复 1: _local_solver_base_url 白名单
with open("/app/grok2api/upstream/grok_build_adapter.py", "r") as f:
    c = f.read()
old1 = '''    if (
        not raw
        or "127.0.0.1" not in raw
        and "localhost" not in raw
    ):
        return "http://127.0.0.1:5072"
    return raw'''
new1 = '''    if (
        not raw
        or not any(
            token in raw
            for token in ("127.0.0.1", "localhost", "turnstile-solver")
        )
    ):
        return "http://127.0.0.1:5072"
    return raw'''
if old1 in c:
    c = c.replace(old1, new1)
    print("Fix 1: _local_solver_base_url ✅")
else:
    print("Fix 1: already applied or not found")

# 修复 2: _make_email_receiver 环境变量回退
old2 = '    key = (api_key or MOEMAIL_API_KEY or "").strip()\n    if not key:'
new2 = '    import os as _os\n    _env_key = _os.environ.get("GROK2API_MOEMAIL_API_KEY", "") or _os.environ.get("MOEMAIL_API_KEY", "")\n    key = (api_key or _env_key or MOEMAIL_API_KEY or "").strip()\n    if not key:'
if old2 in c:
    c = c.replace(old2, new2)
    print("Fix 2: _make_email_receiver env fallback ✅")
else:
    print("Fix 2: already applied or not found")

with open("/app/grok2api/upstream/grok_build_adapter.py", "w") as f:
    f.write(c)

# 修复 3: _normalize_registration_config 硬编码
with open("/app/grok2api/admin/settings_store.py", "r") as f:
    c2 = f.read()
old3 = 'if provider_raw == "local":\n        cfg["local_solver_url"] = "http://127.0.0.1:5072"'
new3 = 'if provider_raw == "local":\n        stored_url = str(src.get("local_solver_url") or "").strip()\n        cfg["local_solver_url"] = stored_url or "http://127.0.0.1:5072"'
if old3 in c2:
    c2 = c2.replace(old3, new3)
    with open("/app/grok2api/admin/settings_store.py", "w") as f:
        f.write(c2)
    print("Fix 3: _normalize_registration_config ✅")
else:
    print("Fix 3: already applied or not found")

print("All fixes applied.")
PYEOF
docker compose restart grokcli-2api
```
