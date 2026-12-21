# mcp-server-dhu-jw (DHULessonMCP)

基于 **FastMCP** 将东华大学教务管理系统（`jwgl.dhu.edu.cn`）选课 OpenAPI 3.0 规范封装为 **MCP (Model Context Protocol) 服务器**，内置本地 Cookie 接收服务与配套 Chrome 扩展，**无需在环境变量中手动配置 Cookie**。

## 快速安装 MCP

请把如下内容发给你的 Agent：

```text
"请帮我安装 https://github.com/AkinaHaruka/mcp-server-dhu-jw.git 这个MCP"
```

## 安装 Chrome 浏览器扩展（自动同步 Cookie）

1. 从 [GitHub Releases](https://github.com/AkinaHaruka/mcp-server-dhu-jw/releases) 下载最新的 `dhu-lesson-mcp-chrome-extension-*.zip` 并解压（或直接使用仓库内的 `chrome-extension/` 目录）
2. 打开 Chrome 地址栏进入 `chrome://extensions/`
3. 打开右上角 **开发者模式**
4. 点击 **加载已解压的扩展程序**，选择解压后的扩展目录
5. 在 Chrome 中正常登录东华大学教务系统 `https://jwgl.dhu.edu.cn/dhu/`
6. 扩展会自动将 `JSESSIONID` 与节点标识 `newjwgl` 推送到本地 MCP 服务器（`http://127.0.0.1:18765/cookie`），也可随时点击扩展图标手动 **立即同步 Cookie**

> 安全说明：本地接收服务仅监听 `127.0.0.1`，默认拒绝来自普通网页（`http://` / `https://`）的跨站请求，仅放行浏览器扩展来源；如需进一步加固，可在环境变量和扩展弹窗中同时配置 `DHU_COOKIE_SYNC_TOKEN`。

## 暴露的 MCP 能力

### Resource（供 Agent 检查 Cookie 就绪状态）

- `dhu://cookie/status` — 返回当前 Cookie 是否就绪（`ready`、`status`、`source`、`has_jsessionid`、`has_node_cookie`、`cookie_names`、`updated_at`、`message`），**不暴露 Cookie 原文**。

### Tools（8 个 OpenAPI 工具 + 1 个通用重试工具）

由 [openapi/openapi.yaml](openapi/openapi.yaml) 自动生成：

1. `get_student_info` — 获取当前登录学生姓名与学号（`studBasis.basisNo`）
2. `get_selected_courses` — 查询已选/已录取课程、学分统计与选课配置
3. `get_training_plan_courses` — 查询培养方案课程（含 `courseCode`）、分类学分与修读成绩
4. `list_category_courses` — 按课程小类（`smallSort`）查询选修/选择性必修类可选课程
5. `list_course_classes` — 按 `courseCode` 查询课程详情与可选教学班/教师（自动补全 DataTables 默认参数，返回 `cttId`）
6. `check_course_conflict` — 按 `cttId` 进行选课冲突检测
7. `select_course` — 按 `cttId`、`needMaterial` 提交选课
8. `drop_course` — 按 `courseCode`、`classNo`、`cancelType` 退选课程

通用辅助工具：

9. `retry_tool` — 通用超时重试调用工具（接受 `tool_name`、`arguments`、`max_retries`、`retry_interval`，工具不存在时抛出异常，遇超时按间隔重试直至成功或达到最大次数）

---

## 开发者 / Agent 安装与配置参考

### 方式一：免克隆 `uvx` 一键接入（推荐）

无需 `git clone` 和手动创建虚拟环境，MCP 客户端直接配置 `uvx` 即可运行（使用浏览器扩展同步 Cookie 时，**无需配置 `JSESSION` 环境变量**）：

```json
{
  "mcpServers": {
    "dhu-lesson": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/AkinaHaruka/mcp-server-dhu-jw.git",
        "dhu-lesson-mcp"
      ],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### 方式二：本地源码开发接入

```bash
git clone https://github.com/AkinaHaruka/mcp-server-dhu-jw.git
cd mcp-server-dhu-jw
uv sync
```

```json
{
  "mcpServers": {
    "dhu-lesson": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/mcp-server-dhu-jw",
        "run",
        "dhu-lesson-mcp"
      ],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### 3. 可选环境变量

| 环境变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `JSESSION` | 否 | - | 兜底用：如不使用浏览器扩展，可手动传入完整 Cookie（如 `JSESSIONID=xxx; newjwgl=newjwgl_03`） |
| `DHU_ENABLE_COOKIE_SERVER` | 否 | `true` | 是否启动本地 Cookie 接收服务供浏览器扩展推送 |
| `DHU_COOKIE_SERVER_PORT` | 否 | `18765` | 本地接收服务端口（固定绑定 `127.0.0.1`） |
| `DHU_COOKIE_SYNC_TOKEN` | 否 | 空 | 可选同步密钥，设置后扩展需在弹窗中填写一致的 Token |
| `DHU_COOKIE_CACHE_PATH` | 否 | `~/.dhu-lesson-mcp/cookie.json` | Cookie 持久化缓存路径（重开 MCP 自动恢复；设为空禁用） |
| `DHU_BASE_URL` | 否 | `https://jwgl.dhu.edu.cn/dhu` | 教务系统接口基础 URL |
| `DHU_HTTP_TIMEOUT` | 否 | `10` | 单次 HTTP 请求最大等待/超时时间（秒） |
| `DHU_HTTP_MAX_RETRIES` | 否 | `2` | 超时、网络异常或 `502`/`503`/`504` 时的最大重试次数（设为 `0` 禁用重试） |
| `DHU_HTTP_RETRY_BACKOFF` | 否 | `0.5` | 重试指数退避基准时间（秒，按 `backoff * 2^attempt` 递增） |
| `DHU_TRUST_ENV` | 否 | `false` | 是否继承系统代理（默认直连教务系统避免代理超时） |
| `DHU_COMPACT_RESPONSE` | 否 | `true` | 是否按白名单精简响应字段并剔除空值以节省上下文（设为 `false` 返回原始全量字段） |
| `MCP_TRANSPORT` | 否 | `stdio` | 传输方式：`stdio`、`http` / `streamable-http`、`sse` |

### 4. 项目结构

```text
mcp-server-dhu-jw/
├── .github/workflows/
│   ├── ci.yml                   # GitHub Actions CI（push/PR 到 main 自动校验与构建）
│   └── release.yml              # 打 v* tag 自动构建 wheel 与 Chrome 扩展 zip 并发布 Release
├── chrome-extension/            # Chrome MV3 扩展：自动读取 jwgl.dhu.edu.cn Cookie 并推送到 MCP
├── openapi/                     # 拆分后的 OpenAPI 3.0.3 规范文件
│   ├── openapi.yaml             # 入口文档
│   ├── paths/                   # 8 个教务与选课接口定义
│   └── components/              # 公共请求头与数据模型
├── prompts/
│   └── agent_instructions.md    # 提供给 Agent 的独立提示词文件
├── src/dhu_lesson_mcp/
│   ├── cookie_bridge.py         # Cookie 存储、持久化缓存与本地接收服务（127.0.0.1:18765）
│   ├── http_client.py           # HTTP 客户端（Cookie 注入、表单规范化、超时重传与过期检测）
│   ├── openapi_loader.py        # 多文件 OpenAPI $ref 自动解析与打包器
│   ├── response_filter.py       # 按端点白名单精简响应字段（节省 LLM 上下文）
│   └── server.py                # FastMCP 服务器组装（OpenAPI 工具、Resource 与 retry_tool）
├── tests/
│   └── test_server.py           # 单元测试（OpenAPI 解析、Cookie 同步桥、Resource、8 工具请求）
├── .env.example                 # 可选环境变量示例
└── pyproject.toml               # uv 项目与依赖配置
```

### 5. 运行测试

```bash
uv run pytest -v
```

## 鸣谢

- 本项目的 OpenAPI 规范整理、FastMCP 封装、Chrome 扩展与 CI 配置由 **Gemini 4 Neon** 协助完成。
- 感谢 [FastMCP](https://github.com/jlowin/fastmcp) 与 [uv](https://github.com/astral-sh/uv) 提供的开发工具支持。
