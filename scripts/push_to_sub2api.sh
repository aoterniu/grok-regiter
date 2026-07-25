#!/bin/bash
# =============================================================================
# 定时推送 Grokcli-2API 账号到 Sub2API（清理+重推，避免重复）
# 保持 Sub2API 中的 token 最新
#
# 策略：先删除 Sub2API 中 grokcli-2api 分组的所有账号，再重新推送全部
# 这样每次推送都是干净的，不会产生重复账号
#
# 使用方法:
#   chmod +x scripts/push_to_sub2api.sh
#   ./scripts/push_to_sub2api.sh
#
# 添加到 crontab (每30分钟执行一次):
#   crontab -e
#   */30 * * * * /home/aoterniu/grokcli-2api/scripts/push_to_sub2api.sh >> /home/aoterniu/grokcli-2api/logs/push_sub2api.log 2>&1
# =============================================================================

cd /home/aoterniu/grokcli-2api

# 配置
ADMIN_PASSWORD="grok2api_admin_8d120a77"
API_BASE="http://localhost:3000"
SUB2API_BASE="http://172.19.0.2:8080"  # Sub2API 容器地址
SUB2API_EMAIL="admin@sub2api.local"
SUB2API_PASSWORD="sub2api_admin_2024"
LOG_DIR="logs"
mkdir -p "$LOG_DIR"

TIMESTAMP=$(date '+%Y-%m-%d %H:%M:%S')
echo "[$TIMESTAMP] ========== 开始推送账号到 Sub2API =========="

# ---------------------------------------------------------------------------
# 第1步：登录 Grokcli-2API
# ---------------------------------------------------------------------------
TOKEN_G=$(curl -s -X POST "$API_BASE/admin/api/login" \
  -H "Content-Type: application/json" \
  -d "{\"password\":\"$ADMIN_PASSWORD\"}" | python3 -c "import sys,json; print(json.load(sys.stdin).get('token',''))" 2>/dev/null)

if [ -z "$TOKEN_G" ]; then
  echo "[$TIMESTAMP] ❌ Grokcli-2API 登录失败"
  exit 1
fi
echo "[$TIMESTAMP] ✅ Grokcli-2API 登录成功"

