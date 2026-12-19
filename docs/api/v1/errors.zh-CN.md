# API v1 · 业务错误码

客户端按 error.code 匹配，message 为可选诊断信息。遇到未知值保留当前操作上下文、允许重新读取，请勿推断成功或重发扣款。

| HTTP | error.code | 处理建议 |
| --- | --- | --- |
| 400 | invalid_csrf | 校验值失效，重新读取会话或 bootstrap 并核对身份 |
| 401 | sign_in_required | 需要重新登录 |
| 401 | sign_in_failed | 账号验证未通过或不在试点范围 |
| 403 | forbidden | 角色或分析权限不足 |
| 403 | family_required | 请先选择家庭 |
| 403 | member_unlock_required | 请先解锁成员 |
| 403 | pin_rejected | PIN 验证失败 |
| 403 | reauthentication_required | 续期需要重新验证密码 |
| 404 | not_found | 功能未启用、记录不可见或游标已失效，勿猜测其他家庭数据 |
| 405 | method_not_allowed | 方法不支持，检查 Allow |
| 409 | member_scope_changed | 重读会话并核对操作对象 |
| 409 | account_session_exists | 已有账号会话 |
| 409 | lock_member_first | 请先锁定当前成员 |
| 409 | progress_changed | 进度版本变化，请刷新 |
| 409 | claim_conflict | 请核对任务申请状态 |
| 409 | redemption_conflict | 请刷新奖励价格、库存与余额 |
| 409 | already_decided | 已被处理，请刷新待办 |
| 409 | refund_conflict | 请核对实扣积分及订单 |
| 409 | adjustment_conflict | 请刷新可用积分与规则 |
| 409 | request_conflict | 同一防重编号不能用于另一笔请求 |
| 422 | invalid_input | 检查参数、字段类型和长度 |
| 429 | rate_limited | 请求过于频繁，请稍后重试 |
| 409 | version_changed | 当前配置已变更。重读并展示新值，重新确认，不自动覆盖。 |
