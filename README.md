# 智能实验室预约系统

基于 FastAPI + Vue 3 + MySQL 的实验室/设备预约系统，包含角色权限、预约规则与并发控制、审核/取消/过期生命周期、站内信、邮件 outbox、操作记录和 LangGraph Agent。

## 技术栈

- 后端：FastAPI、SQLAlchemy 2、Alembic、MySQL 8、pytest
- 前端：Vue 3、Vite、Element Plus、Vitest
- Agent：LangGraph、LangChain OpenAI 兼容接口
- 知识库：Chroma + MySQL 文档/chunk 元数据，纯函数分块、Embedding 客户端与后台索引 Worker（M6-U0–U2 已完成）
- 部署：Docker Compose、Nginx

## 目录

```text
backend/    FastAPI 后端、迁移、seed、测试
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

### 5. 日志与停止

```bash
docker compose logs -f backend
docker compose logs -f mysql
docker compose down
```

`docker compose down` 不删除 MySQL 数据卷；`docker compose down -v` 会删除数据卷，慎用。

### 6. 数据卷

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
- LLM：`LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`
- Embedding：`EMBEDDING_BACKEND`、`EMBEDDING_API_KEY`、`EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_DIM`、`EMBEDDING_BATCH_SIZE`（默认 `8`，百炼 `text-embedding-v4` 单批上限为 `10`）、`EMBEDDING_TIMEOUT_SECONDS`、`EMBEDDING_MAX_RETRIES`
- Chroma：`CHROMA_DB_PATH`、`CHROMA_COLLECTION_NAME`
- 知识库索引 Worker：`KB_INDEX_WORKER_ENABLED`、`KB_INDEX_INTERVAL_SECONDS`、`KB_INDEX_BATCH_SIZE`、`KB_INDEX_MAX_MINUTES`
- 邮件：`EMAIL_BACKEND`、`SMTP_*`、`EMAIL_WORKER_*`
- 日志：`LOG_*`

## 已知边界

- Compose 是单机演示/测试基线，不是生产高可用方案。
- 未配置 HTTPS、域名和反向代理证书。
- 未做数据库备份/恢复和告警平台。
- 知识库已完成 M6-U0–U2（文档治理、分块、Embedding、Chroma 索引、后台 Worker、内置语料初始化）；混合检索与引用（U3）、问答与 Agent 接入（U4）仍在推进中，Agent 的 `search_lab_docs` 目前仍走旧 `kb_service` 演示链路，将在 U4 替换。
- 本地 Ollama/FastEmbed embedding 尚未实现，当前支持百炼 `text-embedding-v4`（OpenAI 兼容）和测试用 `fake_embedding`。
- 前端打包存在 >500 kB chunk 提醒，分包优化留到 M10。
- 完整 E2E 和发布回滚在 M10 后续单元。