# zhongchongpro

Word 文档降 AI 率工具（Pro 版）— 上传 .docx 文件，两阶段流程（分析 → 确认 → 处理），智能改写正文降低 AI 检测率。

## 与 docx-reducer 的区别

| Feature | docx-reducer | zhongchongpro |
|---------|-------------|---------------|
| **Workflow** | 单阶段：上传即处理 | 两阶段：先分析，用户确认后再处理 |
| **文档结构检测** | LLM 语义分析 | 本地关键词匹配（更快，零 LLM 调用） |
| **致谢/参考文献检测** | LLM 判断 | 本地正则匹配（致谢、参考文献、附录等） |
| **用户确认** | 无 | 选择起始页码，确认处理范围 |
| **文件持久化** | 仅内存 | 上传文件、输出文件均保存到磁盘 |
| **日志系统** | print | 独立 logging 模块，按日期归档 |
| **实时处理日志** | 无 | 每段改写前后预览可查询 |
| **并发数** | 20 | 30 |
| **多页面** | 单页工具 | 落地页 + 工具页 + 关于页 + 使用指南 |
| **端口** | 8000 | 5254 |

## 工作原理

```
Phase 1: 上传 Word → 分页分析 → 检测致谢/参考文献页 → 返回分析结果
Phase 2: 用户确认起始页 → AI 改写正文段落 → 保留格式和公式 → 下载结果
```

### Phase 1 — 分析

1. 上传 .docx 文件（最大 50MB），保存到 `uploads/` 目录
2. 本地分析：按分页符切分页面，通过关键词匹配查找致谢/参考文献/附录页面
3. 返回分析结果：总页数、检测到的致谢页、每页内容预览

### Phase 2 — 处理

1. 用户选择起始页码（从哪一页开始改写），确认后开始处理
2. 系统自动跳过起始页之前的封面/目录，以及致谢页及之后的内容
3. 对正文段落并发调用 DeepSeek V4 Pro，以"风格拟态专家"模式改写
4. 保留原始格式（字体、字号、颜色、加粗、斜体）和数学公式
5. 生成 `*_降AI率.docx` 保存到 `outputs/` 目录供下载

## 架构

| Layer | Technology |
|-------|-----------|
| **Backend** | FastAPI + Uvicorn (port 5254) |
| **AI Engine** | DeepSeek V4 Pro (OpenAI-compatible API) |
| **Document** | python-docx + lxml |
| **Concurrency** | asyncio + Semaphore (30 parallel) |
| **Logging** | Custom logger with structured per-job logs |
| **Frontend** | Multi-page static site |

## 项目结构

```
zhongchongpro/
├── main.py                  # FastAPI entry: two-phase endpoints + static page routing
├── config.py                # API key, model, concurrency (supports env vars via python-dotenv)
├── requirements.txt         # Python dependencies
├── services/
│   ├── ai_service.py        # LLM integration: style mimicry prompt, paragraph rewriting
│   ├── docx_processor.py    # Phase 1 (analyze) + Phase 2 (process), page detection, format preservation
│   ├── job_manager.py       # Async job state tracking with file_bytes storage and process log
│   └── logger.py            # Structured logging with uploads/outputs directory management
├── static/
│   ├── lingxing.html        # Landing page ("灵醒" branding)
│   ├── index.html           # Main tool UI (upload, analyze, confirm, process, download)
│   ├── about.html           # About page
│   ├── guide.html           # Usage guide
│   └── logo.png             # Logo
├── uploads/                 # Uploaded files (auto-created)
└── outputs/                 # Processed output files (auto-created)
```

## Page Routes

| Path | Content |
|------|---------|
| `/` | Landing page (lingxing.html) |
| `/app` | Main tool interface |
| `/about.html` | About page |
| `/guide.html` | Usage guide |
| `/lingxing` | Alternative landing page URL |

## API Endpoints

### Phase 1

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/upload` | Upload .docx, triggers analysis, returns `job_id` |
| `GET` | `/api/progress/{job_id}` | Poll analysis progress and results |

### Phase 2

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/start/{job_id}` | Start processing with chosen `start_page` |
| `GET` | `/api/progress/{job_id}` | Poll processing progress, includes real-time `process_log` |
| `GET` | `/api/download/{job_id}` | Download rewritten .docx |

## Setup

### Prerequisites

- Python 3.9+
- DeepSeek API key

### Install

```bash
pip install -r requirements.txt
```

### Configure

Via environment variables (recommended) or edit `config.py`:

```bash
export API_KEY="your-deepseek-api-key"
export BASE_URL="https://api.deepseek.com/v1"
export MODEL="deepseek-v4-pro"
```

Default settings in `config.py`:

```python
API_KEY = os.environ.get("API_KEY", "...")
BASE_URL = os.environ.get("BASE_URL", "https://api.deepseek.com/v1")
MODEL = os.environ.get("MODEL", "deepseek-v4-pro")
TEMPERATURE = 0.7
MIN_PARAGRAPH_LENGTH = 20
MAX_CONCURRENCY = 30
```

### Run

```bash
python main.py
# → http://0.0.0.0:5254
```

For production:

```bash
uvicorn main:app --host 0.0.0.0 --port 5254
```

## Document Structure Detection

### Keywords (Chinese)
致谢, 参考文献, 参 考 文 献, 附录, 后记

### Keywords (English)
acknowledgment, acknowledgement, references, appendix

### Detection Logic
- Only matches short text (≤30 characters) that **starts with** a keyword
- Strips whitespace (handles spaced-out formatting like "参 考 文 献")
- This avoids false positives where keywords appear mid-paragraph

## AI Rewriting Strategy

Same comprehensive "Style Mimicry Expert" prompt as docx-reducer:

- **Chinese**: Verb phrase expansion, systematic vocabulary substitution, bracket content integration, sentence structure naturalization
- **English**: Cross-lingual structural reshaping (EN → ZH → optimize structure → mechanical back-translation → EN)
- **Safety**: Technical terms, code, formulas, proper nouns are preserved; core logic unchanged

## Feature Details

- **Two-phase user control**: Users see document analysis before committing to processing — can choose exactly which pages to rewrite
- **Format preservation**: Font, size, bold, italic, underline, color, superscript/subscript all restored
- **Formula handling**: OMML math equations are placeholder-replaced during LLM calls and reinserted into output
- **Real-time process log**: Each paragraph's original vs rewritten preview is logged and queryable via API
- **File persistence**: All uploads and outputs saved to disk with timestamps for traceability
- **Per-job structured logging**: Each job has its own log entries with job_id prefix
- **Page-aware processing**: Explicit page breaks, section breaks, soft page breaks, and page-break-before attributes all detected
- **Concurrent with retry**: 30 concurrent LLM calls with exponential backoff (max 3 retries per paragraph)
- **Thinking tag removal**: Automatically strips `<think>` tags from DeepSeek model outputs
