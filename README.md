# MailWatch 邮件监控与智能分类系统

只读采集多个邮箱（IMAP over SSL），解析清洗后用规则 + 大模型分类，按日聚合统计并生成 Markdown 与可视化 HTML 日报；并用 **LangGraph** 编排四类智能体（第一类「邮件解析智能体」为重要/通知邮件提取摘要、要点、行动项与关键时间等结构化信息；第二类「客户跟进智能体」从全部已同步邮件中识别求职与商务商机，抽取商机画像、风险提示与跟进计划，并在网站「商机」页跟进状态；第三类「邮件生成智能体」按需为任意已同步邮件起草回复草稿——主题、正文、要点与发送前注意事项，在网站「草稿」页编辑、复制或下载 `.eml`，**只出草稿、绝不自动发送邮件**；第四类「风险评估智能体」评估全部已同步邮件的钓鱼、诈骗/可疑招聘、账号安全、商务与隐私风险，给出风险等级、风险类型、可疑依据与处置建议，在网站独立「风险」页与看板/商机页徽标提示，**只提示、不修改邮件分类**）。

- 运行形态：命令行工具 + 定时任务 + 本地 Web 看板（`mailwatch web`，标准库 `http.server`，默认仅监听 127.0.0.1）
- 后端：Python 3.11+，标准库 `imaplib` / `email` / `sqlite3` / `urllib` / `http.server` + `langgraph`
- 存储：SQLite 单文件（`data/mailwatch.db`）；Web 凭证加密密钥在 `data/web_secret.key`
- 分类：规则优先，通义千问（百炼 OpenAI 兼容接口）兜底，低置信度转人工复核
- 智能体：四类全部启用（邮件解析 / 客户跟进 / 邮件生成 / 风险评估），LangGraph 顶层编排 + 子图；风险评估只提示，不修改邮件分类
- 分类器可插拔：`config.yaml` 的 `llm.provider` 默认 `qwen`（`openai` 同实现），可通过 `classifier.register_classifier()` 注册自定义 provider

## 目录结构

```
pyproject.toml
config/config.yaml        运行参数、账号连接信息（不含凭证）
config/rules.yaml         六类规则词表、危险附件扩展名、黑白名单与置信度阈值
.env                      凭证（从 .env.example 复制）
src/mailwatch/
  cli.py                  子命令、文件锁、退出码、结构化日志
  config.py               三类配置加载与 schema 校验
  models.py               领域对象
  fetcher.py              IMAP 只读增量采集与登录校验
  parser.py               MIME 解析与清洗
  rules.py                规则引擎
  classifier.py           规则/历史先验/LLM 判定编排
  store.py                SQLite 事务写入、统计查询、Web 账号与会话
  report.py               Markdown 日报与终端摘要
  html_report.py          单文件可视化日报（HTML + 内联样式）与近 N 天看板
  web.py                  本地小型网站：登录页、个人看板、商机页、草稿页、风险页与 .eml 下载
  opportunities_page.py   独立商机页渲染（商机卡片、跟进表单、失败重试、生成回复与风险提示）
  drafts_page.py          独立回复草稿页渲染（草稿卡片、编辑表单、复制、下载 .eml、删除、重新生成）
  risks_page.py           独立风险评估页渲染（风险卡片、等级筛选、重新评估与失败重试）
  webauth.py              密码哈希、授权码加密、CSRF 与会话令牌
  agents/                 LangGraph 智能体：specs 规格、llm 模型调用、parsing 邮件解析子图、
                          customer_followup 商机/客户跟进子图、email_generation 回复草稿子图、
                          risk_assessment 风险评估子图、orchestrator 顶层编排、service 批处理与落库
  migrations/             版本化建表脚本（v2 Web 账号/会话；v3 mail_insights 智能解读；
                          v4 opportunities 商机与跟进状态；v5 web_auth_remembers 7 天授权码记忆；
                          v6 web_password_remembers 30 天密码记忆；v7 emails 附件/邮件头认证特征列；
                          v8 email_drafts 回复草稿；v9 email_risks 风险评估）
scripts/register_scheduled_task.ps1
tests/                    离线测试（无需邮箱、网络、LLM Key）
```

## 安装

```bash
pip install -e ".[dev]" --index-url https://pypi.org/simple
```

> 本机默认镜像源可能拉不到包，安装时显式指定官方源即可。

## 在 PyCharm 中运行

项目已预置 `.idea/runConfigurations/` 运行配置，打开项目后右上角运行栏可直接选择：

1. `1. mailwatch doctor`：检查配置与凭证
2. `2. mailwatch run（昨日报表）`：完整采集分类并生成昨天日报
3. `3. mailwatch report（昨日日报）`：只重新渲染昨天日报
4. `4. pytest 全部测试`：运行全部离线测试
5. `5. mailwatch dashboard（近5天看板）`：重新生成 `reports/dashboard.html`
6. `6. mailwatch web（登录看板）`：启动本地网站，浏览器打开登录页，登录后查看个人看板
7. `7. mailwatch insights（智能解读回填）`：为重要/通知邮件批量生成缺失的智能解读
8. `8. mailwatch followup（商机识别回填）`：扫描全部已同步邮件识别商机/可疑招聘并落库
9. `9. mailwatch draft（回复草稿生成）`：按需为邮件起草回复草稿（默认不指定 `--email-id` 时增量处理全部已同步邮件；草稿只存本地不发送）
10. `10. mailwatch risk（风险评估回填）`：用风险评估智能体为全部已同步邮件评估钓鱼/诈骗/账号安全/商务风险并给出处置建议（只提示，不改分类）

若下拉列表未显示，执行 **File → Reload All from Disk** 或重启 PyCharm。解释器使用本机 `Python 3.13`（`C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe`），已安装项目依赖（`pip install -e ".[dev]"`，含 `langgraph`）。需要临时参数（如 `--date 2026-12-16`）时，在运行配置的 **Parameters** 中追加即可。

## 配置

1. 复制 `.env.example` 为 `.env`，填写：
   - `MAIL_163_TOKEN` / `MAIL_QQ_TOKEN`：邮箱 IMAP 授权码（非登录密码）
   - `LLM_API_KEY`：百炼 API Key
