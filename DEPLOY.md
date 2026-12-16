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
| TASK_TIMEOUT_SEC | 单次审计超时 | 1800 |
| HEARTBEAT_TIMEOUT_SEC | 心跳超时（执行中断判定） | 1200 |
| MAX_PAGES | 爬取页数上限 | 100 |
| CLAUDE_SEO_LOCAL_TARGETS | 假 IP DNS 白名单预置 | 可空；执行器只追加已通过公网校验的主机名 |

不要把 key 写进代码、报告、日志或页面。

### 假 IP DNS 说明（重要）

本机若把公网域名解析到 198.18.0.0/15（代理假 IP），地址校验在确认「主机名本身不是本机/内网/元数据」且解析结果没有真实内网 IP 后，才允许继续，并为该公网主机名设置 CLAUDE_SEO_LOCAL_TARGETS。

不会因此放行：

- localhost / *.localhost / *.local / *.internal 等
- 元数据主机名（如 metadata.google.internal）
- 127.0.0.1、10/8、169.254.169.254 等 IP 字面量
- 无点短主机名

跳转目标使用同一套校验（validate_redirect_url）；claude-seo 的 safe_requests_* 也会在跟随跳转时再次校验。

## 4. 启动与停止

两个进程：

1. 网站 + 接口：/workspace/seo-site/scripts/start-web.sh
2. 审计执行器 + 队列消费 + 定时器：/workspace/seo-site/scripts/start-worker.sh

停止（会强制结束残留进程）：/workspace/seo-site/scripts/stop-all.sh

启动后请确认只有一对 web/worker，避免旧进程用旧代码抢任务或误判心跳超时。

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
5. 分数是启发式模板分，与人工判断分可能不同，但应反映同类严重程度（大量 noindex、薄内容、www、HSTS、LCP 等会把相关类别压到中低分）。不要改分凑 52。

## 7. 打开一个站点的定时巡检

1. 「站点」页登记项目编号、名称、网址、环境。
2. 进入「巡检设置」，勾选开启，设置周期（默认 168 小时）。
3. 可选指定某次完成任务为基线；默认第一次成功结果为基线。
4. 到点后定时器入队（source=scheduled）；若该站已有未完成任务则跳过。
5. 在对比页查看健康分变化与新增/消失/仍在的问题。

验证入队：可将 next_run_at 调到当前时间之前，观察是否出现 source=scheduled 的任务；验证后把下次时间改回周期之后。

## 8. 超时行为

- 单次审计超过 TASK_TIMEOUT_SEC：执行器在步骤间检查截止时间，子进程超时会被终止，任务标为失败「单次审计超时」，然后继续下一个。
- 执行中心跳超过 HEARTBEAT_TIMEOUT_SEC 未更新：视为执行中断，标失败，不自动重跑。长步骤（爬取等）运行中会定期刷新心跳。

## 9. 常见失败原因

| 现象 | 可能原因 |
|---|---|
| 提交被拒 | 非 http(s)、带账号密码、本机/内网/元数据地址 |
| 返回已有任务 | 同站点已有排队或执行中任务（手动去重） |
| 队列已满 | 超过 QUEUE_LIMIT，稍后再试 |
| 任务失败：爬取被 robots 阻止 | 目标站 robots 禁止抓取 |
| 任务失败：心跳超时 | 执行进程中断或旧 worker 残留；不会自动无限重跑 |
| 任务失败：单次超时 | 超过 TASK_TIMEOUT_SEC，已终止执行 |
| 无 PDF | WeasyPrint 依赖缺失；仍有 HTML/Markdown |
| 性能分缺失 | Lighthouse/Chrome 不可用 |
| 假 IP DNS 抓取失败 | 检查目标是否为真正公网主机名；危险名不会进 LOCAL_TARGETS |

## 10. 明确不做

- 不挂公网，不改正式站 SEO，不登录目标站，不提交 IndexNow
- 第一版不做自动通知、不做账号体系、不同时跑多个审计

## 11. 并发与对比说明（复核后补充）

- 全局同时只执行一个审计：领取任务时在同一个写事务里检查是否已有执行中任务，有则不领取。即使误启动多个执行进程也不会同时跑两个审计。
- 执行进程对数据目录加文件锁 data/worker.lock。已有执行进程时，再次启动会直接退出。启动脚本也会先检查。
- 停止：scripts/stop-all.sh 按进程工作目录只结束本项目的网站和执行进程。
- 同一站点去重在写事务中完成，重叠提交也只会保留一个未完成任务。
- 对比页在打开时重新计算。评分规则版本不同的历史结果，会先用保存的原始检查结果按当前规则重算，再比较；无法重算时显示「不可直接对比」，不把分数差标成变差。问题按稳定标识匹配，标题改写不会算成新增或消失。
- 心跳：任务执行期间每 15 秒刷新一次，覆盖抓取、检查、报告和对比阶段。心跳超时只用于执行进程真正中断的情况。


## 12. 注册、登录和个人中心

### 怎么用

1. 打开 /register 注册：用户名 2–32 位，密码至少 8 位。注册成功后自动登录。
2. 之后从 /login 登录，从导航栏「退出」退出。
3. 登录后在首页或站点列表提交检测。任务归提交人所有。
4. 「个人中心」（/me）分三块：我提交的检测、我登记站点的定时巡检、内部数据（仅内部账号可见）。可以从这里打开任务、结果、对比和 PDF。
5. 未登录时可以看首页、登录页、注册页和站点列表，但不能提交检测，也不能打开任务、结果、对比、历史和个人中心；访问这些页面会跳到登录页。

### 密码和会话

- 密码用 scrypt 加随机盐做哈希后保存，不保存明文。
- 会话存在服务端 sessions 表，浏览器只保存随机令牌（HttpOnly、SameSite=Lax cookie），有效期 7 天。退出时服务端删除会话，旧 cookie 立即失效。
- 不要把密码写进日志、页面或文档。

### 谁能看到哪些报告

- 手动检测：只有提交人本人能看任务页、结果页、对比页和下载。别人用任务编号直接打开或下载，返回 404。
- 定时巡检：没有提交人，结果归到站点，只有站点登记人能看。站点登记人是登录后登记该站点的用户。
- 加入登录功能之前的旧记录没有归属用户，不会公开给所有登录用户。没有登记人的站点产生的巡检结果也一样。这些记录只对内部账号可见。
- 内部账号由维护人员在服务器上设置：
  - 设为内部账号：.venv/bin/python scripts/set-internal-user.py 用户名
  - 取消：.venv/bin/python scripts/set-internal-user.py 用户名 --off
  - 内部账号也看不到其他用户的私人报告。
- 对比页只在当前用户有权查看的结果里选对比基准。
- 站点列表中的「最近分」，只有该次结果对当前用户可见时才显示。
- 修改巡检设置：只有站点登记人可以；站点没有登记人时，只有内部账号可以。

### 同一站点两人提交

同一站点已有排队或执行中的任务时，不会重复执行：

- 如果那个未完成任务本人就能看到（自己提交的，或自己登记站点的巡检），返回那个任务。
- 如果那个未完成任务属于别人或是内部数据，返回提示页「该站点正在检查中」（HTTP 409），不显示对方的任务编号、进度和报告。等那次检查结束后再提交，就能得到属于自己的报告。
