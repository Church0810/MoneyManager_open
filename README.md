# MoneyManager · 向钱看

AI 智能记账与财务分析系统。可以手工记账、导入账单，再查看预算和收支趋势。账单和金额由系统按当前用户的数据计算；接入模型后，可用自然语言记账和提问。

## 功能

- **账户与账单**：注册、登录、手工记账、按条件查找和编辑账单；支持 CSV、XLSX 导入。新导入有独立批次，旧批次可在账单列表逐笔处理。
- **AI 记账与问答**：抽取自然语言中的金额、日期和分类，确认后入账；账单问答可查看统计对应的明细。未配置模型密钥时，依赖模型的功能会提示不可用，手工记账、文件导入、预算和统计仍可用。
- **预算与财务分析**：设置月度预算并查看实际使用进度；查看收支趋势、分类构成和月度复盘。历史数据满足覆盖要求时，用最近三个完整自然月预测支出；生成 AI 解读需要主动点击。
- **隐私与移动端**：可在「数据与隐私」导出本人 JSON 或 CSV，也可经二次确认删除本人业务数据，账户保留。移动 Web 支持响应式布局；PWA 离线提供静态提示页，账单响应不会作为离线业务缓存。

## 技术栈

Django 3.1.12、MySQL（PyMySQL）、Pandas / OpenPyXL、OpenAI Python SDK（兼容接口），以及 Bootstrap、原生 JavaScript、ECharts。Python 依赖以 `requirements.txt` 为准。

## 本地启动

1. 创建并激活 Python 虚拟环境，然后安装依赖：

   ```sh
   python -m venv .venv
   # macOS / Linux
   source .venv/bin/activate
   # Windows PowerShell 改用：.venv\Scripts\Activate.ps1
   python -m pip install -r requirements.txt
   ```

2. 在 MySQL 中创建开发库（或使用自己命名的空库），并给开发账号分配权限：

   ```sql
   CREATE DATABASE managedb CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
   ```

3. 复制 `.env.example` 到项目根目录的 `.env`（例如 `cp .env.example .env`，PowerShell 用 `Copy-Item .env.example .env`），填写 `DB_*` 配置。进程环境变量优先于文件；文件支持简单的 `KEY=VALUE`、整行注释和成对引号。
4. 应用迁移并启动本地服务：

   ```sh
   python manage.py migrate
   # 可选：载入应用内置的分类知识
   python manage.py init_knowledge
   python manage.py runserver
   ```

5. 在浏览器打开 `http://127.0.0.1:8000/`，注册自己的本地账号。

## 环境变量

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | 开发占位值 | 正式环境必须替换为独立随机密钥 |
| `DJANGO_DEBUG` | `1` | 正式环境设为 `0` |
| `DJANGO_ALLOWED_HOSTS` | 空 | 正式环境填受信主机名，多个用逗号分隔 |
| `DJANGO_TRUST_PROXY` | 不启用 | 仅在反代能清理或覆盖外来转发头时设为 `1` |
| `DB_NAME`、`DB_USER` | `managedb`、`root` | MySQL 库和账号；正式环境使用专用账号 |
| `DB_PASSWORD` | 空 | MySQL 密码 |
| `DB_HOST`、`DB_PORT` | `localhost`、`3306` | MySQL 地址和端口 |
| `LLM_API_KEY` | 空 | 可选模型密钥 |
| `LLM_BASE_URL` | 百炼 OpenAI 兼容端点 | 按服务商配置 |
| `LLM_MODEL`、`LLM_VISION_MODEL` | `qwen-turbo`、`qwen3-vl-plus` | 文本和视觉模型 ID |
| `LLM_TIMEOUT_SECONDS` | `15` | 调用超时，单位为秒 |
| `PRIVACY_KEY` | 空 | Base64 编码的 32 字节密钥；请安全保管以便解密已有数据 |
| `EMAIL_HOST_USER`、`EMAIL_HOST_PASSWORD` | 空 | 可选 SMTP 用户名和授权码 |

## 测试

使用开发或隔离库配置。Django 测试需要能创建测试库的 MySQL 权限；mock 评测会向当前配置库载入合成评测样本，不需要真实模型密钥。

```sh
python manage.py test
python manage.py run_eval --mode mock
python manage.py makemigrations --check --dry-run
python manage.py migrate --check
```

## 目录

| 目录 | 内容 |
| --- | --- |
| `MoneyManager/`、`core/` | 项目配置、首页、账户和公共界面 |
| `bills/`、`budget/` | 账单、导入、隐私操作和预算 |
| `analytics/` | 收支统计、报表与预测页面 |
| `ai_assistant/`、`smart_suggestions/` | AI 记账、问答、复盘、预测与评测 |
| `notes/` | 小记 |
| `static/`、`fixtures/`、`docs/` | 静态资源、合成测试数据和使用文档 |

## 隐私、安全与许可

发布副本不包含真实账单、数据库备份或运行密钥。真实使用前请配置独立的 `DJANGO_SECRET_KEY` 和 `PRIVACY_KEY`；需要 AI 时再配置 `LLM_API_KEY`，并了解模型服务商如何处理发出的数据。不要提交 `.env`、导出的账单、备份或日志。`runserver` 只用于本地开发；公网部署前需另行核查依赖支持状态、HTTPS 和部署配置。

AI 识别与建议仅供参考，请核对金额与分类，不构成投资建议。项目使用 [MIT License](LICENSE)；第三方资源遵循各自的许可声明。
