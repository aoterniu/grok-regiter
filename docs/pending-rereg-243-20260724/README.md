# 待补注册账号快照（dead / token 失效）

> 生成目的：device flow 恢复后，按本清单**精确补注册**，再覆盖导入 g2a / push sub2 并对账。  
> **不要删除** grokcli-2api 与 sub2api 中对应账号。

## 策略

1. **保留**：g2a / sub2api 现有账号一律不删（本快照仅作待修清单）。
2. **等待**：建议 **24–72 小时** 后再测 device flow（新号 SSO→token）。
3. **先冒烟**：恢复后先串行 `count=1` 冒烟 1～3 个；出现 `imported` 再按本清单批量补。
4. **再导入**：补注册成功后 refresh/覆盖 g2a，再 push/覆盖 sub2，最后对账。

## 当前阻塞（快照时）

- 直连可完成：signup → turnstile → 验证码 → create_account → SSO  
- 失败点：`sso_to_auth_json` device flow → `invalid_grant / Access denied`  
- 现有代理出口（1080/1081/flclash 节点）访问 x.ai 注册页多为 403 abusive

## 文件

| 文件 | 说明 |
|------|------|
| `dead-accounts.jsonl` | 完整记录 |
| `dead-accounts.csv` | 表格 |
| `dead-accounts-ids.txt` | g2a account id |
| `dead-accounts-emails.txt` | 邮箱列表 |
| `dead-accounts-with-sso-ids.txt` | 仍带 SSO 的 id（可尝试 convert，非必须） |
| `meta.json` | 计数与复测时间窗 |
| `STATUS.md` | 两边库存状态摘要 |

## 复测检查清单

```bash
# 1) device flow 冒烟 1 个（无代理）
# Admin: POST /admin/api/accounts/register-email  count=1 concurrency=1
# 期望 status=imported

# 2) 按清单补注册（成功后再做）
# 以 dead-accounts-emails.txt / ids 为集合，串行或低并发

# 3) 对账
# g2a: live/dead counts
# sub2: platform=grok active/schedulable
```
