# Questly Family 开发指引

在本目录打开 Codex 项目。应用沿用 Flask、Jinja、PyMongo、MongoDB 7 单节点副本集，入口是 `wsgi.py`。中文运行说明在 [README.zh-CN.md](README.zh-CN.md)。

## 维护约定

- 先检查 `git status -sb` 及当前分支的上游。按可独立验证的功能拆分提交，保留工作区里的其他改动。
- 多家庭身份由 `app/families.py` 解析。家庭查询用 `app/db.py` 中的 `get_db()`，从服务端会话确定家庭。区分系统账号、家庭成员和当前解锁身份。
- 记账、任务、兑换和宠物规则放在 `app/services/`。需要原子完成的写操作共用一个数据库事务。交易通知在事务成功后发送，重试不能重复发放积分。
- 报表聚合优先放在 `app/queries/`。新增导出字段使用白名单，测试权限、家庭时区和退款口径。保持原始流水可追溯。
- 页面保留经典版和新版入口。中文文案兼顾现有翻译机制。表单使用 `csrf_field()`，重复提交可能产生交易时使用 `idempotency_field()`，新增敏感操作同步检查成员切换。
- 不将真实家庭数据、密钥、验证码或备份加入代码和测试。浏览器测试使用模拟家庭，数据库集成测试使用独立副本集。

## 验证

- 快速检查使用 `python -m unittest discover -s tests` 与 `git diff --check`，报告跳过的测试。
- 涉及事务或家庭隔离时，按中文说明执行 `compose.test.yml` 全套测试。改页面时再运行 `python tests/browser_smoke.py`，检查全页和局部导航是否仍匹配。
- 提交前核对暂存范围。推送后核对远端分支提交编号和对应的持续集成结果。
