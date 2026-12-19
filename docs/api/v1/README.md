# Questly 接口基线 · API A、B 与四期

本目录提供 [OpenAPI 3.1.1 接口文件](openapi.json)、[可执行请求集合](requests.http)、[错误码](errors.zh-CN.md) 和 [一期验收对照](../../release-center-acceptance.zh-CN.md)。契约修订号独立于应用、Web 发布版本和 URL 主版本。操作范围为 42 个家庭操作与 2 个公开查询。

## B 批次兼容性与导航试点

新增 4 个孩子列表与 2 个家长详情，均为 GET。四个列表共用 q、limit、before 和 next_cursor，变更筛选清空游标。旧端仍可读登录响应的 next，旧服务缺少 next_action、能力或 content_version 时回到已有 Web 流程。遇到未知状态，只显示只读结果及刷新或返回入口。字段见[接口说明](../../../app/api-v1.zh-CN.md)及契约 components.schemas。

导航试点与家庭 API 分开配置。先验证新版家庭布局与对应角色局部导航，再在 NATIVE_NAV_FAMILIES 中填入本站已核对的家庭 ID，以逗号分隔。空值、通配符及非法输入均不开启。仅支持 QuestlyNav/1 的应用可尝试同源消息端口，握手完成前保留 Web 导航。回退时清空该项，重启服务并刷新页面。业务 API 仍由原有开关控制，退出试点不改动账目。

## 环境

1. 本地模拟只需 Python 3.11+。在 server 目录执行 `python scripts/mock_api_v1.py`，默认绑定 `http://127.0.0.1:48601`。打开 requests.http 逐项发送。全部数据为虚构，服务不读账号、环境配置或数据库。关闭进程即可停止。
2. 模拟服务默认给正常响应，创建返回 201。用 `X-Mock-Status: 200` 模拟同笔重试，`X-Mock-Status: 409` 配合 `X-Mock-Example: progress_changed` 模拟进度冲突。其他示例名称见对应响应的 examples。会话可选 unlocked，总览可选 empty 或 restricted，分页可选 empty。模拟服务无状态，不验证登录、权限或余额，不用真实凭据。
3. 真实联调使用单独的测试家庭、HTTPS 域名和每设备独立的 Cookie 容器。按 [家庭 API 说明](../../../app/api-v1.zh-CN.md) 在测试环境配置，默认关闭。此次未改变任何站点的开关。切换测试环境时清空旧站 Cookie，禁止携带到其他域名。示例密钥和 ID 均须替换为本轮取得的值。
4. 安装 requirements.txt 和 requirements-contract.txt，设置 QUESTLY_TEST_MONGO_URI 指向**可丢弃的独立副本集**。在 server 下运行 `python -m unittest discover -s tests -p "test_api*.py" -v`。测试会创建和清理临时库，禁止使用线上地址。缺少数据库或契约依赖会跳过部分测试，不能作为验收通过的证据。

## 字段与兼容行为

| 范围 | 字段 | 约定 |
| --- | --- | --- |
| 会话 | csrf_token、scope、family_id、member | Cookie 随设备保存，业务写携带最新 scope。未选择家庭、未解锁或锁定后，相关字段可为 null。会话变化后重新读取，丢弃旧身份请求结果。 |
| 可选成员 | available_members、children、capabilities | 未解锁时仅返回可选成员。解锁家长可见在用孩子，孩子不能选择其他成员。能力列表由服务端决定。 |
| 总览 | child、pending、trend、pet | 无孩子时均为 null，任务和奖励为空数组。无分析权限时趋势为 null。授权时按家庭时区返回 7 或 30 天。 |
| 任务 | period、progress_version、steps、submitted_steps | 周期键按家庭时区生成。进度版本为不透明字符串。步骤是对象，申请快照是字符串列表。 |
| 兑换 | left、quoted_cost、charged_points、quoted_refund | 无限库存余量为 null。按页面报价提交。拒绝订单时回传已确认的实扣积分。旧客户端可省略退款报价。 |
| 审核 | category、decision、review_note | claims 或 redemptions，默认前者。审批可通过或拒绝。申请及审核说明各最多 240 字。 |
| 积分 | delta、points、lifetime_points、pet_effect | 积分为整数，期初与退款不计入累计获得。无宠物联动时内层 HP 字段可以为 null。 |
| 分页 | before、next_cursor、limit | 默认 30，最多 100。末页游标为 null。筛选变化从首页重取，游标失效时重新读取。 |
| 时间与标识 | id、created_at、decided_at | 对象编号为字符串，时间含时区，未处理时间为 null。日期为家庭自然日，发布日沿用发布渠道日历。 |
| 导出 | format、table、column | 家庭 JSON 不接受附加字段或查询参数。CSV 带 UTF-8 BOM，列号可重复传参，按所选表校验。成功下载检查 Content-Disposition，错误先读 HTTP 状态和 error.code。 |

首次取 bootstrap 后登录，保留原 next，不依赖网页路径授权。登录、解锁、锁定、续期后重取 session。切换成员先锁定，切换孩子时显式传 kid_id。账户退出后禁止复用旧会话。所有写操作带 X-CSRF-Token，业务写另带 X-Questly-Scope。申请、兑换、加扣分还要求 Idempotency-Key，重试必须复用相同编号和请求内容。结果不明先查状态，禁止重放旧身份操作。未知字段应忽略，未知枚举回到只读状态并允许刷新。日志不记录原始 Cookie、密码、PIN 或家庭响应体。

## 版本查询

- GET /api/public/v1/releases 和 GET /api/public/v1/client/config 可独立于家庭 API 访问，不依赖账号。默认 language=zh_CN，另支持 en。浏览器默认显示 Web 和公开的鸿蒙历史。应用按 platform、app_id 及正整数 build 查询。只接受 public 渠道。正式可见的旧说明可返回 history，空日期表示原始日期未核实。
- 仅可信确认的公开渠道、已生效且构建号更高时返回 update 和商店链接。current 仅指与可确认的渠道构建一致。unknown 不能显示“已是最新”。未知平台、标识不匹配或缺失构建号不发更新提示。应用标识和构建信息仅用于匹配，不能授权。
- 邀请记录仅出现在本站已核实账号的家长设置及其受控检查入口，公开 API 永不读取受邀名单。测试请求禁止使用真实账号。家庭接口中的通知和业务详情须使用已解锁的成员身份。

## 四期对接

四个原生模块按家庭独立开启或退回网页。通知按条读取，订单、申请和流水按类型与编号定位。网络中断时，用原编号查询 GET /operations/{kind}，仅在返回 recorded=false 后允许按相同编号和内容手动重试。鸿蒙端只在当前进程保存待核对的操作。进程重启后须先核对历史记录。

管理接口要求当前权限和调整原因。更新时传回刚读取的 version，遇到 409 重新核对后再提交。受管理家长重置 PIN 和停用家长分别提交，不能操作本人或停用家庭创建者。见[功能开关和字段说明](../../../app/api-v1.zh-CN.md)。

## 接口兼容性

保留 /api/v1 路由、优先级、校验和返回值。精确列出路径参数名、成功创建与重试状态、原有 next、无分析资格或无孩子时的空值、CSV 与 JSON 下载以及各操作错误分支。测试以路由表、实际返回、示例及对照表交叉核验。模拟服务和测试站联调、各端编译、真机验收分开记录。
