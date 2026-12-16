# JG-SEO（极光效能部）

内部通用 SEO 检查网站。填网址即可排队审计（快速检查 / 全量审计），产出网页报告、PDF 与行动计划；
支持站点登记、定时巡检对比、关键词排名跟踪、收录监控、AI 可引用性检查、外链分析（出站实测 +
Common Crawl 抓取样本）、报告免登录分享链接，以及免登录小工具（meta/SERP 预览、死链、robots、
sitemap、关键词密度、OG 预览）。

排名/收录数据源在 config.env 配置（SERP API / Search Console），未配置时页面明确标注
「未配置数据源」，不编造数据；公开搜索页抓取为可选尽力方式，默认关闭。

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
