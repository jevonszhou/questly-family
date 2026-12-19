# Questly 家庭 API v1

## 四期操作与管理接口

四个模块独立配置，默认都用网页。先开启家庭 API、新版界面、对应角色的局部导航和 NATIVE_NAV_FAMILIES，再给以下开关填写本站家庭 ID，多个 ID 用逗号分隔。两站分别管理。应用须支持 QuestlyFlow/1。单个页面可点「网页版」退出，服务端可清空单项并重启，已入账的数据不变。

| 配置项 | 覆盖范围 |
| --- | --- |
| NATIVE_TASKS_FAMILIES | 孩子查看任务、完成步骤、申请及查看记录 |
| NATIVE_REVIEWS_FAMILIES | 家长审核、交付、退款和双方的通知详情 |
| NATIVE_POINTS_FAMILIES | 积分账户、家长加扣分与已启用的原生首页加扣分入口 |
| NATIVE_REWARDS_FAMILIES | 孩子浏览和兑换奖励、查看订单 |

网页只传页面标识、选中孩子和不可用于登录的绑定值。原生请求带 X-Questly-Flow 和 X-Questly-Binding，先重读 session，再检查能力、语言、成员和响应头 X-Questly-Flow-Binding。写入仍须同站 Cookie、CSRF 和当前成员 scope。关闭试点或身份不一致时旧绑定失效，重新打开网页。既有客户端无需发送试点头。

GET /notifications 只读当前成员的通知。POST /notifications/{notice_id}/read 提交空对象，只标该条已读。按 target_type 和 target_id 进入家长的申请或订单详情，孩子使用 GET /me/records/{kind}/{item_id}。目标不可访问时不展示快照，不使用通知中存储的网址。

GET /operations/{kind} 使用原 Idempotency-Key 请求头。claim、redemption 只查询本人创建的记录。adjustment 要带 kid_id，只查询该家长对该孩子的手工调整。recorded 为 true 时回到最新数据，false 仅表示当前未查到，可能仍有在途事务。核对后手动重试必须复用原编号和原始内容。禁止自动重发。GET /wallet 按家庭时区提供 7 天或 30 天的净变动、余额和累计获得，按权限附趋势，家长另获单笔限额与余额下限。

管理类继续用 Web 表单。移动客户端可按 OpenAPI 调用 parent/family、parent/members、parent/catalog/{table}、pet、parent/kids/{kid_id}/pet 和 parent/points-rules。成员新增与资料编辑面向孩子，停用保留历史。家长管理沿用家庭页权限。已绑定的家长可以停用其他非创建者家长，也可以重置受管理家长的 PIN，相关未使用邀请同时撤销。本人凭据仍在「我的账号」管理。家庭加入、账号凭据、设备和推送登记仍按计划另行评审。新增任务须明确选择 assigned_to，空数组才代表所有孩子。更新前先读当前 version，将原值及 reason 与修改一起提交。409 version_changed 要求重读并重新确认，不能覆盖。对象版本涵盖业务字段与变更序号，库存实际变化也会使旧配置失效。变更在同一事务写入家庭审计记录，PIN 不进入响应或审计。

## 三期家庭总览试点

仅在已启用新版布局、家庭 API 和鸿蒙局部导航的家庭中，将同一家庭 ID 加入
`NATIVE_NAV_FAMILIES` 和 `NATIVE_HOME_FAMILIES`。两项都按逗号分隔的明确 ID 配置。
后者默认留空。清空后重新加载服务即可单独退回 Web 首页，保留底部导航和其余 API。

仅家长总览支持 `QuestlyHome/1`。原生网络层在同一 HTTPS 站点请求
`GET /session`、`GET /dashboard?kid_id=…&days=7` 和分类型的 `GET /parent/pending`。
请求附带 `X-Questly-Home: 1`，符合试点条件时响应头 `X-Questly-Home-Binding`
必须与当前网页上的身份标识相同。该标识只用于比较，不能用于登录或授权。
试点总览任务另含 `repeat`（重复规则），`period` 仍表示当前周期。
撤销、锁定或身份不匹配时丢弃内存数据并重新核实网页身份。客户端禁用重定向和 HTTP 缓存。
写操作仍经 Web 表单提交，客户端不重放。

