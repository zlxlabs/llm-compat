# 敏感词积累系统设计

> **实现状态 (v0.5.0)**：设计文档中提到的 `SensitiveDetector.from_url()` / `reload()` 方案未采用。实际实现使用 `LLMClient(sensitive_words_url=...)` 参数，通过 `_keyword_cache.py` 统一管理 URL 加载 + 300s 轮询 + 版本计数器驱动的懒重建。Collector 新增 `/words.txt` 纯文本端点供消费。

## 概述

通过 Sidecar API 服务（collector）自动收集所有项目的拒绝事件，人工审核后提取敏感词，喂回 SensitiveDetector 实现前置检测闭环。

## 决策记录

| # | 决策 | 选择 | 原因 |
|---|------|------|------|
| D1 | 存储方案 | Sidecar API 服务 | Docker 环境下自然，比共享 volume 更干净 |
| D3 | 词表热重载 | 加入 | 实现简单，新词分钟级生效 |
| D4 | 自动候选词提取 | 延后 | 需分词依赖，先积累数据 |
| D5 | 统计看板 UI | 延后 | 初期 GET /stats JSON 够用 |
| D6 | 上报失败处理 | WARNING 后丢弃，不缓存、不重试 | collector 是尽力而为（best-effort）的旁路遥测，丢失单条上报不属于主路径数据丢失 |
| D7 | 输入摘要 | 含前 200 字 | 无摘要则无法学习 |
| D8 | 上报模式 | Best-effort | 上报失败不改变主路径结果 |

## 系统架构

```
┌──────────────────────────────────────────────────────┐
│                   宿主机 (Docker)                      │
│                                                       │
│  ┌──────────┐  ┌──────────┐       ┌──────────────┐   │
│  │ 项目 A   │  │ 项目 B   │  ...  │ 项目 N       │   │
│  │ LLMClient│  │ LLMClient│       │ LLMClient    │   │
│  └────┬─────┘  └────┬─────┘       └────┬─────────┘   │
│       │              │                  │              │
│       │    Docker Network (内网)         │              │
│       ▼              ▼                  ▼              │
│  ┌─────────────────────────────────────────────┐      │
│  │     llm-compat-collector (FastAPI + SQLite) │      │
│  │                                             │      │
│  │  POST /refusals     ← 拒绝事件上报          │      │
│  │  GET  /words        ← 当前词表              │      │
│  │  GET  /words/hash   ← 变更检测 (ETag)       │      │
│  │  GET  /stats        ← 统计 JSON             │      │
│  │  POST /words        ← 人工添加词             │      │
│  │  DELETE /words/{w}  ← 删除误报词             │      │
│  └─────────────────────────────────────────────┘      │
└───────────────────────────────────────────────────────┘
```

## 数据流

### 闭环：拒绝 → 记录 → 学习 → 预防

```
1. 请求被拒绝（fallback 触发）
   │
   ▼
2. llm-compat 尽力上报：POST /refusals
   │                            │
   │  HTTP 2xx                  │  非 2xx 或请求异常
   ▼                            ▼
3a. collector 写入 SQLite     3b. 客户端打 WARNING 后丢弃，不缓存、不重试
   │
   ▼
4. 人工审核拒绝日志
   POST /words {"word": "xxx"}
   │
   ▼
5. 词表更新 → /words.txt 内容变化
   │
   ▼
6. 各项目后台轮询拉取成功后更新词表及本地版本
   │
   ▼
7. 重建 SensitiveDetector（热重载）
   │
   ▼
8. 下次相同模式 → pre-scan 命中 → 跳过主模型 → 省一次 API 调用
```

### 四条数据路径

```
  INPUT (拒绝事件)
    │
    ├─ HAPPY: collector 可用 → SQLite → 审核 → 词表
    ├─ NIL:   input_preview 为空 → 仍记录元数据
    ├─ ERROR: collector 请求异常 → WARNING 后丢弃，不缓存、不重试
    └─ EDGE:  collector 返回非 2xx → 同 ERROR 路径
```

## Collector 服务设计

### 技术栈

- FastAPI (异步, 轻量)
- SQLite (零运维, 单文件)
- Docker 部署

### 数据模型

```sql
-- 拒绝事件
CREATE TABLE refusals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model TEXT NOT NULL,
    error_type TEXT NOT NULL,       -- "sensitive_words_detected", "content_filter", "refusal_keyword"
    input_preview TEXT DEFAULT '',   -- 前 200 字
    source_project TEXT DEFAULT '',  -- 来源项目标识
    provider TEXT DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 审核后的敏感词
CREATE TABLE words (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    word TEXT NOT NULL UNIQUE,
    source TEXT DEFAULT 'manual',   -- "manual" | "extracted"
    added_at TEXT NOT NULL DEFAULT (datetime('now')),
    -- hit_count: Phase 2 再加 (ALTER TABLE ADD COLUMN)
);

-- 词表版本追踪
-- hash = SHA256(sorted(words).join("\n"))[:16]
CREATE TABLE word_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hash TEXT NOT NULL,
    word_count INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_refusals_created ON refusals(created_at);
CREATE INDEX idx_refusals_model ON refusals(model);
```

### API 规格

