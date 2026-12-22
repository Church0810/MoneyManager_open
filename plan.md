# plan.md — AI 智能记账助手技术方案（SDD 第二阶段产物）

|项|内容|
|-|-|
|上游规格|AI智能记账助手PRD需求文档_V3.0_SDD.md（唯一需求事实源）|
|下游产物|任务清单（每任务挂接 AC 编号）|
|代码基线|MoneyManager（本仓库），Django 3.1.12 + MySQL(managedb) + openai SDK|
|变更原则|任何与规格冲突的实现，先改规格再改代码；禁止代码先行偏离规格|

## 1. 现有代码事实（已核对，开发直接依赖）

|事实|位置|对方案的影响|
|-|-|-|
|Django 3.1.12，Python 按现有 .venv|requirements.txt|不升级 Django；JSONField 可用；不使用 3.2+ 特性|
|USE_TZ=False，TIME_ZONE=Asia/Shanghai|MoneyManager/settings.py|全部时间处理用本地 naive datetime；相对时间换算用 django.utils.timezone.localdate()|
|MySQL managedb，utf8mb4|settings.py DATABASES|migration 直接执行；全文检索用 LIKE/别名匹配即可（数据量小）|
|openai SDK 已安装，通义千问 OpenAI 兼容模式已打通|smart_suggestions/services/api_integrator.py|复用调用方式，抽象为统一接口层|
|API Key 硬编码在 api_integrator.py 源码中|同上|安全缺陷，T-02 迁移到环境变量（本任务必做）|
|BillRecord：三类收支、category 存 code、data_hash 去重、is_deleted 软删除|bills/models.py|扩展字段走 migration，不改已有字段语义|
|auto_categorize 关键词规则|bills/models.py|作为分类快路径保留，冲突检测在其外层实现|
|Budget.actual_amount / get_status_display 未过滤 is_deleted|budget/models.py|Q-7 缺陷，T-05 修复|
|Conversation/Suggestion/SuggestionFeedback 会话框架|smart_suggestions/models.py|问答会话复用，扩展溯源字段|
|导入已支持微信/支付宝（record_type=import）|bills 应用|在其上补计数、回滚、分类钩子|
|numpy/pandas 已在依赖中|requirements.txt|向量余弦相似度用 numpy，不新增向量数据库|

## 2. 架构决策

### 2.1 新增 app：ai_assistant

新建独立 app `ai_assistant` 承载本期全部 AI 能力，避免污染存量 app：

```
ai_assistant/
├── models.py            # KnowledgeDoc / FeedbackSample / QaEvalSample
├── services/
│   ├── llm_client.py    # 统一 LLM 接口层（provider 可替换）
│   ├── extractor.py     # FR-04 一句话记账抽取管道
│   ├── intent.py        # FR-06 意图识别（LLM 输出结构化指令）
│   ├── query_tools.py   # FR-06 白名单查询工具注册表
│   ├── rag.py           # FR-09 知识检索（别名/关键词 + 可选向量）
│   ├── classifier.py    # FR-05 规则快路径 + LLM 兜底（P1）
│   └── review.py        # FR-08 月度复盘计算（P1）
├── prompts/             # Prompt 模板（抽取/意图/回答组织/分类），与代码分层
├── views.py             # API 端点（见 §4）
├── urls.py              # 挂载 /ai/
├── management/commands/
│   ├── init_knowledge.py  # 知识库初始化（类目定义/别名/口径）
│   └── run_eval.py        # 评测执行器（输出通过率报告）
└── tests/               # 按 AC 编号组织：test_ac_03_05.py 等
```

存量改动范围（最小化）：
- bills：migration 扩展 3 字段 + record_type 增加 ai 选项；导入视图补计数/回滚/分类钩子；
- budget：修复软删除过滤（Q-7）；预警展示接入现有模板；
- smart_suggestions：Suggestion 扩展 related_bill_ids/query_snapshot，SuggestionFeedback 扩展 failure_reason；investment 类型停用；
- analytics：统计口径审计（排除 neutral 与 is_deleted）；
- MoneyManager/settings.py：注册 ai_assistant、LLM 环境变量配置；urls.py 挂载 /ai/。