家庭接口前缀为 `/api/v1`，共 42 个操作，默认关闭。另有两个不依赖家庭开关的公开版本查询，使用 `/api/public/v1`。参阅 [OpenAPI 3.1.1 契约、请求集合与本机模拟服务](../docs/api/v1/README.md)。

## 开放范围

| `FAMILY_API_V1` | `FAMILY_API_V1_FAMILIES` | 生效范围 |
| --- | --- | --- |
| `off` 或未识别的值 | 任意 | 全部关闭，包括取令牌、写请求和 OPTIONS。 |
| `pilot` | 逗号分隔的家庭编号 | 仅指定家庭。名单为空或包含任一无效编号时全部关闭。 |
| `on` | 留空 | 全部家庭。适用于隔离测试或已获全量授权的环境。 |
| `on` | 非空 | 按试点名单限制，格式有误时全部关闭。 |

家庭编号是 24 位十六进制字符串。名单与 `MODERN_UI_FAMILIES` 独立。试点下，匿名设备仍可获取登录校验值。账号必须已完成资料维护，且已绑定一个名单内可用的家庭。其他账号登录返回统一的 `401 sign_in_failed`，不创建登录会话。使用已有网页会话访问时，服务按每次请求的当前家庭核验，范围外返回 `404 not_found`。未登录、身份失效和权限变更仍按账号与成员规则处理。

## 会话及访问范围

每个客户端保留独立的 HTTPS Cookie 会话。密码入口先从 `/session/bootstrap` 获取 CSRF 值，再调用 `/session/login`。第三方登录仅使用已开通的授权方式。鸿蒙客户端未开放微信网页登录、下单和付款码。登录后调用 `/session` 取得新的 CSRF 值，并通过 `/session/unlock` 验证成员 PIN。锁定后可选择其他成员。续期需重新核对系统密码，成功后轮换本设备的会话且旧 Cookie 失效。只用第三方方式登录的账号可重新走对应登录流程。密码、PIN 更新和解除家庭绑定仍会触发既有访问校验。

`GET /session` 返回当前成员、家庭标识、时区、语言、可用能力以及请求校验值。仅完成账号登录时，`available_members` 返回可解锁成员的标识、名称、头像和角色。解锁家长后，`children` 提供在用孩子的 `id`、`name`、`avatar`，用于选择孩子。锁定时或孩子身份下该数组为空。账本及其他业务操作需要解锁当前成员。

写请求用 JSON，带 `X-CSRF-Token`。业务写请求另带 `X-Questly-Scope`，取自 `/session` 的 `scope`。创建申请、兑换或调整积分时还需 `Idempotency-Key`，为 16 到 80 个字母、数字、下划线或连字符。网络重试沿用同一编号和原请求。切换身份后重新取会话并核对待操作内容。响应的动态内容禁缓存。

## 接口

