# 敏感词与拒答关键词 URL 加载

> **状态**：Collector sidecar（拒绝事件上报、词表审核服务、`collector_url` / `collector_project` / `collector_api_key`）已退役并从本仓删除。本文件保留为纯文本 URL 词表加载的现行说明，不再描述已删除的上报链。

## 现行能力

客户端仍支持两条独立的纯文本 URL 词表：

| 参数 | 用途 | 加载时机 |
|------|------|----------|
| `sensitive_words_url` | 输入侧敏感词预检，命中后可跳过主模型 | 发送前 |
| `refusal_keywords_url` | 输出侧拒答关键词，扩大拒绝检测覆盖面 | 收到响应后 |

两者不得混用同一份输入敏感词表。`refusal_keywords_url` 只应指向拒答关键词表。

## 纯文本格式

URL 返回纯文本：每行一词，`#` 开头为注释，空行忽略。加载由 `_keyword_cache.py` 统一管理：

- 支持 `str`（单 URL）或 `list[str]`（多 URL）
- 同进程多实例共享缓存，后台每 5 分钟刷新
- URL 不可达时保留旧缓存，不影响业务
- `sensitive_words_url` 刷新后通过版本计数器驱动 `SensitiveDetector` 懒重建

## 配置示例

```python
client = LLMClient(
    base_url="https://your-newapi.com/v1",
    api_key="sk-xxx",
    content_fallbacks={"deepseek-*": ["gpt-4.1-mini"]},
    sensitive_words_url="https://cdn.internal/sensitive-words.txt",
    refusal_keywords_url="https://cdn.internal/refusal-keywords.txt",
)
```

手动词库仍可分别通过 `sensitive_detector` / `sensitive_words` 与 `refusal_keywords` 配置。拒答检测与证据字段（`ContentPolicyError.evidence`、`attempt_layers`、`trace`）保持不变。

接入细节见 [integration-guide.md](../guides/integration-guide.md)。