```
POST /refusals
  Body: {model, error_type, input_preview?, source_project?, provider?}
  Response: 201 Created
  幂等: 不需要（事件流天然允许重复）

GET /words
  Response: {"words": ["word1", "word2", ...], "hash": "abc123", "count": 42}

GET /words/hash
  Response: {"hash": "abc123"}
  用途: 查询词表 hash（llm-compat 客户端不轮询此端点）

GET /words.txt
  Response: 纯文本，每行一词，供 llm-compat 客户端轮询

POST /words
  Body: {word}
  Response: 201 Created | 409 Conflict (already exists)
  副作用: 更新 word_versions hash

DELETE /words/{word}
  Response: 204 No Content | 404 Not Found
  副作用: 更新 word_versions hash

GET /stats
  Response: {
    total_refusals, refusals_today, refusals_by_model,
    word_count, recent_refusals: [{model, error_type, input_preview, ts}]
  }
```

## llm-compat 库变更

### 新增参数

```python
client = LLMClient(
    base_url="...",
    api_key="...",
    content_fallbacks={"deepseek-*": ["gpt-4.1-mini"]},
    # 新增: collector 集成
    collector_url="http://llm-compat-collector:8000",  # 可选
    collector_project="my-project",                     # 来源标识
    input_preview_length=200,                           # 摘要截取长度
)
```

### 变更的文件

| 文件 | 变更 |
|------|------|
| `_base.py` | 装配可选的 CollectorClient 和 URL 词表 |
| `client.py` | `LLMClient._report_call_refusals` 上报拒绝事件 |
| `_collector.py` | 内部 CollectorClient：上报拒绝事件 |
| `_keyword_cache.py` | 拉取和轮询 URL 词表，维护本地词表版本 |

### CollectorClient 设计

`LLMClient` 等待 `CollectorClient.report_refusal` 发送拒绝事件。`report_refusal` 内的
`try/except` 是旁路隔离边界：非 2xx 或请求异常只记一条 WARNING（状态码或异常类名，不含请求或响应正文），
随后丢弃该条遥测，不写本地缓存、不重试，也不改变主路径结果。

**词表热重载**：URL 首次使用时拉取，随后由 `_keyword_cache.py` 在后台线程轮询。
非 2xx 或请求异常不替换旧词表、不增加版本；首次拉取失败时，URL 词表为空。
成功的空词表仍可清空旧词表。

## Error & Rescue Map

```
路径                          | 失败场景               | 处理                   | 用户影响
------------------------------|------------------------|------------------------|-------------------------
CollectorClient.report_refusal| 请求异常或非 2xx       | WARNING 后丢弃单条上报 | chat 结果不变
词表 URL 轮询                 | 请求异常或非 2xx       | WARNING，保留词表和版本| 继续用旧词表
词表 URL 首次拉取             | 请求异常或非 2xx       | WARNING，URL 词表为空  | 不加载远程词表
Collector POST /refusals     | SQLite 写入失败        | 500 + log              | 客户端打 WARNING 后丢弃上报
```

**关键原则: collector 的任何故障都不影响 llm-compat 的核心 chat 功能。**

## 安全考虑

| 威胁 | 风险 | 缓解 |
|------|------|------|
| input_preview 含敏感内容 | 低 | 私有部署 + Docker 内网 + 可配置截取长度 |
| collector API 无认证 | 低 | 仅 Docker 内网可访问，不暴露公网 |
| SQLite 文件权限 | 低 | Docker volume 标准权限 |
| 词表投毒（恶意加词导致误跳过） | 中 | 人工审核 POST /words，不自动提取 |

## 部署

### docker-compose.yml (collector)

```yaml
services:
  llm-compat-collector:
    build: ./collector
    ports:
      - "127.0.0.1:8234:8000"    # 仅本机访问
    volumes:
      - collector-data:/data
    restart: unless-stopped
    networks:
      - llm-net

volumes:
  collector-data:

networks:
  llm-net:
    external: true               # 各项目共享的 Docker 网络
```

### 各项目 docker-compose 加入同一网络

```yaml
networks:
  llm-net:
    external: true
```

### 环境变量支持

```
LLM_COMPAT_COLLECTOR_URL=http://llm-compat-collector:8000
LLM_COMPAT_COLLECTOR_PROJECT=my-project
```

## 实现分期

### Phase 1: 核心闭环（本次）
- [ ] Collector 服务: POST /refusals, GET /words, GET /words/hash, POST /words, GET /stats
- [ ] llm-compat: CollectorClient 拒绝事件上报
- [x] 上报失败（含非 2xx）打 WARNING 后丢弃，不缓存、不重试
- [ ] 热重载: 轮询 `/words.txt` + 本地版本计数
- [ ] 测试: collector mock + 端到端
- [ ] Docker 部署配置

### Phase 2: 智能化（延后）
- [ ] 自动候选词提取（n-gram 统计 + 人工审核）
- [ ] 置信度评分（命中率追踪）
- [ ] 统计看板 Web UI

### Phase 3: 规模化（远期）
- [ ] 跨机器同步
- [ ] 词表分组（按 provider/场景）
- [ ] API 认证（扩展到多用户场景）

## NOT in scope
- 自动提取算法（延后到 Phase 2，先积累数据）
- 统计看板 UI（延后，GET /stats JSON 足够）
- 跨机器同步（当前所有项目同一台机器）
- New API 代理层集成（不依赖特定代理实现）
- 词表分类/权重（初期扁平列表足够）
