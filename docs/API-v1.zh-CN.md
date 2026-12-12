# Questly Family 设备接口与 Android 接入

首批接口覆盖现有家庭的成员登录、每日任务、审核、加扣分、奖励、宠物、报表和设备管理。账号注册、家庭创建、首次设置成员口令和配置任务奖励继续使用网页。当前仓库交付服务端接口及契约，Android 原生界面和 APK 另行开发。

[OpenAPI 3.0 契约](../app/static/openapi-v1.json) 可导入接口工具。运行中的服务也在 `/static/openapi-v1.json` 提供该文件。下文所有接口相对 `/api/v1`。通过手机信任的 HTTPS 域名连接，反向代理保留 Host、Authorization 和 Idempotency-Key，并按[自托管说明](../README.zh-CN.md)设置 `PUBLIC_ORIGIN`。本机开发允许回环地址。

## 设备授权

1. 调用 `POST /devices/login`。使用网页已有的用户名、邮箱或手机号和登录密码。可选填 48 字符以内的设备名称。华为登录票据不用于调用家庭业务接口。
2. 保存返回的 `access_token` 和 `refresh_token`。初始状态为锁定。用访问令牌请求 `GET /session`，只显示当前账号能选择的成员。返回的成员编号与系统账号编号不同。
3. 调用 `POST /devices/unlock`，发送所选的 `member_id` 和字符串形式的 4 至 6 位 `pin`。原子替换两个令牌，再读 `GET /session` 获取成员、角色、时区、语言和 `actions`。服务端按当前有效家庭和成员权限检查每个请求。
4. 共用设备交还给其他人前先遮挡当前页面，再调用 `POST /devices/lock`，清空页面、缓存和待处理的输入。断网时立即在本地锁屏，恢复后完成锁定再要求重新解锁。退出账号时调用 `DELETE /devices/current` 并清除本机凭据。
5. 登录账号对应的家长本人可以通过 `GET /devices` 查看本账号在该家庭下的有效设备会话，按名称和登录时间辨认设备。调用 `DELETE /devices/{device_id}` 撤销指定会话，成功返回 204。需要撤销多次登录时，逐项处理。孩子无权列出或撤销其他设备。

普通调用使用 `Authorization: Bearer <access_token>`。访问令牌最长有效 15 分钟。仅 `POST /devices/refresh` 使用 `Authorization: Bearer <refresh_token>`，无需请求体。设备会话自登录起最长 30 天，绝对截止时间由 `expires_at` 给出。续期、解锁和锁定都会同时作废旧令牌对。续期保持仍然有效的成员身份，成员口令变更或身份停用后重新核对锁定状态。

Android 客户端将续期串行化，同时失败的请求共用一次续期结果。令牌替换失败或续期响应丢失时重新登录。使用设备密钥保护本地凭据，避免将令牌、口令、导出内容写入日志。网页 Cookie 可继续用于已有的授权读取。设备写接口只接受设备凭据，网页表单继续校验跨站请求令牌和成员标记。

## 从申请到入账

请求体使用 UTF-8 JSON。所有业务写入和导出必须携带 `Idempotency-Key`，设备会话操作除外。推荐每次新操作生成一个 UUID。接受 1 至 128 个英文字母、数字、点、冒号、下划线或短横线。编号在同一家庭的同一成员下跨设备、跨接口去重。