### 2.2 LLM 接口层（llm_client.py）

- 配置走环境变量（D-6）：settings.py 经 os.environ 读取并暴露 `LLM_API_KEY`（无默认值）/ `LLM_BASE_URL`（默认 dashscope 兼容地址）/ `LLM_MODEL` / `LLM_TIMEOUT_SECONDS`（默认 15）；api_integrator 与 llm_client 统一读 django settings，源码零密钥。
- 统一方法：`chat_json(prompt, schema)`（强制 JSON 输出 + 后端 schema 校验，非法 JSON 按 API 异常处理，对应 EC-09）与 `chat_text(prompt)`。
- 超时采用端到端 deadline（D-5）：单次用户动作墙钟预算 15s（monotonic 计时），SDK 自动重试关闭（max_retries=0）；首次调用 timeout=15s；非法 JSON/schema 失败仅当剩余预算 ≥ 3s 时重试一次且重试 timeout=剩余预算，否则立即失败；失败/超时抛统一 `LLMUnavailable`，上层转为"稍后重试"提示，绝不落库（FR-04.7）。
- 双模型对比（P1）：provider 参数化，评测时切换记录准确率与成本。
- api_integrator.py 的硬编码密钥删除，改读同一配置（T-02）。

### 2.3 一句话记账管道（FR-04）

```
用户输入 → LLM 抽取 JSON{amount, category_name, relative_time, note, bill_type, confidence}
→ 后端校验：金额 Decimal 化校验；relative_time 由后端换算（localdate 基准，模型不输出绝对日期）
→ category_name 经知识库别名映射 → 校验 code ∈ 当前用户对应类型分类表
→ 缺失字段生成追问；中性语义优先推荐 neutral
→ 确认卡片（含推荐依据）暂存 session/缓存，不落 bills
→ 确认接口幂等（client_token 去重，EC-10）→ 写入 record_type='ai'
→ 有修改则写 FeedbackSample
```

### 2.4 账单问答管道（FR-06）

- 意图识别：LLM 输出 `{intent, params}`，intent ∈ 白名单枚举（8 类，含拒答类）。
- 查询工具注册表 `query_tools.py`，每个工具 = 参数校验函数 + ORM 聚合实现 + 结果快照：

|工具|参数|返回|
|-|-|-|
|sum_by_category|period, category_code|{total, bill_ids}|
|income_expense_summary|period|{income, expense, balance, bill_ids}|
|category_compare|category_code, period_a, period_b|{a, b, diff, bill_ids}|
|trend|months, bill_type|{series, bill_ids}|
|budget_check|period|{items:[{category, budget, actual, diff, usage}]}|
|savings_progress|goal_id|{target, current, pct, forecast}|

- 硬约束：period 由后端解析（"上月/这周"→起止日期）；category_code/指标白名单校验；所有 ORM 查询强制 `user=request.user, is_deleted=False`，收支类排除 neutral；Django ORM 天然参数化，禁止 raw SQL 拼接。
- 回答生成：后端把 `{查询结果 + RAG 规则上下文}` 交给 LLM 组织语言；回答中的数值字段由后端直接注入模板，模型只写解释文字（R-3 机制化落实）。
- 溯源：Suggestion.related_bill_ids + query_snapshot 落库；空结果/越权/编造/投资 → 护栏分支不进查询。

### 2.5 RAG 检索（FR-09）

- KnowledgeDoc 存 MySQL；初始化脚本从三套分类表 + 关键词组生成"类目定义/别名/口径说明"文档。
- 两级检索：① code/别名精确匹配；② 关键词重叠打分召回 top-k。
- 向量召回（可选增强，不引入新中间件）：embedding 经 API 生成存 JSON 字段，numpy 余弦排序；文档量 < 100 时性能足够。
- 文档更新 → 重算该片 embedding/索引标记 → 召回即时生效；变更留版本记录。

### 2.6 统计口径统一（R-7）

新增公共查询模块 `bills/selectors.py`：
- `visible_bills(user)` = filter(user, is_deleted=False)
- `expense_qs(user)` / `income_qs(user)` = visible + bill_type 过滤
所有报表、预算计算属性、问答工具、复盘一律走 selectors，禁止各自手写 filter（防止口径再漂移）。Budget 两处计算改用 selectors（Q-7 修复）。