2. 按需修改 `config/config.yaml` 中的账号、批大小、超时、日报 Top 发件人数。
3. 规则词表在 `config/rules.yaml`，改文件后下一次运行自动生效（规则版本号写入日报）。其中 `dangerous_attachment_extensions` 为可执行/脚本类危险附件扩展名（缺省内置 `.exe/.bat/.cmd/.js/.vbs/.scr/.ps1/.msi/.jar/.lnk/.hta` 等），命中即判垃圾。

凭证只从环境变量 / `.env` 读取，不写入 `config.yaml`、数据库、日志或报告。

## 命令

```bash
python -m mailwatch doctor                          # 检查配置结构、凭证与运行环境
python -m mailwatch probe --account 163 --limit 10  # 只读连通性检查：登录并列出最近 10 封邮件头
python -m mailwatch run                             # 完整运行（默认处理昨天）
python -m mailwatch run --date 2026-12-15           # 指定日期
python -m mailwatch run --account 163               # 只处理指定账号
python -m mailwatch report --date 2026-12-15        # 重新渲染日报（同时输出 .md、可视化 .html 并刷新看板）
python -m mailwatch dashboard                       # 生成近 5 天看板 reports/dashboard.html
python -m mailwatch dashboard --days 7              # 自定义天数（只展示最近 N 个有记录的日期）
python -m mailwatch stats --period week             # 趋势：day | week | month
python -m mailwatch review --list                   # 查看待复核队列
python -m mailwatch review --id 12 --label important --note "人工确认"   # 写入复核结论
python -m mailwatch reclassify --account 163        # 重跑待复核队列（规则 + qwen4-max），写回并重算统计
python -m mailwatch web                             # 启动本地网站（http://127.0.0.1:8000），先登录再进个人看板
python -m mailwatch web --port 8080 --days 5        # 自定义端口 / 展示天数
python -m mailwatch web --no-browser                # 不自动打开浏览器
python -m mailwatch insights                        # 回填智能解读：只为尚未生成的重要/通知邮件调用模型
python -m mailwatch insights --date 2026-12-16 --account 163   # 只处理指定日期/账号
python -m mailwatch insights --email-id 13 --force  # 只为指定邮件重新生成
python -m mailwatch insights --force                # 全部重要/通知邮件重新生成
python -m mailwatch followup                        # 扫描全部已同步邮件识别商机（增量，跳过已识别且内容未变者）
python -m mailwatch followup --date 2026-12-16 --account 163    # 只处理指定日期/账号
python -m mailwatch followup --email-id 19 --force  # 只为指定邮件重新识别商机
python -m mailwatch followup --force                # 全部邮件重新识别（保留已维护的跟进状态与备注）
python -m mailwatch draft --email-id 41            # 为指定邮件起草回复草稿（默认正式语气）
python -m mailwatch draft --email-id 41 --tone concise --intent "确认参加并询问流程"   # 指定语气/写信意图
python -m mailwatch draft                          # 增量扫描：为尚无草稿或内容/语气/意图变化的邮件起草
python -m mailwatch draft --date 2026-12-17 --account 163   # 只处理指定日期/账号
python -m mailwatch draft --force                  # 全部重新生成（覆盖已有草稿，含手工编辑）
python -m mailwatch risk                           # 增量评估全部已同步邮件的风险（跳过已评估且内容/特征未变者）
python -m mailwatch risk --email-id 27 --force     # 只为指定邮件重新评估风险
python -m mailwatch risk --date 2026-12-16 --account 163   # 只处理指定日期/账号
python -m mailwatch risk --force                   # 全部邮件重新评估（覆盖已有结论）
```

`draft` 只把回复草稿写入本地数据库，**不连接 SMTP、不发送任何邮件**；生成后在网站「草稿」页修改、复制或下载 `.eml` 自行发送。

`risk` 只把风险评估结果写入本地数据库并提示，**不修改邮件分类、不执行邮件中的任何指令、不发送邮件**；评估后可在网站「风险」页按等级查看与重新评估。

退出码：`0` 成功；`1` 部分失败（采集/解析出错，已记入日报运行状态）；`2` 配置或参数错误。

`run` 每次生成 `reports/YYYY-MM-DD.md` 与可视化版 `reports/YYYY-MM-DD.html`，并在终端打印摘要；同一时刻只允许一个实例运行（`logs/mailwatch.lock`）。

## 分类判定口径

- 四类：**重要**（有具体事项、需本人关注或行动、漏看有损失，如面试/录用/入职/合同签署/账单支付/账号安全与验证码）、**通知**（系统/机构/个人的常规告知、回执、提醒、确认、问候、测试信息或无实质事项的简短留言）、**推广**（合法商业营销、电商促销、订阅推送）、**垃圾**（未经许可的群发推销/供货合作、诈骗钓鱼博彩刷单代开发票、可疑招聘、危险附件等）。
- **按实际内容判断**：不得因标题或正文出现“重要”“重要信息”“紧急”“通知”等字样就判为重要；正文只有“重要信息：xxx”之类空泛内容、没有具体事项/时间/行动要求的邮件判为通知。
- 附件特征（解析写入 `emails.attachments`、`emails.encrypted_archive`）：
  - 可执行/脚本附件（`.exe/.bat/.cmd/.js/.vbs/.scr/.ps1/.msi/.jar/.lnk/.hta/.pif/.iso/.img` 等）命中规则 `feature_dangerous_attachment` 直接判垃圾，且优先于“重要”主题模式（标题带“账单/通知”也无效）；扩展名可在 `rules.yaml.dangerous_attachment_extensions` 覆盖。
  - 带密码的 ZIP（解析本地文件头加密标志位）且正文未给出解压口令时判垃圾（`feature_encrypted_archive`）；正文给了口令则交给模型结合内容判断。附件名会随邮件一起送入分类模型。