| 接口 | 请求及核对方式 |
| --- | --- |
| `GET /dashboard` | 家长可用 `kid_id` 选择孩子。孩子固定本人。返回余额、当前宠物、任务、奖励、待办数。无孩子时 `kid_id` 为 null。趋势仅向获授权的家长提供。 |
| `PUT /me/quests/{quest_id}/steps/{step_id}` | 从总览取 `period` 和当前 `version`，提交目标布尔值 `completed`。以响应中的新版本继续。版本或周期变化时刷新总览。 |
| `POST /me/quests/{quest_id}/claims` | 发送 `period` 和可选的 `submit_note`，最多 240 字符。申请为 `pending` 时余额不变。提交成功会清空步骤并推进版本。 |
| `GET /parent/pending` | `kind=claims` 查任务，`kind=redemptions` 查已扣分待交付订单。可选 `kid_id` 和 `cursor`。用返回行的 `_id` 进行处理。 |
| `POST /parent/claims/{record_id}/decision` | `decision` 为 `approve` 或 `reject`，可带 `review_note`。分值从申请读取。通过后返回 `transaction_id`。 |
| `POST /parent/kids/{kid_id}/adjustments` | `delta` 为非零整数，绝对值最多 1000。必须给出 1 至 240 字符的 `reason`，扣分不能超过余额。 |
| `POST /me/rewards/{reward_id}/redemptions` | `expected_cost` 取自总览奖励。价格变化时重新向孩子确认。成功即扣分和占库存，返回订单编号和 `debit_transaction_id`。 |
| `POST /parent/redemptions/{record_id}/decision` | `approve` 确认交付，`reject` 退还原扣分并释放库存。退款返回 `refund_transaction_id`。 |

例如，孩子从首页取得一次性任务的周期与当前进度版本，在完成步骤后提交申请。以下三个 JSON 分别用于步骤、申请和家长审核，每次使用不同的请求编号。

```json
{"period":"once","version":0,"completed":true}
```

```json
{"period":"once","submit_note":"今天读完一章"}
```

```json
{"decision":"approve","review_note":"已核对阅读记录"}
```

请求超时后先确认当前成员并查记录。仍需重试时，使用相同的路径、编号和请求体。成功写入的业务记录和去重凭据在同一事务内提交。复用旧编号改变内容会得到 409。相同请求返回原业务编号、`replayed=true` 和查询时的状态。用 `points` 更新当前余额，避免在客户端再次累加。离线时只保留未提交草稿，不自动排队发送交易。

## 历史、统计与导出

- `GET /ledger`、`GET /pet-events` 和待办列表每页 30 条，按时间和编号倒序。保留原查询条件，对 `next_cursor` 做一次 URL 编码再作为 `cursor` 传入。空值表示末页。`fields` 提供页面中文列名。流水和宠物事件可传 `start`、`end`、`kid_id`、`filter`、`record`。宠物事件可用 `transaction` 回查同一笔入账的实际生命值变化。
- `GET /parent/analysis` 复用网页分析权益。可选 `kid_id` 和 `days=7|30|90`，默认 30 天。自定义范围用 `start`、`end`，日期按家庭时区，包含结束日，最长 366 天。退款与赚取分开核算。
- `POST /parent/exports` 只允许拥有分析权益的家庭所有者本人。使用 `format=json|csv`，可选 `tab=ledger|tasks|orders|pets|accounts|audit`，`cols` 为字段名数组。默认 `privacy=masked`，选择 `full` 前向用户明确提示。每次最多 5000 条。响应头 `X-Export-Id` 是审计编号。重试时重新校验权限与文件摘要，内容变化则返回 409，用户确认重新导出后生成新编号。

## 错误处理与联调

| 状态码 | 客户端处理 |
| --- | --- |
| 400、415、422 | 检查 JSON、字段、价格、余额、库存或步骤完成情况。 |
| 401 | 核对令牌和锁定状态。口令错误时提示重新输入，避免自动重试。 |
| 403、404 | 检查当前家庭、成员角色、权益及记录是否可见。 |
| 409 | 核对状态、版本或请求编号。已有业务结果时禁止重复记账。 |
| 413、429 | 缩小请求或导出范围，或稍后再试。 |
| 500、连接中断 | 保留原请求编号，恢复后先查状态。 |

在独立测试副本集执行 [接口测试](../tests/test_api_v1.py)。测试覆盖实际网页表单与独立设备读取同一账本、两个设备会话、并发审核、令牌轮换、跨家庭隔离及导出审计。用 80 积分、95 生命值作为审核前状态，通过 10 分任务后应有 90 积分和 100 生命值。兑换 30 分奖励时余额为 60，拒绝交付后回到 90，累计获得不增加退款。