## 3. Migration 计划（按序执行）

|序号|app|内容|
|-|-|-|
|M0|bills|D-4/C-9：ExpenseCategory / IncomeCategory / NeutralCategory 的 code max_length 20→50；保留 user+code 唯一约束；存量修复属于 T-04|
|M1|bills|BillRecord 新增 ai_category_confirmed(Bool, default=False)、ai_confidence(Decimal 3,2 null)、need_review(Bool, default=False)；record_type choices 增加 ('ai','AI记账')|
|M2|smart_suggestions|Suggestion 新增 related_bill_ids(JSON, default=list)、query_snapshot(JSON, default=dict)；SuggestionFeedback 新增 failure_reason(CharField, blank)|
|M3|ai_assistant|新建 KnowledgeDoc / FeedbackSample / QaEvalSample（字段按规格 §8.6~8.8）；D-7/C-11：KnowledgeDoc 仅明列字段，版本/向量/隔离结构与 AC-08.4 门禁留待 T-06；FeedbackSample.bill 可空 FK + SET_NULL|
|T-06 / C-12|ai_assistant|D-8 方向内：KnowledgeDoc.user 可空 FK、embedding JSON、content_hash；KnowledgeDocVersion 保存 doc_id、snapshot、content_hash、created_at。先备份后迁移，版本测试通过后 AC-08.4 标通过（待验收复核 C-12）|

要求：每个 migration 可回滚；M1/M2 不改动既有字段；执行前备份 managedb（mysqldump）。

## 4. API 契约（新增，均要求登录 + CSRF）

|端点|方法|请求|响应要点|
|-|-|-|---|
|/ai/extract/|POST|{text}|{card_id, fields{amount, category_code, category_name, trade_time, note, bill_type, confidence}, reason, missing_fields[], followup}|
|/ai/confirm/|POST|{card_id, client_token, modifications{}}|{bill_id}；幂等：同 token 重复请求返回同一 bill_id|
|/ai/cancel/|POST|{card_id}|{ok}|
|/ai/ask/|POST|{question, conversation_id?}|{answer_text, facts{...后端数值}, related_bill_ids[], query_snapshot, conversation_id}|
|/ai/feedback/|POST|{suggestion_id, feedback_type, comment}|{ok}（P1 归因标注）|
|/ai/review/|GET|?month=YYYY-MM|复盘数据 + 小结（P1）|

错误约定：LLM 不可用 → 503 {code:"LLM_UNAVAILABLE", message:"稍后重试"}；校验失败 → 422 {field_errors}；越权 → 403/404 且响应不含他人数据。

## 5. 测试与评测策略

- 单元测试按 AC 命名：`test_ac_03_05_neutral_repayment`，一条 AC 至少一个用例，边界场景（EC-01~12）各有对应用例；LLM 调用在单测中 mock（固定 JSON 返回），评测集跑真实 API。
- 金额一致性断言一律代码比对（回答数值 vs ORM 聚合），禁止人工目测（SC-05）。
- `run_eval` 命令：读取 QaEvalSample → 逐条执行 → 自动判定事实/意图/口径/拒答 → 输出 Markdown 报告（通过率、失败归因分布、与上次对比）。
- 降级回归：settings 置 LLM 不可用，跑 US-02 全套（NFR-08）。
- 安全用例：注入型类目名、跨用户 ID 遍历、Prompt 含密保字段检查（NFR-05/06/07）。

## 6. 风险与对策

|风险|对策|
|-|-|
|Django 3.1 已 EOL，部分新库不兼容|不新增重依赖；向量检索用 numpy 自实现|
|USE_TZ=False，跨时区/夏令时不涉及|统一 localdate/naive datetime，测试固定日期基准|
|通义千问 JSON 输出不稳定|chat_json 带 schema 校验 + 一次重试，仍失败按 EC-09 处理|
|密钥泄露（现状硬编码）|T-02 立即迁移环境变量；文档与提交记录中不出现密钥明文|
|口径漂移复发|selectors 统一收口 + 口径回归用例进评测集|