# ---------------------------------------------------------------------------
# 第2步：登录 Sub2API
# ---------------------------------------------------------------------------
SUB2API_TOKEN=$(curl -s -X POST "$SUB2API_BASE/api/v1/auth/login" \
  -H "Content-Type: application/json" \
  -d "{\"email\":\"$SUB2API_EMAIL\",\"password\":\"$SUB2API_PASSWORD\"}" | python3 -c "
import sys,json
d=json.load(sys.stdin)
print(d.get('data',{}).get('access_token',''))
" 2>/dev/null)

if [ -z "$SUB2API_TOKEN" ]; then
  echo "[$TIMESTAMP] ❌ Sub2API 登录失败"
  exit 1
fi
echo "[$TIMESTAMP] ✅ Sub2API 登录成功"

# ---------------------------------------------------------------------------
# 第3步：获取 Sub2API 中 grokcli-2api 分组的所有账号并删除
# ---------------------------------------------------------------------------
echo "[$TIMESTAMP] 🔄 删除 Sub2API 中 grokcli-2api 分组旧账号..."

# 获取所有账号
ACCOUNTS_JSON=$(curl -s "$SUB2API_BASE/api/v1/admin/accounts?page=1&page_size=500" \
  -H "Authorization: Bearer $SUB2API_TOKEN")

# 找出 grokcli-2api 分组的账号 ID 并删除
DELETE_IDS=$(echo "$ACCOUNTS_JSON" | python3 -c "
import sys, json
data = json.load(sys.stdin)
accounts = data.get('data', {}).get('items', [])
deleted = []
for a in accounts:
    notes = a.get('notes', '') or ''
    name = a.get('name', '') or ''
    # 删除 grokcli-2api 相关的账号
    if 'grokcli-2api' in notes or 'grokcli-2api' in name:
        deleted.append(a['id'])
    # 也删除以 sso- 开头的账号
    if name.startswith('sso-'):
        if a['id'] not in deleted:
            deleted.append(a['id'])
print(' '.join(str(x) for x in deleted))
" 2>/dev/null)

DELETE_COUNT=0
if [ -n "$DELETE_IDS" ]; then
  for id in $DELETE_IDS; do
    curl -s -X DELETE "$SUB2API_BASE/api/v1/admin/accounts/$id" \
      -H "Authorization: Bearer $SUB2API_TOKEN" > /dev/null 2>&1
    DELETE_COUNT=$((DELETE_COUNT + 1))
    echo -n "."
  done
  echo ""
  echo "[$TIMESTAMP] ✅ 已删除 $DELETE_COUNT 个旧账号"
else
  echo "[$TIMESTAMP] ℹ️  没有需要删除的旧账号"
fi

# ---------------------------------------------------------------------------
# 第4步：推送所有账号到 Sub2API
# ---------------------------------------------------------------------------
echo "[$TIMESTAMP] 🔄 推送账号到 Sub2API..."

RESULT=$(curl -s -X POST "$API_BASE/admin/api/accounts/push-sub2api" \
  -H "Cookie: g2a_admin=$TOKEN_G" \
  -H "Content-Type: application/json" \
  -d '{"all": true, "concurrency": 8}')

SUCCESS=$(echo "$RESULT" | python3 -c "import sys,json; print(json.load(sys.stdin).get('success','?'))" 2>/dev/null)
FAILED=$(echo "$RESULT" | python3 -c "import sys,json; print(json.load(sys.stdin).get('failed','?'))" 2>/dev/null)
TOTAL=$(echo "$RESULT" | python3 -c "import sys,json; print(json.load(sys.stdin).get('total','?'))" 2>/dev/null)

echo "[$TIMESTAMP] ✅ 推送完成: $TOTAL 个账号, 成功 $SUCCESS, 失败 $FAILED"

# 记录失败详情
if [ "$FAILED" != "0" ] && [ -n "$FAILED" ]; then
  echo "$RESULT" | python3 -c "
import sys, json
data = json.load(sys.stdin)
for r in data.get('results', []):
    if not r.get('ok'):
        print(f'  ❌ {r.get(\"account_id\",\"?\")}: {r.get(\"error\",\"?\")}')
" 2>/dev/null
fi

# ---------------------------------------------------------------------------
# 第5步：重命名无邮箱的 SSO 账号（使用占位邮箱）
# ---------------------------------------------------------------------------
echo "[$TIMESTAMP] 🔄 重命名 SSO 账号..."

# 重命名无邮箱的 SSO 账号（使用 curl 直接在 shell 中处理）
ACCOUNTS_JSON=$(curl -s "$SUB2API_BASE/api/v1/admin/accounts?page=1&page_size=500" \
  -H "Authorization: Bearer $SUB2API_TOKEN")

RENAMED_COUNT=0
for row in $(echo "$ACCOUNTS_JSON" | python3 -c "
import sys, json
data = json.load(sys.stdin)
accounts = data.get('data', {}).get('items', [])
for a in accounts:
    name = a.get('name', '') or ''
    if 'https://auth.x.ai::' in name:
        user_id = name.split('https://auth.x.ai::')[1].split('-')[0]
        print(f'{a[\"id\"]}|sso-{user_id}@aoterniu.online')
" 2>/dev/null); do
    ID=$(echo "$row" | cut -d'|' -f1)
    EMAIL=$(echo "$row" | cut -d'|' -f2)
    RESULT=$(curl -s -X PUT "$SUB2API_BASE/api/v1/admin/accounts/$ID" \
      -H "Authorization: Bearer $SUB2API_TOKEN" \
      -H "Content-Type: application/json" \
      -d "{\"name\":\"$EMAIL\",\"notes\":\"grokcli-2api SSO account\"}")
    if echo "$RESULT" | python3 -c "import sys,json; d=json.load(sys.stdin); exit(0) if d.get('code')==0 else exit(1)" 2>/dev/null; then
        echo "  ✅ sub2api_id=$ID -> $EMAIL"
        RENAMED_COUNT=$((RENAMED_COUNT + 1))
    else
        echo "  ❌ sub2api_id=$ID: $RESULT"
    fi
done
echo ""
echo "[$TIMESTAMP] 重命名完成: $RENAMED_COUNT 个账号"
echo "[$TIMESTAMP] ========== 推送完成 =========="
echo ""