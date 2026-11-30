# 百分之一小作文生成器：设计文档

> 本文记录旧版本设计，部分模型、搜索、会话与权限描述已过时。当前配置和迁移说明请参阅 [README](../README.md)。

## 1. 项目定位

本项目是一个 AstrBot 插件。用户在 QQ 群聊或私聊中发送关键词后，插件根据指定或随机选择的游戏生成符合 TapTap《百分之一》活动格式的推荐帖。

当前设计目标：

- 游戏名称始终使用用户输入或预设值，不交给模型改写。
- 联网搜索失败时仍可继续生成，外部搜索不是强依赖。
- 管理员、白名单和频率限制均通过 AstrBot 插件配置及 KV 存储实现。
- AI 服务保持 OpenAI 兼容接口，网络访问全部使用异步客户端。

## 2. 运行流程

```text
QQ 消息
  → 关键词匹配
  → 管理员/白名单校验
  → 校验可选经历与游戏名称
  → 用户频率限制
  → 选择或读取游戏名称
  → 按配置调用 AstrBot、搜索 API 或网页搜索
  → 清洗后的素材直接进入写作模型（单次模型调用）
  → 生成推荐帖正文
  → 清理模型误输出的标题和游戏名称
  → 拼装固定模板并发送（QQ 四节点合并转发或普通消息）
```

管理员测试指令直接进入相应服务，不受普通用户白名单及频率限制。

## 3. 模块职责

| 模块 | 职责 |
| --- | --- |
| `main.py` | 插件注册、配置加载、事件处理和整体流程编排 |
| `ai_client.py` | AI 请求、响应解析、截断/拒答识别、重试与总时限、连接复用及资源释放 |
| `model_service.py` | AstrBot Provider 与手动模型的统一调用、输出预算和尝试级回调 |
| `message_delivery.py` | QQ 四节点合并转发、普通消息降级与分段拼回 |
| `cover_image.py` | 按游戏匹配官方封面：预设固定封面或 Steam 官方 Store Search 同名本体，限制来源、跳转、大小与耗时 |
| `stats_store.py` | 请求、搜索、模型尝试与正文计数的本地统计 |
| `search_service.py` | 搜索后端调度、超时、结果提取与合并 |
| `prompt.py` | 经历输入解析、写作风格与提示词组装 |
| `post_process.py` | 清理模型输出并拼装活动说明与最终正文 |
| `rate_limiter.py` | 基于发送者 ID 的窗口计数和每日计数 |
| `whitelist.py` | 旧群/私聊白名单及 UMO 会话精确匹配 |
| `_conf_schema.json` | AstrBot 插件设置菜单的数据结构 |
| `metadata.yaml` | 插件名称、版本、作者和仓库信息 |

## 4. 配置模型

### AI 配置

- `ai_config.base_url`：兼容服务的 API 根地址，末尾斜杠会被移除。
- `ai_config.api_key`：Bearer Token，不写入日志。
- `ai_config.api_format`：`chat_completions` 或 `responses`，默认保持前者以兼容已有配置。
- `ai_config.model`：提交给服务端的模型标识。

### 搜索配置

- `search_config.enabled`：旧搜索开关，关闭时强制关闭所有搜索。
- `search_config.mode_order` / `mode_enabled`：三个搜索组（`astrbot`、`api`、`web`）的全序与勾选子集，运行时按此从上到下尝试；`mode`/`fallback_enabled` 仅保留用于旧配置迁移与兼容展示。
- `search_config.api_provider`、`api_key`、`api_base_url`：独立搜索 API 的配置，目前支持 Tavily。
- `search_config.timeout_ms`：所有后端共享的搜索总时间预算；`per_backend_timeout_ms` 控制单后端上限。
- `search_config.result_count`：每个搜索源采用的结果数，运行时限制为 1–10。
- `search_config.material_max_chars` / `material_max_items` / `material_snippet_chars`：素材直传的总字数（默认 3000）、条数（默认 6）与单条片段（默认 400，按句子截断）。清洗后的标题/来源/链接/片段直接传给生成模型，每次生成只调用一次写作模型。

### 权限及限流配置

