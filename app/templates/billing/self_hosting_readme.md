# Questly Web {{ version }} 自托管

1. 解压 ZIP。将 `.env.example` 复制为 `.env`，填写随机的 `SECRET_KEY`。新实例使用空数据库和独立的项目名。
2. 在解压目录运行 `docker compose -p questly-local up -d --build`。
3. 检查 `curl -fsS http://127.0.0.1:37001/healthz`。服务默认绑定在本机回环地址。远程访问时配置 HTTPS 反向代理，并设置精确的 `PUBLIC_ORIGIN`。
4. 按需配置注册邮件、登录渠道与支付服务。先在隔离环境验证渠道和回调。
5. 家庭 API 默认关闭。试点时，在独立实例的 `.env` 中设置 `FAMILY_API_V1=pilot` 并将测试家庭编号填入 `FAMILY_API_V1_FAMILIES`。重建 Web 容器后运行 `docker compose -p questly-local exec -T web flask --app wsgi family-api-status --expect pilot` 核对范围。详情见 `app/api-v1.zh-CN.md`。

部署更新前备份数据库、配置和上一版镜像。恢复验证使用独立的 Compose 项目和数据卷。运行 `docker compose -p questly-local exec -T web flask --app wsgi family-check` 可生成只读核对报告。