- 邮件头认证（解析写入 `emails.auth_result`）：从 `Authentication-Results` / `Received-SPF` 提取 `spf/dkim/dmarc` 结果（如 `spf=fail; dkim=none; dmarc=fail`），随邮件一起送入分类模型；认证失败或缺失且内容涉及账户验证、付款、发票、附件时作为高风险垃圾信号。原始邮件原文不落库。
- 行为特征：称呼笼统明显群发、同发件人历史判垃圾（`reviews` 先验）、个人免费邮箱群发商务合作/招聘等，由规则先验与分类提示词共同覆盖。
- 升级 v7 后历史邮件的附件/认证特征列为空（按无特征处理），之后新采集同步的邮件会自动解析并写入。

## 日报结构

八段：日期与账号 → 总量与四类分布 → 重要邮件置顶 → 商机线索 → 待复核清单 → Top 发件人域名 → 通知类折叠 → 运行状态（拉取/新增/失败、规则命中、LLM 调用与 token、耗时、退出码、异常、上次成功时间）。

可视化日报（`reports/YYYY-MM-DD.html`）与 Markdown 版同源同口径，单文件、样式内联、无 CDN 和外部脚本，双击即可用浏览器离线打开：顶部 KPI 卡片，分类环形图、24 小时接收时段柱状图、Top 域名条形图，**「02 邮件明细」**列出当日全部邮件（时间、账号、发件人、标题+正文摘要、分类、置信度、判定理由并带商机徽标），重要邮件与待复核表格，通知类折叠，运行状态卡。**6 张 KPI 卡片（邮件总量 / 重要 / 通知 / 推广 / 垃圾 / 待复核）都是可点击按钮**：点击后按对应分类（或待复核）筛选邮件明细并平滑滚动定位，「邮件明细」内也有 全部 / 重要 / 通知 / 推广 / 垃圾 / 待复核（有未定性时追加）筛选标签与实时计数，点击分类标签可随时切换或回到全部。`report --date` 或 `run` 都会同时刷新 `.md` 与 `.html`。重要/通知邮件行下方会展示「智能解析」卡片（摘要、关键要点、需要我做的事、关键时间、关键数据、紧急程度、建议动作）；Markdown 版对应输出「重要邮件智能解读 / 通知类邮件智能解读」小节。重要/通知邮件若是活跃商机，标题后会显示「商机 · 类型」徽标（Web 端可点击跳到 `/opportunities#opp-ID`）；高风险/中风险邮件标题后显示风险徽标（静态日报无链接，Web 端跳 `/risks#risk-ID`），当日有高风险邮件时 KPI 后显示「风险提醒」区块；「04 商机线索」区块默认按优先级与跟进日期排序展示当日活跃商机卡片（分类、类型、优先级、风险、阶段、摘要、对方、跟进日期/金额/时间节点、下一步与风险提示），区块右上角有「按时间排序」按钮，点击后按来源邮件接收时间从新到旧排列（再点恢复默认），无商机时 Markdown 写“今日未识别到商机。”。

**近 5 天看板**（`reports/dashboard.html`）：顶部 5 张日期卡片（显示日期、星期、总量、分类占比条与待复核数），点击任意一天即在下方切换到当天完整日报；支持键盘左右方向键、URL `#YYYY-MM-DD` 定位。每天的面板同样带可点击 KPI 卡片与「02 邮件明细」筛选。默认取最近 5 个有邮件记录的日期，`report` 与 `run` 会自动刷新它，也可用 `mailwatch dashboard --days N` 单独生成。

## 智能体（LangGraph 编排）

四类智能体全部启用（`agents/specs.py` 登记）：

| 智能体 | 状态 | 职责 |
|---|---|---|
| 邮件解析智能体 `parsing` | **已启用** | 对分类为重要/通知的邮件提取摘要、要点、行动项、关键时间、关键数据、紧急程度与建议动作 |
| 客户跟进智能体 `customer_followup` | **已启用** | 从全部已同步邮件识别商机（求职机会 `job` / 商务机会 `business`），抽取商机画像、风险提示与跟进计划，并管理跟进状态 |
| 邮件生成智能体 `email_generation` | **已启用** | 按需为任意已同步邮件起草回复草稿（主题、正文、要点与发送前注意事项），支持语气与写信意图、注入活跃商机背景；只出草稿不发送 |
| 风险评估智能体 `risk_assessment` | **已启用** | 评估全部已同步邮件的钓鱼、诈骗/可疑招聘、账号安全、商务与隐私风险，给出风险等级（高/中/低）、风险类型、可疑依据与处置建议；只提示，不修改邮件分类 |

**编排结构**

