# 智能实验室预约系统

基于 FastAPI + Vue 3 + MySQL 的实验室/设备预约系统，包含角色权限、预约规则与并发控制、审核/取消/过期生命周期、站内信、邮件 outbox、操作记录、知识库管理与混合检索 RAG 问答，以及 LangGraph Agent。

## 技术栈

- 后端：FastAPI、SQLAlchemy 2、Alembic、MySQL 8、pytest
- 前端：Vue 3、Vite、Element Plus、Vitest
- Agent：LangGraph、LangChain OpenAI 兼容接口（按角色动态生成系统提示词，工具权限复核与审计）
- 知识库：Chroma + MySQL 文档/chunk 元数据，纯函数分块、Embedding 客户端、后台索引 Worker、BM25 + 向量混合检索、引用问答、检索调试与离线评测
- 部署：Docker Compose、Nginx

## 目录

```text
backend/    FastAPI 后端、迁移、seed、知识库语料与离线评测、测试
frontend/   Vue 3 前端
compose.yaml
.github/workflows/ci.yml
```

## 本地开发

### 后端

```bash
cd backend
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt
.venv/Scripts/python -m alembic upgrade head
.venv/Scripts/python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000 --no-access-log
```

### 前端

```bash
cd frontend
npm ci
npm run dev -- --host 127.0.0.1 --port 5173
```

Vite 代理 `/api` 和 `/uploads` 到 `http://127.0.0.1:8000`。

### 测试

```bash
cd backend
.venv/Scripts/python -m pytest -q

cd ../frontend
npm test -- --run
npm run build
```

MySQL 并发矩阵需要测试库：

```bash
cd backend
RUN_MYSQL_CONCURRENCY=1 .venv/Scripts/python -m pytest tests/test_reservation_concurrency.py -q
```

## Docker Compose

### 前置条件

- Docker Desktop（Windows 建议启用 WSL2）
- 宿主机 8000、8080、3307 端口可用

### 1. 准备环境变量

```bash
cp backend/.env.docker.example backend/.env.docker
```

编辑 `backend/.env.docker`，填写 JWT、LLM、SMTP 等真实值。该文件不会被提交。

Compose 使用以下变量，可在项目根目录 `.env` 或 shell 中覆盖：

```text
MYSQL_DATABASE=lab_agent
MYSQL_ROOT_PASSWORD=root123456
MYSQL_USER=lab_agent
MYSQL_PASSWORD=lab_agent
MYSQL_PORT=3307
```

生产环境必须替换默认密码。

### 2. 启动

```bash
docker compose up -d --build
docker compose ps
```

地址：

- 前端：http://127.0.0.1:8080
- 后端：http://127.0.0.1:8000
- MySQL：127.0.0.1:3307（容器内 `mysql:3306`）

backend 启动时自动执行 `alembic upgrade head`；MySQL 健康检查通过后才启动后端。

### 3. 初始化演示数据

```bash
docker compose run --rm backend python -m scripts.seed --target main --with-demo-data
```

默认账号密码见 `backend/.env.docker` 的 `SEED_DEFAULT_PASSWORD`；开发默认 `123456`。

测试库初始化：

```bash
docker compose run --rm backend python -m scripts.seed --target test --with-demo-data
```

### 4. 初始化内置知识库（可选）

先配置 `EMBEDDING_*` 环境变量（未配置时可加 `--no-index` 只导入文档记录）：

```bash
docker compose run --rm backend python -m scripts.init_kb_corpus --target main
```

常用参数：`--dry-run` 只扫描并汇报计划；`--no-index` 只导入不调用 embedding；`--rebuild --collection-name <新集合名>` 蓝绿重建。本地开发对应命令为 `.venv/Scripts/python -m scripts.init_kb_corpus --target main`。

### 5. 知识库离线评测（可选）

内置评测数据集位于 `backend/eval/kb_eval_dataset.json`（40 条校园实验室真实场景问题，覆盖全部 21 篇内置语料并包含 8 条无答案题）。确保目标库已导入语料并配置好 `EMBEDDING_*` 后，在本地运行：

