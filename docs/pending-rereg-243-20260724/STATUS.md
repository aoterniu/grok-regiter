# 库存状态快照

生成时间: 2026-07-24T23:40:51+08:00

## 策略确认

- **不删除** grokcli-2api 中 243 dead 账号
- **不删除** sub2api 中对应/历史账号
- 仅导出待补清单，等待 **24–72 小时** 后复测 device flow
- 复测窗口见 `meta.json`：约 2026-07-25 ~ 2026-07-27

## grokcli-2api

```
 total | live_token | dead_token 
-------+------------+------------
   540 |        297 |        243
(1 row)

```

### dead 清单仍在 g2a

```
CREATE TABLE
COPY 243
 listed | still_present | became_live | still_dead 
--------+---------------+-------------+------------
    243 |           243 |           0 |        243
(1 row)

```

## sub2api (platform=grok)

```
 alive | active_alive | schedulable | deleted | status_error_any 
-------+--------------+-------------+---------+------------------
   309 |          306 |         306 |    5219 |              729
(1 row)

```

## 说明

- 243 待修号 **全部保留在 g2a**（still_dead=243）
- sub2 活跃池主要是此前 refresh 恢复后的 live 号；dead 多数不在 active 池，但 **未执行删除**
- 补注册成功前，不要批量 register-email