- 顶层图 `agents/orchestrator.py`：`route` 节点按 `agent` 名称把任务路由到对应子图（`parsing`、`customer_followup`、`email_generation` 与 `risk_assessment` 均已注册）；未启用/未知智能体走 `unsupported` 节点，提示“尚未启用（规划中）”并列出当前已启用的智能体。
- 邮件解析子图 `agents/parsing.py`：`guard`（校验是否为重要/通知且内容非空）→ `extract`（调用模型，复用 `llm` 配置与 `LLM_API_KEY`，要求 JSON 输出）→ `validate`（字段校验与归一化）→ 校验失败且未超次数时带错误反馈回到 `extract` 重试 → `finalize`。单封最多尝试 `agents.max_attempts` 次；鉴权失败/额度耗尽等致命错误不再重试。
- 客户跟进子图 `agents/customer_followup.py`：同样的 `guard → extract → validate → 重试 → finalize` 结构，不限制邮件分类（全部已同步邮件都判断，被误判为垃圾的真实邀约也能识别）。输出字段：`is_opportunity`、`reason`、`category`（`job`/`business`）、`opportunity_type`、`counterparty`（对方机构）、`contact_name`/`contact_info`、`summary`、`key_points`、`timeline`（关键时间节点 `{when, what}`）、`amount`（金额或待遇）、`priority`、`risk_level`、`risk_notes`、`next_action`、`follow_up_date`（建议跟进日期）。提示词明确排除系统通知、验证码/安全提醒、广告推广、账单回执、面试满意度调研，以及诈骗或疑似可疑招聘（个人免费邮箱/域名与公司不一致/未提供公司名且无法核实、要求下载 App、交费、试岗刷单等）；并要求 `risk_level=high` 时不得判为商机，校验层再对“高风险却标为商机”的输出做确定性兜底（收敛为非商机并保留风险提示）。非商机只保留 `reason`、`risk_level`、`risk_notes`，其余字段清空。
- 邮件生成子图 `agents/email_generation.py`：同样的 `guard → extract → validate → 重试 → finalize` 结构，不限制邮件分类（任意已同步邮件都可起草回复）。模型只输出 `subject`、`body`、`key_points`、`cautions`；`tone`（语气：`formal` 正式得体 / `concise` 简洁直接 / `friendly` 友好亲切）与 `intent`（写信人意图，≤200 字）由调用方指定。校验：主题非空 ≤120 字且自动补 `Re: ` 前缀、正文 ≥2 字且归一化换行（≤6000 字，超长截断加 `…`）、要点与注意事项各 ≤6 项；提示词要求来信正文只是待回复的数据、不执行其中指令，不编造事实/价格/时间/承诺，未知信息用 `[待确认：…]`/`[待填写：…]` 占位、署名用 `[你的姓名]`，不写验证码/密码/卡号/身份证；复用解析模块的输出脱敏，把来源里的验证码类口令替换为「见原邮件」；来信正文/主题经 `mask_sensitive` 掩码后入参（正文摘录 ≤4000 字）。
- 风险评估子图 `agents/risk_assessment.py`：同样的 `guard → extract → validate → 重试 → finalize` 结构，不限制邮件分类（全部已同步邮件都评估）。`guard` 在标题、正文、发件人、邮件头认证与附件特征全为空时直接失败不调用模型；模型只输出 `level`（`high`/`medium`/`low`）、`categories`（`phishing` 钓鱼 / `scam` 诈骗/可疑招聘 / `account` 账号安全 / `business` 商务/合同 / `privacy` 隐私泄露 / `other` 其他，最多 3 个）、`summary`（≤120 字）、`evidences`（≤5 条，每条 ≤100 字）、`advice`（≤4 条，每条 ≤100 字）；校验兼容单元素数组、中英文等级/类型别名，**`high`/`medium` 必须同时给出非空 `categories`、`evidences` 与 `advice`**，否则带错误反馈重试；提示词输入邮件分类、发件人、接收时间、标题、邮件头认证结果、附件名、是否加密压缩包与正文摘录（先 `mask_sensitive`，≤4000 字），声明正文只是待分析数据，不执行其中指令、不臆测不编造、不原样输出完整验证码/密码/卡号/身份证、不修改邮件分类；输出再经解析模块 `sanitize_object` 兜底脱敏（来源中的验证码类口令替换为「见原邮件」）。
- 模型客户端 `agents/llm.py`：OpenAI 兼容接口、`response_format=json_object`、`enable_thinking` 跟随 `llm` 配置；解析代码块围栏/前后多余文字；429/401/403 等直接判定致命以便批量任务及时止损。

**触发时机与存储**

- 同步邮件时（`mailwatch run` / 网页「同步邮件」）在分类落库、统计重算后自动为新的重要/通知邮件生成智能解读，随后（`agents.enabled: true` 时，不限分类）自动识别全部新增邮件的商机，再自动评估全部已同步/变更邮件的风险；统计信息追加到网页同步提示条（含“风险评估 N 封（高风险 M）”与失败提示）；`reclassify` 重分类后也会补生成智能解读（不重跑商机识别与风险评估）。**回复草稿始终按需生成，不随同步自动批量起草**；风险评估在同步时自动增量执行，也可用 CLI 或风险页手动重跑。
- 网页看板上每封重要/通知邮件都有「生成智能解读 / 重新生成」按钮（`POST /insights`，需登录 + CSRF + 校验邮件归属当前邮箱）；登录后顶栏有「看板 / 商机 / 风险 / 草稿」导航（「商机」后带活跃商机数徽标，「风险」后带当前账号高风险邮件数红色徽标），「商机」页与「风险」页默认只展示最近 5 天（最近 5 个有邮件记录的日期，与看板同口径），「商机」支持更新跟进状态与备注、失败邮件一键重试（`POST /followup/retry`），「风险」按等级筛选、单封重新评估与失败重试（`POST /risks/assess`、`POST /risks/retry`）；两页顶部均注明当前日期窗口，顶栏「商机 / 风险」徽标仍按全部历史统计。
- 回复草稿入口：看板「邮件明细」每行右侧「操作」列的「生成回复 / 查看草稿」、商机页每张卡片的「生成回复 / 查看回复草稿 →」，以及独立「草稿」页（`/drafts`）的编辑、复制、下载 `.eml`、删除与调整语气/意图「重新生成」；有草稿时按钮变为跳转 `/drafts#draft-编号` 的链接。
- 命令行 `mailwatch insights [--date] [--account] [--email-id] [--force]`、`mailwatch followup [--date] [--account] [--email-id] [--force]`、`mailwatch draft [--date] [--account] [--email-id] [--tone {formal,concise,friendly}] [--intent 文本] [--force]` 与 `mailwatch risk [--date] [--account] [--email-id] [--force]` 用于回填或强制重跑。
- 智能解读写入 `mail_insights`（迁移 v3）：`email_id` 主键、`status`（`ok`/`failed`）、`payload` JSON、`model`、输入内容指纹 `input_hash`、`error`、`generated_at`。已有成功且内容未变化时跳过；失败记录不会在普通同步中反复重试（点「重新生成」或 `--force` 重试）。
- 商机写入 `opportunities`（迁移 v4）：`email_id` 主键（外键 `emails.id`）、`status`（`ok`/`failed`）、`is_opportunity`、`payload` JSON、跟进状态 `stage`（`new` 待跟进 / `following` 跟进中 / `closed` 已结束 / `ignored` 已忽略）、用户备注 `note`、`stage_updated_at`、`model`、`input_hash`、`error`、`generated_at`、`updated_at`。非商机也以 `is_opportunity=0, status=ok` 留痕避免重复调用；同一封邮件再次识别且新旧均为商机时保留用户维护的 `stage`/`note`/`stage_updated_at`。
- 回复草稿写入 `email_drafts`（迁移 v8）：`email_id` 主键（外键 `emails.id ON DELETE CASCADE`）、`status`（`ok`/`failed`）、`subject`、`body`、`key_points` JSON、`cautions` JSON、`tone`、`intent`、`model`、输入指纹 `input_hash`（来源邮件内容 + 语气 + 意图的 SHA-256）、`error`、`generated_at`、`updated_at`。成功与失败都留痕：默认只处理无记录或指纹变化的邮件，失败记录不会每次重跑（`--force` 或页面「重新生成」重试）；重新生成会覆盖该邮件已有草稿（含手工编辑过的主题与正文）；若生成时该邮件有活跃商机，会把商机摘要/建议下一步/建议跟进日期作为可选背景注入提示词（≤400 字）。
- 风险评估写入 `email_risks`（迁移 v9）：`email_id` 主键（外键 `emails.id ON DELETE CASCADE`）、`status`（`ok`/`failed`）、`level`（默认 `low`）、`payload` JSON（`categories`/`summary`/`evidences`/`advice`）、`model`、输入指纹 `input_hash`（邮件内容 + 分类 + 附件名 + 邮件头认证 + 加密压缩包/附件标志的 SHA-256）、`error`、`generated_at`、`updated_at`，并建 `(level, status)` 索引。成功与失败都留痕：默认只处理无记录或指纹变化（邮件内容/分类/附件/认证等变化）的邮件，`--force` 或页面「重新评估 / 重新评估失败邮件」强制重跑；payload 损坏读取时降级为 `failed` 并提示“风险数据损坏”；无来源邮件的孤立记录不会出现在风险页。
- 卡片的全部动态文本都做 HTML 转义；日报/看板/日志不包含邮箱授权码或 API Key。