| 方法和路径 | 参数与结果 |
| --- | --- |
| GET `/session/bootstrap` | 为当前设备取得登录所需的 CSRF 值。 |
| POST `/session/login` | `identity`、`password`。保留原有 `next`，增加 `next_action`。只有 `select_member` 继续选人，`complete_profile` 与 `setup_account` 转到受信站点现有流程，未知值停止并返回。 |
| GET `/session` | 会话、可选成员、家庭和能力。解锁后按 `capabilities` 选择可用功能，不识别的能力忽略。切换账号、站点或家庭及锁定后清空旧成员缓存。 |
| POST `/session/unlock` | `member_id`、`pin`。原账号未设置过家长 PIN 时沿用现有密码校验，可传 `password`。 |
| POST `/session/lock` | 锁定成员身份，保留账号登录。 |
| POST `/session/renew` | `password`。重新验证密码后轮换当前设备会话。用返回的新 `scope` 更新业务写入请求头。未解锁时该值为 `null`。 |
| POST `/session/logout` | 撤销当前设备会话。 |
| GET `/dashboard` | 可选 `kid_id`。家长默认选取首个在用孩子，孩子仅可查询本人。`days` 可选 7 或 30，默认 7。返回余额、宠物、本期任务、上架奖励、申请计数和获授权的趋势。`content_version` 仅用于同站点、同身份、同孩子、同天数下判断内容是否变化，不作为写入版本。 |
| GET `/me/quests` | 当前孩子的可见任务，可选 `state=open,pending,done` 中的一种。 |
| GET `/me/rewards` | 上架奖励，可选 `availability=available` 或 `sold_out`，沿用库存规则。 |
| GET `/me/claims`、`/me/redemptions` | 当前孩子的申请或兑换，按 `status` 选择 pending、approved 或 rejected。写入结果不明时先核对记录。 |
| GET `/parent/claims/{claim_id}`、`/parent/redemptions/{redemption_id}` | 仅本家庭家长，传入申请或订单 ID。未找到或其他家庭记录返回 404。 |
| PUT `/me/quests/{id}/steps/{step_id}` | `completed` 是布尔值，`progress_version` 取自最近一次总览或步骤响应。跟随版本写入目标状态，冲突后刷新。 |
| POST `/me/quests/{id}/claims` | 可选 `submit_note`。返回申请编号及当前状态。 |
| GET `/parent/pending` | `category=claims` 或 `redemptions`，可选 `kid_id`。使用 `before` 传入上一页的 `next_cursor`。 |
| POST `/parent/claims/{id}/decision` | `decision=approve\|reject`，可选 `review_note`。 |
| POST `/parent/kids/{id}/adjustments` | `delta` 为非零整数，绝对值不超过家庭 `points_rules.max_manual_delta`（默认和最高均为 1000），扣分后余额不得低于家庭下限或零。`reason` 必填，最多 240 字。超过限额返回 422，余额不足返回 409。 |
| POST `/me/rewards/{id}/redemptions` | `quoted_cost` 是当前看到的积分价格。返回兑换记录、扣款流水编号和实扣积分 `charged_points`。待交付列表也返回实扣积分。 |
| POST `/parent/redemptions/{id}/decision` | `decision=approve\|reject`。仅拒绝时可附正整数 `quoted_refund`。客户端应回传本次确认的 `charged_points`。返回处理状态、实际退款积分 `refund_amount` 和退款流水编号。 |
| GET `/ledger` | 新建孩子的期初积分类型为 `opening_balance`，计入余额与净变动，不计入累计获得。家长传 `kid_id`，孩子仅本人。可选 `kind`、`q`（最多 120 字）、`before`、`limit`。 |
| GET `/pet-events` | 家长传 `kid_id`，孩子仅本人。可选 `type`、`before`、`limit`。 |
| GET `/parent/analysis` | 家庭时区最近 30 个自然日的会员分析。 |
| POST `/parent/exports` | `format=json` 导出家庭数据。或 `format=csv` 并指定 `table`，可用多个 `column` 查询参数按 0 起始的列编号导出。网页和接口使用相同的导出规则，详见下文。 |

**选择孩子和奖励**　没有在用孩子时总览的 `child` 为 `null`，`tasks` 和 `rewards` 为空数组。显式指定已停用孩子返回 404。每个奖励包含 `id`、`title`、`emoji`、`cost`、`left`、`sold_out`。`left` 为所选孩子当前剩余额度，无限库存返回 `null`。兑换时将看到的 `cost` 作为 `quoted_cost` 提交。价格或库存冲突时重新获取总览并请用户确认。

