# Questly Family 家庭积分系统

这个开发分支基于 [v1.9.0 对应的仓库提交](https://github.com/jevonszhou/questly-family/commit/3ecae2cc0410fd950809dd0b223400d93fa79e0e)。使用原有多家庭账号、成员解锁、积分账本和宠物规则。演示网页中的本地数据不会自动导入。

## 在独立环境试用

使用已安装 Docker Compose 的 Linux、PVE 虚拟机或 NAS，进入本项目目录。以下命令适用于全新的测试目录。先检查宿主机环境变量和本地配置，确保 `MONGO_URI` 没有指向现有数据库。使用独立项目名和端口，避免与已有服务共用卷。

```sh
# 仅在不存在 .env 时写入本次测试专用的配置
if [ ! -e .env ]; then
  umask 077
  (
   printf 'SECRET_KEY=%s\n' "$(openssl rand -hex 32)"
   printf 'PORT=37002\nQUESTLY_UI=classic\nTZ=Asia/Shanghai\n'
  ) > .env
fi
docker compose -p questly-preview up -d --build
docker compose -p questly-preview ps
curl -fsS http://127.0.0.1:37002/healthz
```

默认仅监听部署主机的回环地址。在该主机访问 [试用首页](http://127.0.0.1:37002/)。另一台电脑可用 `ssh -L 37002:127.0.0.1:37002 用户名@部署主机` 后从本机浏览器打开。停止试用可执行 `docker compose -p questly-preview down`，保留测试卷。正式部署原默认端口为 37001。

## 家长与孩子的试用路径

| 入口 | 操作与核对 |
| --- | --- |
| 家长首页 | 有孩子时点「体验新版」，选孩子、加分或扣分，核对预计余额和入账流水。点击「返回经典版」可切回。 |
| 任务管理与孩子首页 | 创建带步骤的任务，切换为孩子，完成步骤并填写完成说明。提交后余额不变。 |
| 待审批 | 家长退回并填写意见，孩子查看历史后重新提交。家长通过后只入账一次，按宠物规则核对生命值。删除任务后已提交申请仍可处理。 |
| 奖励商城 | 兑换时扣分，家长交付或拒绝。拒绝按原订单退回，统计时退款单列。 |
| 历史记录 | 新版导航或孩子详情的「完整流水」进入。按孩子、日期、类型或状态查询积分、任务、订单、宠物事件，每页 30 条。 |
| 统计与导出 | 7 天和 30 天趋势沿用分析权限。导出限已解锁本人家长身份且有分析权限的家庭所有者，每次最多 5000 条，记录审计日志。 |

新版可通过 `QUESTLY_UI=modern` 设为新会话默认值，修改配置后重新执行启动命令。当前会话已选的布局优先。切换布局不改数据库。旧版页面如提交后收到 409，请刷新并核对当前成员。

## 积分接口与数据

已解锁会话可访问 `GET /api/v1/ledger`。家长可按 `kid_id` 筛选，孩子只能查询自己。可选 `start`、`end` 使用家庭时区日期，包含结束日。按时间和编号倒序返回 `items`、`next_cursor`、`timezone`。将下一页游标原样进行 URL 编码后传给 `cursor`，空值表示末页。接口使用技术字段名，页面和文件导出采用中文列名。当前接口复用网页登录会话，独立移动设备登录及写入接口仍待开发。

积分余额可用期初余额加期间所有有符号变动核对。任务归属按申请周期，积分统计按实际入账时间。宠物事件保留实际生命值变化，达到上下限时可能与积分变动不同。CSV 和 JSON 用于查询与分析，不包含完整的还原数据。

## 开发与回归测试

本地用 Python 3.12 创建虚拟环境并激活，执行以下命令。没有测试数据库时，部分用例会显示跳过。

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests
git diff --check
```

完整事务测试使用独立的临时 MongoDB 7 副本集。仅对下面的测试项目执行清理命令，每次测试前应确保上次的测试容器已退出。

```sh
docker compose -f compose.test.yml run --build --rm tests
docker compose -f compose.test.yml down -v
```

浏览器测试依赖 Chrome 和仅开发使用的 Playwright，以模拟数据检查家长首页、历史记录和孩子首页。页面请求由 Flask 测试客户端处理，不连接生产环境。

```sh
python -m pip install playwright==1.55.0
python tests/browser_smoke.py
```

[自动测试](.github/workflows/questly-tests.yml) 在推送到 `codex/questly-family-upgrade` 后执行。上线前另行验证真实设备上的已安装网页应用、鸿蒙容器、断网恢复及备份还原。升级既有部署前应备份注册库、各家庭库、部署配置与密钥，在隔离实例恢复并核对后再发布。