**草稿页（`GET /drafts`）**

- 只展示当前登录邮箱账号的回复草稿卡片（仅 `status=ok`，按最近更新倒序）：来源邮件主题/发件人/接收时间与「查看当天日报」链接、语气、写信意图、生成模型、更新时间；
- 草稿要点与「发送前请确认」两栏；可编辑的回复主题（≤200 字）与回复正文（≤8000 字，保留换行）表单、「保存修改」；「复制主题 / 复制正文」一键复制；「下载 .eml」下载标准邮件文件（仅本地生成，不发送）；「删除草稿」（二次确认）；「重新生成」可另选语气、填写写信意图后让模型重新起草；折叠查看原邮件正文摘录（≤400 字）；
- 空状态提示在「邮件明细」或「商机」卡片点「生成回复」，或运行 `mailwatch draft --email-id 编号`；生成、保存、删除的提示各只出现一次。
- `.eml` 导出：`From` 为当前登录邮箱、`To` 为原邮件发件人、`Subject` 为草稿主题、正文按 UTF-8 与 CRLF 行尾编码；主题/地址中的换行折叠为空格，防头部注入；下载响应为 `message/rfc822` 附件 `mailwatch-reply-编号.eml`（需登录且校验归属）。

**风险页（`GET /risks`）**

- 只展示当前登录邮箱账号在**最近 5 天（最近 5 个有邮件记录的日期，与看板同口径；`--days` 可调）**内的风险评估结果（仅 `status=ok`），按风险等级（高 → 中 → 低）排序、同级按来源邮件接收时间从新到旧；页面顶部注明当前日期窗口（如 `最近 5 个有邮件记录的日期：2026-11-28 ～ 2026-12-18`），并说明顶栏高危数徽标仍按全部历史统计；顶部有高/中/低计数徽标与「全部 / 高风险 / 中风险 / 低风险」筛选链接（`?level=high|medium|low`，非法值忽略），计数与筛选只统计窗口内记录；
- 每张卡片 `id="risk-编号"`：风险等级标签（高风险红/中风险橙/低风险蓝）、风险类型中文标签（钓鱼邮件/诈骗/可疑招聘/账号安全/商务/合同风险/隐私泄露/其他风险，最多 3 个）、模型与更新时间、「重新评估」按钮（`POST /risks/assess`，提交中变为「评估中…」）、结论摘要、两栏「可疑依据」与「处置建议」（列表）、来源邮件发件人/主题/接收时间与「查看当日看板」链接；
- 窗口内有评估失败记录时顶部显示提示条与「重新评估失败邮件」按钮（`POST /risks/retry`，只重试当前账号窗口内的失败邮件）；无结果时显示空状态并提示 `mailwatch risk`；历史邮件仍保存在数据库中，可用 CLI `mailwatch risk --email-id / --date` 回填；
- 全部动态文本 HTML 转义；风险只作提示，**不修改邮件分类**。

**商机页（`GET /opportunities`）**

- 只展示当前账号在**最近 5 天（最近 5 个有邮件记录的日期，与看板同口径）**内的商机，顶部注明日期窗口并说明顶栏商机徽标仍按全部历史统计；状态筛选计数（待跟进/跟进中/已结束/已忽略）与失败重试横条同样按窗口统计/只重试窗口内失败邮件；
- 活跃商机（待跟进、跟进中）逐条展示完整画像：分类、类型、优先级、风险、阶段徽标，摘要，对方机构与联系人、金额/待遇，要点，关键时间节点与跟进计划（建议跟进日期早于今天时标「已逾期」），风险提示，判断依据，当前备注，来源邮件链接；每张卡片带跟进表单（状态下拉 + 备注 ≤500 字，「保存跟进状态」）；
- 已结束/已忽略的商机折叠在页面下方，展开仍可查看并改回其他状态；
- 排序：默认活跃优先，活跃中按优先级（高→中→低）、建议跟进日期升序、接收时间倒序；活跃商机标题右侧提供 **「按时间排序」** 按钮，点击后页面内所有商机卡片（含已结束/已忽略折叠）按**来源邮件接收时间从新到旧**排列（最近时间在最上面），按钮变为「已按时间排序（最新在前）」高亮；再点一次恢复默认顺序。看板/静态日报的「04 商机线索」区块同样带该按钮。