- `admin_qqs`：管理员发送者 ID 列表，兼容旧配置；QQ 官方平台可能使用 OpenID。
- `whitelist_mode`：`legacy` 保留旧权限规则，`umo` 使用统一会话白名单。
- `whitelist_umos`：完整 UMO 列表；空列表不限制，非空时精确匹配。
- `whitelist_groups`、`whitelist_privates`：仅在 legacy 模式下分别生效，空列表各自允许全部群聊或私聊。
- `rate_limit.*`：按 AstrBot 返回的发送者 ID 计数的窗口及每日请求上限。
- `article_length_level`：正文长度档位，500 / 1000 / 1500 / 2000，对应 400–600 / 800–1200 / 1200–1800 / 1600–2400 字；无效值回退 1000。
- `show_generation_stats`：已废弃，仅保留旧配置兼容；生成信息固定以七行随帖文发送。

## 5. 外部服务边界

### AI 服务

根据 `ai_config.api_format` 选择调用方式：

| 格式 | 地址 | 主要请求字段 | 正文来源 |
| --- | --- | --- | --- |
| `chat_completions` | `POST {base_url}/chat/completions` | `messages`、`max_tokens` | `choices[0].message.content` |
| `responses` | `POST {base_url}/responses` | `instructions`、`input`、`max_output_tokens` | `output` 中消息项目的 `output_text` 内容 |
| `anthropic_messages` | `POST {base_url}/v1/messages` | `system`、`messages`、`max_tokens` | `content` 中的 `text` 块 |

Responses 请求显式使用 `store: false`，避免无状态的插件生成请求被服务端默认保存。解析器同时兼容部分服务直接返回顶层 `output_text` 的情况。

所有 AI 调用统一转换为：

```text
content
model
duration_ms
token_usage.prompt_tokens
token_usage.completion_tokens
token_usage.total_tokens
```

Responses 的 `input_tokens` 和 `output_tokens` 会分别归一化为 `prompt_tokens` 和 `completion_tokens`，上层流程不直接依赖服务端原始响应结构。

### 搜索服务

搜索策略为三组有序列表（Astrbot与搜索插件、搜索API、网页搜索）：按保存顺序尝试已勾选组，首个有效结果即停止，AstrBot 组内先官方工具再搜索插件；总开关关闭或三组全关时不发起调用。网页组按「首发平台／玩法机制」与「体验评价／剧情」两路查询，并发请求 Bing 和百度，共享同一份总超时与结果数上限；按规范化链接去重，单源失败不阻止另一来源返回结果。AnySearch 分节 Markdown（标题 + `- **URL**:` + 摘要）与 JSON、`[标题](链接)` 形式都可解析。全部来源失败时返回空摘要，正文生成仍可继续。

搜索页 HTML 结构可能变化，因此解析失败必须被视为可恢复故障。

## 6. 数据与生命周期

频率限制数据使用 `rate_limit:<qq_id>` 作为 AstrBot KV 键，保存窗口起点、窗口计数、当天日期和每日计数。

`AIClient` 与搜索后端按需复用 HTTP 客户端。插件卸载时由 `terminate()` 关闭客户端并等待有界的搜索清理；不合作的第三方协程可能无法立即终止。

## 7. 错误处理

- AI 未配置、超时、认证失败、限流和服务端错误转换为用户可理解的提示。
- 搜索异常只记录警告并降级，不向用户暴露堆栈。
- 日志记录模型、服务地址、耗时和 Token，不记录 API Key。
- 模型返回结构异常统一包装为 `AIClientError`。

## 8. 测试与持续集成

测试使用 Python 标准库 `unittest`，不调用真实 AI 或搜索服务。基础测试覆盖：

- Prompt 和最终消息格式；
- 白名单行为；
- 搜索辅助解析及禁用状态；
- 频率限制计数；
- AI 未配置错误。

GitHub Actions 在 Python 3.10 和 3.12 上执行语法检查与单元测试。涉及真实 AstrBot 事件、QQ 适配器或第三方 API 的行为仍需在 AstrBot 测试环境进行集成验证。

## 9. 已知约束

- 网页搜索依赖公开网页结构，不能保证长期稳定。AstrBot 搜索适配依赖内置 Tavily 工具的能力与配置，已使用 4.29.4 工具类验证，其他版本尚未验证。
- UMO 精确标识一个实际会话；群聊启用 unique_session 时，某个群内 UMO 不一定代表整个群。
- 提示词要求模型区分用户提供的经历与公开资料，但不能保证所有模型输出均准确，发布前需要核对。
- KV 计数采用读取后写回方式，不提供跨进程原子性。
- 当前窗口算法为固定窗口计数，并非逐请求淘汰的严格滑动窗口。
- 请求在进入外部调用前计数，因此后续生成失败仍会占用额度。

这些约束应在后续版本中通过独立变更和测试逐项处理。