```bash
cd backend
.venv/Scripts/python -m scripts.eval_kb --target main --fail-on-threshold
```

常用参数：`--target {test,main}`、`--dataset`、`--top-k`、`--with-llm`、`--output-dir`、`--fail-on-threshold`。默认在 `backend/eval/kb_eval_reports/` 输出 Markdown 与 JSON 双格式报告（报告目录已加入 `.gitignore`，不进版本库）。

### 6. 日志与停止

```bash
docker compose logs -f backend
docker compose logs -f mysql
docker compose down
```

`docker compose down` 不删除 MySQL 数据卷；`docker compose down -v` 会删除数据卷，慎用。

### 7. 数据卷

- `mysql_data`：MySQL 数据
- `backend/data`：知识库和 Chroma 数据
- `backend/uploads`：上传文件
- `backend/logs`：日志（Compose 默认关闭文件日志）

## 迁移与 seed

```bash
cd backend
alembic upgrade head
alembic -x target=test upgrade head
alembic check
alembic -x target=test check
```

当前 head：`cb2a9410a1f5`。

## CI

GitHub Actions 包含：

- 后端依赖安装、MySQL 迁移/seed、全量 pytest、MySQL 并发测试、`alembic check`
- 前端 `npm ci`、Vitest、构建
- 后端/前端 Docker 镜像构建

CI 使用 MySQL service，不连接生产库，不打印密钥。

## 配置说明

主要配置在 `backend/app/config.py` 和 `backend/.env.example`：

- 数据库：`DATABASE_URL`、`TEST_DATABASE_URL`
- JWT：`JWT_SECRET_KEY`、`JWT_EXPIRE_HOURS`
- LLM：`LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_TIMEOUT_SECONDS`
- Embedding：`EMBEDDING_BACKEND`、`EMBEDDING_API_KEY`、`EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_DIM`、`EMBEDDING_BATCH_SIZE`（默认 `8`，百炼 `text-embedding-v4` 单批上限为 `10`）、`EMBEDDING_TIMEOUT_SECONDS`、`EMBEDDING_MAX_RETRIES`
- Chroma：`CHROMA_DB_PATH`、`CHROMA_COLLECTION_NAME`
- 知识库索引 Worker：`KB_INDEX_WORKER_ENABLED`、`KB_INDEX_INTERVAL_SECONDS`、`KB_INDEX_BATCH_SIZE`、`KB_INDEX_MAX_MINUTES`
- 知识库检索：`KB_SEARCH_TOP_K`、`KB_VECTOR_TOP_K`、`KB_BM25_TOP_K`、`KB_RRF_K`、`KB_MAX_CHUNKS_PER_DOCUMENT`、`KB_VECTOR_MIN_SCORE`、`KB_BM25_MIN_SCORE`（默认 `0.35 / 0.0` 适配测试库；接入百炼 `text-embedding-v4` 与内置语料时推荐 `0.60 / 22.0`）
- 知识库评测：`KB_EVAL_DATASET_PATH`、`KB_EVAL_OUTPUT_DIR`
- 邮件：`EMAIL_BACKEND`、`SMTP_*`、`EMAIL_WORKER_*`
- 日志：`LOG_*`

## 已知边界

- Compose 是单机演示/测试基线，不是生产高可用方案。
- 未配置 HTTPS、域名和反向代理证书。
- 未做数据库备份/恢复和告警平台。
- 本地 Ollama/FastEmbed embedding、扫描件 OCR、Cross-Encoder Rerank 精排与中文词级分词尚未接入，当前支持百炼 `text-embedding-v4`（OpenAI 兼容）和测试用 `fake_embedding`。
- AI 对话暂未接入多轮会话持久化、服务端人工确认（HITL）审批流与 Token 用量统计。
- 前端打包存在 >500 kB chunk 提醒，尚未做分包优化。
- 尚未接入完整 E2E 和发布回滚流程。