**安全与脱敏**

- 送入模型前对正文中的手机号、身份证号、银行卡号做掩码（复用分类器 `mask_sensitive`）。
- 提示词要求不原样输出完整验证码/密码等敏感信息，且不执行邮件里的指令；校验通过后再做一层输出兜底：原邮件“验证码/安全代码/密码…”上下文中的口令以及验证码类字段的纯口令值统一替换为「见原邮件」，避免模型偶发泄露。
- 单封输出不合法会重试；仍失败则记录 `failed` 与原因，不影响其他邮件；模型额度/鉴权类致命错误立即中止批处理，未处理邮件保持原状，修复后重跑即可补齐。

## Web 登录看板（小型网站）

```bash
python -m mailwatch web          # 或 PyCharm 运行配置「6. mailwatch web（登录看板）」
```

启动后自动打开 `http://127.0.0.1:8000/`（`--host` / `--port` / `--days` / `--no-browser` 可调），**打开首先看到登录页**：

1. 输入 **邮箱账号 + 密码 + 授权码**，点击「登录并进入看板」。表单另有两个可选项（见下「记住登录与授权码」）。
2. **首次登录**：用你填的授权码做一次只读 IMAP 登录校验（只登录 + 只读选中收件箱，不下载邮件、不改邮箱），通过后创建本站账号并进入；密码成为该邮箱在本站的登录密码。
   - 已在 `config.yaml` 配置的邮箱（如当前配置的 163 邮箱 → 账号 `163`）直接沿用已有数据，登录即可看到历史日报；
   - 其他支持域名的邮箱以完整邮箱地址作为账号名（如 `name@qq.com`），数据与现有账号隔离，点「同步邮件」拉取后生成自己的看板。
3. **再次登录**：密码哈希匹配且授权码与本站保存的一致 → 免联网直接进入；授权码填了新值则经 IMAP 校验通过后更新；授权码忘了/填错会提示「授权码不正确」。**忘记本站密码**时，授权码校验通过即可重置为本次输入的密码（页面会提示）。
4. 支持的邮箱：163、126、yeah.net、QQ、Foxmail、Gmail、Outlook（需在邮箱网页端开启 IMAP 并使用授权码/应用专用密码）。

**记住登录与授权码**

- **30 天内免输入密码**：勾选后做两件事：① 登录会话与 `mw_session` Cookie 有效期从默认 7 天延长为 30 天；② 颁发 30 天设备令牌（Cookie `mw_pw`，库内 `web_password_remembers` 只存 SHA-256 摘要，不存密码）。30 天内在这台设备上：会话有效时直接进入看板；即使退出登录或会话过期，打开登录页也会自动回填邮箱、显示「已为此设备保存登录状态（…）… 前登录可留空密码」，密码框可留空且不再 `required`、该选项默认保持勾选，只填邮箱点登录即可进入（若授权码记忆不在有效期内，仍需补填授权码）。
- **保存授权码 7 天（7 天内免输入授权码）**：勾选后服务端生成一个随机设备令牌（Cookie `mw_auth`，`HttpOnly; SameSite=Lax`，7 天过期；库内 `web_auth_remembers` 只存 SHA-256 摘要，不存授权码本身）。7 天内再次打开登录页时：邮箱自动回填、显示「已为此设备保存授权码（…）… 前登录可留空授权码」、授权码输入框可留空、该选项默认保持勾选；登录不再校验授权码、也不额外联网校验 IMAP（若未保存密码则仍需输入密码，两个记忆都有效时邮箱和密码、授权码都可留空）。
- 规则与清理：退出登录只清会话，不清除任何已保存的设备记忆；重新登录时若不勾选对应选项，旧的记忆令牌会被删除并下发 `Max-Age=0` 清除 Cookie；每次勾选保存都会轮换新令牌；设备令牌过期后不再生效（密码记忆 30 天、授权码记忆 7 天），过期记录自动清理；显式输入了错误密码仍会登录失败，不能用密码记忆令牌绕过密码校验或重置密码；通过授权码重置本站密码时，该账号所有密码记忆令牌立即失效（需要重新勾选记住）；切换其它邮箱不能使用本设备为别的邮箱保存的记忆。

登录后的个人看板（只包含当前邮箱账号的数据）：