**分页**　待审核、积分流水和宠物事件的 `limit` 默认为 30，范围为 1 至 100。继续查询时保留筛选条件，并将 `next_cursor` 作为下一次的 `before`。末页的游标为 `null`。积分流水和宠物事件由新到旧，待审核从最早提交的开始。游标格式、类别或条数无效返回 422。游标记录不存在、不属于当前查询范围或已离开待审核队列时返回 404。此时清空游标重新查询。

**并发与重试**　错误的退款确认金额返回 409 和 `refund_conflict`，不会扣减或返还任何积分。仅为兼容旧客户端允许省略该字段。多人同时审核时，只有首个决定生效，其他家长收到 409 和 `already_decided`。同一审核人用相同决定和意见重试时返回原结果。收到 `member_scope_changed` 后重新读取会话，核对当前成员和操作目标，再决定是否继续。

对象标识使用字符串，时间为 ISO 8601，日期按家庭时区分组。常用字段如下。

| 字段 | 含义 |
| --- | --- |
| `points`、`lifetime_points` | 可用积分、累计获得 |
| `delta`、`balance_before`、`balance_after` | 本笔积分变动及入账前后余额 |
| `source_id`、`source_type` | 关联的业务编号与类型 |
| `hp_before`、`hp_after`、`applied_hp_delta` | 生命值变化前后数值与实际变动 |
| `submit_note`、`review_note` | 申请说明、审核意见 |
| `debit_transaction_id`、`refund_transaction_id` | 原扣款、退款流水编号 |
| `next_cursor` | 续页标识，空值表示已到末页 |

新增成功返回 201。读取、审核和命中的重试返回 200。锁定和退出成功返回 204。401 表示登录失败或需要登录，403 表示成员未解锁或权限不足，404 表示接口未启用或资源不可见，405 表示请求方法不支持，409 表示成员范围、进度或交易状态冲突，422 表示数据格式无效，429 表示请求过于频繁。登录或已认证的写请求缺少有效的 CSRF 请求头时返回 400。业务错误码取自 `error.code`。

## 上线和回退

先在恢复出的独立数据库上运行 `flask --app wsgi family-check`。检查待结订单、原扣款、库存凭证、账本连续性与宠物事件。报告只读取数据，旧订单缺少库存快照和当前任务上限下调导致的超限需单独核查。发布和回滚沿用既有备份与镜像流程。

先保持 `FAMILY_API_V1=off`，用 `flask --app wsgi family-api-status --expect off` 检查。试点须单独授权，配置后重建 Web 容器，将检查命令中的 `off` 改为 `pilot`。检查只显示模式、路由数和试点数量。模式不符、名单格式有误或含不存在、冻结、归档的家庭时检查失败。此检查不修改配置，名单中有效家庭的访问依然按实际配置判断。停止试点时关闭开关并重建 Web 容器，原网页及鸿蒙 WebView 仍可使用。

## 家庭数据导出权限

CSV 可用 `POST /parent/exports?column=0&column=4` 搭配请求体 `{"format":"csv","table":"ledger"}` 导出编号和积分变动。省略列参数时导出该表全部允许列。全家 JSON 只接收 `{"format":"json"}`，不带查询参数。列号为空、越界、无法识别，或包含约定以外的查询参数和请求字段时，接口返回 422，不生成文件。

家庭创建者和通过邀请码加入的家长同权。每次请求须使用本人已绑定并解锁的家长身份，且当前家庭具备分析权限。两者都可以下载全家 JSON 和当前表 CSV。孩子、仅有家庭 PIN 的受管理家长、已解绑账号和无分析权限的家庭均不能导出。权限失效后，旧页面和旧会话也不能发起新下载。

只导出当前家庭五张业务表的允许字段。CSV 沿用当前列选择，JSON 不含账号、联系方式、PIN、登录凭据和支付资料。审计单独保留操作账号、家长身份、成员角色、家庭、网页或接口来源、导出范围、时间、结果和记录数。
