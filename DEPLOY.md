# 极光效能部 SEO 优化站 · 部署文档

日期：2026-12-16
范围：云主机内部运行第一版。不挂公网，不部署到测试/正式业务环境。

## 1. 需要的软件

- Python 3.11+（本机已验证 3.13.5）
- Google Chrome（/usr/bin/google-chrome，用于渲染与 Lighthouse）
- Node.js + 本机 Lighthouse 12.8.2（已在 /workspace/seo-audit/tools）
- claude-seo 检出：/workspace/seo-audit/claude-seo（提交 ab9fe9f，不要改它的内容）
- claude-seo 虚拟环境：/workspace/seo-audit/venv（供检查脚本使用）
- 本项目虚拟环境：/workspace/seo-site/.venv（网站与报告生成）

不需要 claude 命令。写报告 key 可以留空。

## 2. 目录

- /workspace/seo-site ：程序
- /workspace/seo-site/app ：网站与执行器代码
- /workspace/seo-site/data ：数据库与报告（升级程序时保留）
- /workspace/seo-site/data/reports/<任务编号>/ ：报告文件
- /workspace/seo-site/data/raw/<任务编号>/ ：原始检查结果
- /workspace/seo-site/config.env ：运行配置（勿提交密钥）
- /workspace/seo-site/scripts/start-web.sh 、 start-worker.sh 、 stop-all.sh
- /workspace/seo-audit/claude-seo ：只引用，不修改

## 3. 配置项

复制 config.example.env 为 config.env。常用项：

| 项 | 含义 | 默认 |
|---|---|---|
| HOST | 监听地址 | 127.0.0.1（只本机） |
| PORT | 端口 | 8765 |
| DATA_DIR | 数据目录 | /workspace/seo-site/data |
| CLAUDE_SEO_ROOT | 脚本根目录 | /workspace/seo-audit/claude-seo |
| CLAUDE_SEO_PYTHON | 跑脚本的 Python | /workspace/seo-audit/venv/bin/python |
| LIGHTHOUSE_BIN | Lighthouse | /workspace/seo-audit/tools/node_modules/.bin/lighthouse |
| CHROME_PATH | Chrome | /usr/bin/google-chrome |
| REPORT_LLM_KEY | 写报告 key | 留空（空着仍出模板报告） |
| QUEUE_LIMIT | 队列上限 | 20 |
| TASK_TIMEOUT_SEC | 单次超时 | 1800 |
| MAX_PAGES | 爬取页数上限 | 100 |
| CLAUDE_SEO_LOCAL_TARGETS | 假 IP DNS 白名单预置 | 可空；执行器会按任务自动追加目标域名 |

不要把 key 写进代码、报告、日志或页面。

本机若使用 198.18.x 假 IP DNS（与 2026-12-14 审计相同），执行器会为任务目标域名设置 CLAUDE_SEO_LOCAL_TARGETS。真正的本机/内网/元数据地址仍会被拒绝。

## 4. 启动与停止

两个进程：

1. 网站 + 接口：/workspace/seo-site/scripts/start-web.sh
2. 审计执行器 + 队列消费 + 定时器：/workspace/seo-site/scripts/start-worker.sh

停止：/workspace/seo-site/scripts/stop-all.sh

## 5. 确认页面能打开

本机访问 http://127.0.0.1:8765/ 与 http://127.0.0.1:8765/healthz 。
healthz 应返回 ok: true；首页标题为「极光效能部SEO优化站」。

## 6. 用 https://iloverai.com 跑一份并对照

1. 打开首页，输入 https://iloverai.com/ ，点「开始审计」。
2. 等待任务完成（约 10–15 分钟，可离开）。
3. 在结果页查看健康分与 7 类得分，下载网页报告、PDF、行动计划。
4. 与 2026-12-14 对照材料比较：
   - /workspace/seo-audit/iloverai.com-SEO审计报告.md
   - /workspace/seo-audit/iloverai.com-SEO审计报告.pdf
   - /workspace/seo-audit/iloverai.com-SEO行动计划.md
   - 当时健康分 52
5. 分数可能因站点现状或模板评分与人工判断不同而变化，如实记录，不要改分数去凑 52。

## 7. 打开一个站点的定时巡检

1. 「站点」页登记项目编号、名称、网址、环境。
2. 进入「巡检设置」，勾选开启，设置周期（默认 168 小时）。
3. 可选指定某次完成任务为基线；默认第一次成功结果为基线。
4. 到点后定时器入队；若该站已有未完成任务则跳过。
5. 在对比页查看健康分变化与新增/消失/仍在的问题。

## 8. 常见失败原因

| 现象 | 可能原因 |
|---|---|
| 提交被拒 | 非 http(s)、带账号密码、本机/内网/元数据地址 |
| 返回已有任务 | 同站点已有排队或执行中任务（手动去重） |
| 队列已满 | 超过 QUEUE_LIMIT，稍后再试 |
| 任务失败：爬取被 robots 阻止 | 目标站 robots 禁止抓取 |
| 任务失败：心跳超时 | 执行进程中断；不会自动无限重跑，可重新提交 |
| 任务失败：单次超时 | 超过 TASK_TIMEOUT_SEC |
| 无 PDF | WeasyPrint 依赖缺失；仍有 HTML/Markdown |
| 性能分缺失 | Lighthouse/Chrome 不可用 |
| 假 IP DNS 抓取失败 | 检查执行器是否为任务设置了 LOCAL_TARGETS |

## 9. 明确不做

- 不挂公网，不改正式站 SEO，不登录目标站，不提交 IndexNow
- 第一版不做自动通知、不做账号体系、不同时跑多个审计