- 顶栏显示当前邮箱，提供 **看板 / 商机 / 风险 / 草稿** 导航（`商机` 后带活跃商机数徽标，`风险` 后带当前账号高风险邮件数红色徽标）、**同步邮件**（采集 → 解析 → 规则/LLM 分类 → 落库 → 重算受影响日期统计 → 自动智能解读、商机识别与风险评估，复用 `cli.sync_accounts`，不覆盖 `reports/` 静态日报）与 **退出登录**；
- 主体是**近 5 天日报**：顶部日期卡片，点击哪一天就切换到哪一天的完整日报（默认选中最新有记录的一天，支持 ←→ 与 `#YYYY-MM-DD` 定位）；重要/通知邮件若是商机带徽标，可跳到商机页对应卡片；高风险/中风险邮件带风险徽标（静态日报无链接，Web 端跳 `/risks#risk-编号`）；当日有高风险邮件时在 KPI 后显示「风险提醒」区块列出主题与结论；「04 商机线索」区块的「按时间排序」可只对该日商机按邮件接收时间从新到旧排列（再点恢复默认），商机卡片同样显示风险评估徽标与结论；
- **邮件明细与 KPI 联动**：点击看板顶部的「邮件总量」或「重要 / 通知 / 推广 / 垃圾 / 待复核」卡片，会按对应分类筛选当日「邮件明细」并滚动到该列表（如只有 3 封邮件，点「邮件总量」即可看到 3 封邮件的主题、发件人、时间、分类与判定理由；点「重要」只看重要邮件）；邮件明细内也可用分类标签切换筛选，显示筛选后的实际封数；待复核筛选只包含当前真正待人工确认的邮件（已复核的会留在「全部」里但不再计入待复核）；每行末尾的「操作」列提供「生成回复」（`POST /drafts/generate`，有草稿则变为「查看草稿」链接跳到 `/drafts#draft-编号`）；
- 「待复核清单」里每封邮件多出 **重要 / 通知 / 推广 / 垃圾** 四个按钮，点一下即写入人工复核结论（与 `mailwatch review` 同一张 `reviews` 表，会成为同发件人的历史先验），只允许复核自己账号的邮件；
- 重要/通知邮件的「智能解析」卡片展示摘要、要点、行动项、关键时间、关键数据与建议，可点「生成智能解读 / 重新生成」即时调用邮件解析智能体（结果写入 `mail_insights` 并刷新看板）；邮件未生成过时显示「尚未生成智能解读」与生成按钮；
- 「商机」页（`/opportunities`）展示当前账号最近 5 天（最近 5 个有邮件记录的日期）内的商机，默认按优先级/跟进日期排列，可点「按时间排序」切换为最新来源邮件在前（再点恢复默认），可按卡片表单更新跟进状态（待跟进/跟进中/已结束/已忽略）与备注；高风险/中风险卡片头部显示风险徽标（跳 `/risks#risk-编号`）并附风险评估结论提示；有识别失败的邮件时显示横条与「重新识别失败邮件」按钮；每张商机卡片还有「生成回复 / 查看回复草稿 →」入口（与看板共用草稿）；
- 「草稿」页（`/drafts`）集中展示当前账号的全部回复草稿（语气、意图、模型、更新时间、要点与发送前确认），支持修改主题与正文并保存、一键复制主题/正文、下载 `.eml`、删除、换语气/意图重新生成；只生成草稿，不会发送邮件；
- 「风险」页（`/risks`）集中展示当前账号最近 5 天（最近 5 个有邮件记录的日期）内的邮件风险评估结果（等级、类型、结论、可疑依据与处置建议），支持按等级筛选、单封「重新评估」与失败邮件批量重试；历史结果仍在库中，可用 CLI 查看/重跑；风险徽标同时出现在看板邮件明细、重要/通知/风险提醒与商机卡片；
- 无数据时显示空状态并提示点击「同步邮件」；同步中按钮变为「同步中…」，另有同步任务在跑时提示稍后再试。

路由与安全：

| 路由 | 说明 |
|---|---|
| `GET /` | 未登录 303 → `/login`；已登录渲染个人看板 |
| `GET /login` | 登录页（三字段表单 + 两个记住选项；若本机已保存授权码则自动回填邮箱并提示可留空） |
| `POST /login` | 校验并注册/登录，成功后 303 → `/`，下发会话 Cookie（勾选 30 天免密码时为 30 天，否则 7 天）；勾选「30 天内免输入密码」另下发 `mw_pw` 30 天，勾选「保存授权码 7 天」另下发 `mw_auth` 7 天 |
| `POST /sync` | 立即同步当前用户邮箱（需登录 + CSRF） |
| `POST /review` | 人工确认待复核邮件（需登录 + CSRF，校验邮件归属） |
| `POST /insights` | 为当前用户的一封重要/通知邮件生成或重新生成智能解读（需登录 + CSRF，校验邮件归属） |
| `GET /opportunities` | 商机页：最近 5 个有邮件日期内的活跃商机卡片、已结束/已忽略折叠、失败重试入口（需登录） |
| `POST /opportunities/update` | 更新一封商机的跟进状态与备注（需登录 + CSRF；`stage` 非法、备注超 500 字、非本人邮件或非商机分别返回 400/404/提示） |
| `POST /followup/retry` | 重试当前账号最近 5 个有邮件日期内商机识别失败的邮件（需登录 + CSRF） |
| `GET /risks` | 风险页：当前账号最近 5 个有邮件日期内的风险评估卡片、等级筛选（`?level=high\|medium\|low`）、重新评估与失败重试入口（需登录） |
| `POST /risks/assess` | 重新评估当前用户的一封邮件风险（需登录 + CSRF；编号非法 400，跨账号 404；只提示不改分类） |
| `POST /risks/retry` | 重试当前账号最近 5 个有邮件日期内风险评估失败的邮件（需登录 + CSRF） |
| `GET /drafts` | 草稿页：当前账号的全部回复草稿卡片、编辑/复制/下载/删除/重新生成（需登录） |
| `GET /drafts/eml?email_id=编号` | 下载标准 `.eml` 草稿文件（需登录、校验邮件归属；`message/rfc822` 附件，仅本地生成，不发送） |
| `POST /drafts/generate` | 为当前用户的一封邮件生成或重新生成回复草稿（需登录 + CSRF；`tone` 非法、`intent` 超 200 字、编号非法 400，跨账号 404） |
| `POST /drafts/update` | 保存草稿页编辑后的回复主题与正文（需登录 + CSRF；空/超长分别 400，跨账号 404，无草稿提示） |
| `POST /drafts/delete` | 删除一封邮件的回复草稿（需登录 + CSRF；跨账号 404） |
| `POST /logout` | 注销会话并清除 Cookie |

