# 极光效能部 SEO 优化站

内部通用 SEO 检查网站。填网址即可排队审计，产出网页报告、PDF 与行动计划；支持站点登记与定时巡检对比。

详见 DEPLOY.md。

启动（仅本机 127.0.0.1）：

- ./scripts/start-web.sh
- ./scripts/start-worker.sh

## Docker 一键启动

```bash
docker compose up -d --build
# 打开 http://127.0.0.1:8765/
```

镜像内含 Chromium 与 Lighthouse；web 与 worker 两个服务共享 `seo-data` 数据卷。
快速检查开箱可用；全量审计还需要 claude-seo 检出，按 `docker-compose.yml` 中
注释把本机 claude-seo 目录挂载到容器 `/opt/claude-seo`。

常用配置（环境变量或 config.env）：`WORKER_CONCURRENCY` 并发数、
`RESULT_CACHE_HOURS` 结果缓存、`ALERT_WEBHOOK_URL` 巡检告警、
`REGISTER_INVITE_CODE` 注册邀请码，详见 config.example.env。