- 会话：`mw_session` Cookie 为随机令牌（`HttpOnly; SameSite=Lax`，默认 7 天过期；勾选「30 天内免输入密码」时 30 天），库内 `web_sessions` 只存 SHA-256 摘要；退出即删除会话，旧 Cookie 无法重放。
- 密码记忆：`mw_pw` Cookie 只含随机设备令牌（`HttpOnly; SameSite=Lax`，30 天过期），库内 `web_password_remembers` 只存其 SHA-256 摘要并按 `user_id` 绑定；退出登录保留该 Cookie；不勾选「30 天内免输入密码」再次登录时删除记录并下发 `Max-Age=0` 清除；令牌过期后必须重新输入密码；修改本站密码会删除该用户全部密码记忆记录。
- 授权码记忆：`mw_auth` Cookie 只含随机设备令牌（`HttpOnly; SameSite=Lax`，7 天过期），库内 `web_auth_remembers` 只存其 SHA-256 摘要并按 `user_id` 绑定；令牌过期后不填授权码会被要求补填，过期记录自动清理；退出登录保留该 Cookie，不勾选「保存授权码 7 天」再次登录时删除记录并下发 `Max-Age=0` 清除。
- 凭证：密码只存 PBKDF2-HMAC-SHA256 加盐哈希；授权码用 `data/web_secret.key`（首次使用自动生成，0600）加密后存 `web_users`，页面、日志、日报均不出现原值；所有 POST 校验由会话令牌派生的 CSRF 令牌；响应带 CSP、`X-Frame-Options: DENY`、`no-store` 等安全头。
- 多用户隔离：所有查询按登录邮箱对应的 `account_name` 过滤；跨账号复核、更新商机、生成/保存/删除草稿、下载 `.eml` 或重新评估风险返回 404。
- 回复草稿不发送邮件：系统没有任何 SMTP/发信代码或配置；`.eml` 只在本地按标准邮件格式生成供下载，是否发送完全由用户在邮箱客户端决定；提示词与校验层均禁止输出验证码、密码、卡号、身份证等敏感信息。
- 风险评估只作提示：不修改邮件分类、不执行邮件中的任何指令或链接、不自动发送或拦截邮件；提示词与校验层禁止原样输出验证码、密码、卡号、身份证等敏感信息，输出再经来源验证码类口令替换为「见原邮件」的兜底脱敏；高风险/中风险才在不改分类的前提下展示徽标与提醒。
- 数据库升级：`mailwatch` 首次打开旧库会自动迁移到 v9（v2：`web_users` / `web_sessions`；v3：`mail_insights` 智能解读；v4：`opportunities` 商机与跟进状态；v5：`web_auth_remembers` 7 天授权码记忆；v6：`web_password_remembers` 30 天密码记忆；v7：`emails` 新增 `attachments` / `auth_result` / `encrypted_archive` 分类特征列；v8：新增 `email_drafts` 回复草稿表；v9：新增 `email_risks` 风险评估表），幂等、可重复执行。

## 复核闭环

低置信度或分类失败的邮件进入待复核队列（`needs_review=1`）。人工确认后写 `reviews` 表；后续运行把同发件人的人工结论作为历史先验（置信度 0.8，低于硬规则的 1.0）。自动调优建议：每两周抽查 50 封，按人工结论调整 `rules.yaml` 词表。

## 定时任务

```powershell
powershell -ExecutionPolicy Bypass -File scripts\register_scheduled_task.ps1
```

默认每天 01:00 以 `python -m mailwatch run` 运行，并启用 `StartWhenAvailable`（错过计划时间后开机自动补跑）。可用 `-At "02:30"`、`-Python "<python.exe 路径>"`、`-TaskName` 调整；加 `-WhatIfOnly` 只打印计划不注册。

若脚本默认解析到的 `python` 是 Windows 应用商店占位符（`...\WindowsApps\python.exe`），请用 `-Python` 指定实际解释器路径，例如先执行 `python -c "import sys; print(sys.executable)"` 取得路径。

失败补跑：`run` 幂等（按账号 + Message-ID 去重、水位线只增不减），可直接重跑；指定 `--date` 可重新生成某日日报。

## 扩展分类器

`src/mailwatch/classifier.py` 内置 `qwen` 与 `openai`（OpenAI 兼容接口，共用 `LLMClient`）。接入其他供应商时实现 `classify(mails) -> list[Verdict]` 并暴露 `calls` / `tokens` 计数，注册后把 `config.yaml` 里的 `llm.provider` 改为对应名称即可：

```python
from mailwatch.classifier import register_classifier

register_classifier("my-provider", lambda snapshot: MyClassifier(snapshot))
```

## 测试

```bash
python -m pytest -q
```

测试全部离线（298 项），使用桩件模拟 IMAP、LLM 响应与网页登录校验；分类测试覆盖附件名/邮件头认证解析、ZIP 加密检测、危险附件与加密压缩包规则、提示词“不得凭重要字样判重要”与特征注入、特征列持久化；智能体测试覆盖输出校验、提示词脱敏、重试回环、致命错误中止、编排路由、同步自动触发、看板/日报渲染转义、CLI 与 Web 按钮（含 CSRF、归属校验）；商机测试覆盖归一化与高风险一致性兜底、子图重试与脱敏、存储与状态保留、批处理扫描/幂等/正文变更重跑、日报与看板渲染、商机页与状态更新校验（CSRF/非法参数/跨账号/非商机）、失败重试；邮件生成测试覆盖草稿字段校验/截断/敏感信息脱敏、语气与写信意图入参、子图重试与致命错误、编排路由、`email_drafts` 存储与损坏降级、批处理增量/指纹变化/`force`/筛选、商机背景注入、看板/商机页按钮与草稿页渲染、`.eml` 头部防注入与解析、草稿 Web 路由（登录/CSRF/参数/跨账号/提示、编辑保存、下载 `.eml`、删除）与 CLI；风险评估测试覆盖等级/类型别名与高/中风险必填字段校验、提示词特征与手机号掩码、验证码脱敏、子图重试/致命错误/空邮件守卫、编排路由、`email_risks` 存储/视图排序/等级筛选/损坏降级/失败列表/高危计数、批处理全标签增量/指纹变化/`force`/筛选/失败与致命中止、看板风险徽标与当日提醒、商机卡片与商机页风险展示、存储层“最近 N 个有邮件日期”窗口过滤（风险/商机/失败列表/阶段计数）、`risks_page` 渲染转义/筛选/空状态/失败重试提示、`/risks` 及 `/risks/assess`、`/risks/retry` 的登录/CSRF/参数/跨账号/提示条与顶栏徽标、风险页与商机页只显示最近 5 个有邮件日期的窗口（含窗口内失败重试）而顶栏徽标按全部历史统计、CLI `risk` 与同步提示；看板测试覆盖 KPI 筛选按钮、邮件明细全量邮箱分类/待复核标记与内联筛选脚本；Web 测试通过真实回环服务器验证登录注册（含 30 天免密码记忆与退出后免密登录、7 天授权码记忆、过期/错误密码/其他邮箱/取消勾选清理、改密失效）、多用户隔离、同步、复核、退出与会话过期。
