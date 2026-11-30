# Web AI → OpenCode 零依赖本地 API 桥接器（适配与调试手册）

本项目是一个**单文件、零第三方依赖**的本地桥接工具，利用 **Node.js (>=22)** 内置模块 + **Windows 自带 Edge / Chrome (CDP)**，把任意网页版 AI 对话窗口伪装成标准 OpenAI 兼容接口（`/v1/chat/completions`、`/v1/models`），直接接入 **OpenCode** 实现完整的读/写/改文件、执行命令等 AI 编程能力。

---

## 一、内网迁移清单

带去内网只需要复制 **2 个核心文件**（加上本说明文档共 3 个），**无需 `npm install`，无需外网**：

| 文件 | 作用 |
| --- | --- |
| `deepseek-proxy.mjs` | 核心代理脚本（HTTP 服务 + CDP 浏览器控制 + SSE 流捕获 + 工具调用协议转换） |
| `opencode.json` | OpenCode 配置文件，放到项目根目录或 `%USERPROFILE%\.config\opencode\opencode.json` |
| `README.md` | 本适配与调试手册 |

**内网环境要求**：
- Node.js **v22 及以上**（内置全局 `fetch` 与 `WebSocket`，用 `node -v` 确认）
- Microsoft Edge（Win11 自带）或 Google Chrome

---

## 二、工作原理（改代码前先看懂这 4 段链路）

```text
┌──────────┐   OpenAI HTTP/SSE    ┌────────────────────┐     CDP (WebSocket)     ┌───────────────────┐
│ OpenCode │ ───────────────────► │ deepseek-proxy.mjs │ ──────────────────────► │  Edge / Chrome    │
│          │ ◄─────────────────── │  127.0.0.1:8765    │ ◄────────────────────── │  目标 AI 网页     │
└──────────┘  text + tool_calls   └────────────────────┘  三层响应捕获(见下)     └───────────────────┘
```

1. **请求转换**：OpenCode 发来标准 OpenAI 请求（含 `messages` 与 `tools` 定义），`buildPromptFromOpenAI()` 将工具定义和历史消息打包成纯文本提示词。
2. **模拟输入**：通过 CDP 把提示词填进网页输入框并触发发送（全程复用浏览器自身登录态、Cookie 与安全校验，不改动任何请求头）。
3. **三层响应捕获（按优先级自动回退）**：
   - **L1 实时 JS Hook**：页面启动阶段注入 `PAGE_OBSERVER_SCRIPT`，只读克隆 `window.fetch` / `XMLHttpRequest` 的 SSE 响应流，实现**逐字流式输出**。
   - **L2 CDP 原生网络捕获**：监听 `Network.responseReceived` + `Network.loadingFinished`，结束后通过 `Network.getResponseBody` 读取 **100% 原始未转义 SSE 响应体**（防止 JS 提前缓存 `fetch` 导致漏抓）。
   - **L3 DOM 兜底**：如果网页走 WebSocket 等非 HTTP 传输，兜底轮询最新回复节点的 `innerText`（注意：DOM 渲染可能会吞掉 Markdown 里的 `__name__` 下划线或折叠换行，**优先保证 L1/L2 生效**）。
4. **工具调用解析**：`createToolStreamSplitter()` 和 `extractToolCalls()` 将模型输出的 `<tool_call>` 或 DeepSeek 原生 `<｜DSML｜...>` 块还原为标准 OpenAI `tool_calls`，并由 `alignToolArgs()` 自动对齐常见参数名差异（如 `path` → `filePath`）。

---

## 三、快速启动与环境变量

```powershell
# 正常启动
node deepseek-proxy.mjs

# 开启详细调试日志（适配新网站时必开）
$env:DEBUG="1"; node deepseek-proxy.mjs
```

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PORT` | `8765` | 本地 OpenAI API 监听端口（修改后需同步修改 `opencode.json` 的 `baseURL`） |
| `CDP_PORT` | `9222` | 浏览器远程调试端口（同时运行多个代理实例时必须错开） |
| `BROWSER_PATH` | 自动查找 Edge/Chrome | 内网浏览器装在非标准目录时手动指定 `.exe` 绝对路径 |
| `DEBUG` | `0` | 设为 `1` 打印每条原始 SSE 行、CDP 事件和工具解析日志 |

> **多开提示**：如果想同时桥接两个不同的内网 AI 网页，复制一份 `.mjs` 脚本，修改其中的 `PORT`、`CDP_PORT` 以及 `PROFILE_DIR`（第 28 行），即可互不干扰地并行运行。

---

## 四、如何适配其他 AI 网页（6 步实操指南）

假设你要把脚本改成适配公司内网的某个 AI 网页（例如 Open WebUI、Dify、FastGPT、通义、豆包、Kimi 或公司自研 Chat 页面），按以下 **6 步** 逐项修改 `deepseek-proxy.mjs` 即可：

### 第 1 步：修改目标网址与“新建对话”逻辑

找到以下位置并替换：
- **第 27 行 `DEEPSEEK_URL`**：改成你的内网 AI 网页地址，例如 `'https://ai.company.local/'`。
- **第 28 行 `PROFILE_DIR`**：建议改个新目录名（如 `'intranet-ai-proxy-profile'`），避免和其他网站的 Cookie 混用。
- **第 312 行 `ensureConnected()`**：把 `t.url.includes('chat.deepseek.com')` 改成你的域名关键字（如 `t.url.includes('ai.company.local')`）。
- **第 418 行 `prepareNewChat()`**：
  - OpenCode 每次请求都是无状态的全量上下文，因此代理默认会切回新对话。
  - 如果目标网站的新对话 URL 规则不同（比如带 `/c/xxx` 或 `/chat/xxx`），修改第 421 行的判断条件：
    ```js
    // 只要当前 URL 还在某个历史会话里，就跳回首页开新对话
    if (!String(currentUrl).startsWith(DEEPSEEK_URL) || String(currentUrl).includes('/c/')) {
      await cdp.send('Page.navigate', { url: DEEPSEEK_URL });
      await sleep(1200);
    }
    ```
  - 如果目标网站是单页应用（跳回首页会丢失状态，必须点“新对话”按钮），可以直接把 `Page.navigate` 换成点击“新对话”按钮的 `cdp.eval(...)`。
  - 如果你的内网页面有自定义登录路径（如 `/sso`、`/oauth`），把第 432 行的 `sign_in` / `login` 判断一并加上。

---

### 第 2 步：适配输入框与发送按钮（最常见差异点）

打开目标 AI 网页，按 **F12 → Elements（元素）**，右键点输入框选「检查」，确认它属于哪种类型：

#### 情况 A：标准 `<textarea>`（DeepSeek、Open WebUI、Dify、大部分 React/Vue 页面）
当前代码（**第 473 行 `submitPrompt()`**）已直接支持！如果页面上有多个 `<textarea>`，把 `document.querySelector('textarea')` 改成更精确的选择器即可（如 `textarea[placeholder*="输入"]`）。

#### 情况 B：`contenteditable="true"` 富文本编辑器（如 ChatGPT、Kimi、豆包、ProseMirror/Slate 编辑器）
将 `submitPrompt()` 中填值那段替换为：
```js
const el = document.querySelector('[contenteditable="true"]');
if (!el) return { ok: false, reason: 'no editor' };
el.focus();
// 清空并用 execCommand 插入文本，能触发绝大多数富文本框架的状态同步
document.execCommand('selectAll', false, null);
document.execCommand('insertText', false, text);
el.dispatchEvent(new InputEvent('input', { bubbles: true, data: text, inputType: 'insertText' }));
```
如果按回车（`Enter`）无法发送（例如网站要求 `Ctrl+Enter` 或必须点发送按钮）：
- 在 F12 里找到发送按钮的 `class`、`aria-label` 或 `data-testid`，直接替换第 493~501 行的按钮查找逻辑，例如：
  ```js
  const sendBtn = document.querySelector('button[data-testid="send-button"]');
  if (sendBtn && !sendBtn.disabled) sendBtn.click();
  ```

---

### 第 3 步：定位目标网站的流式接口 URL

1. 在目标 AI 网页按 **F12 → Network（网络）**，点选 **Fetch/XHR** 过滤器。
2. 在网页里随便发一句“你好”。
3. 观察新出现的请求，找到 **Type 为 `eventsource` / `fetch`** 且 **Response Headers 中 `Content-Type` 包含 `text/event-stream`**（或响应持续增长）的那条请求，记下它的 URL 路径片段（例如 `/api/chat/completions`、`/v1/chat-messages`、`/api/v2/conversation`）。
4. 修改代码中的 **两处 URL 匹配**：
   - **第 198 行 `shouldObserve(url, ct)`**（L1 JS Hook）
   - **第 361 行 `Network.responseReceived`**（L2 CDP 原生网络监听）

   把里面的 `/chat/completion` 换成你抓到的路径关键词（注意去掉 `url.includes('deepseek')` 改成你的内网域名关键字）。

---

### 第 4 步：适配 SSE 数据格式（核心！）

在 F12 → Network 里点开刚才抓到的流式请求，切到 **EventStream** 或 **Response** 标签页，看一眼单条 `data: {...}` 的 JSON 长什么样，然后修改 **第 675 行 `createDeepSeekSSEParser(onDelta)`**。

以下是 4 种最常见的内网 AI 网页流式格式对照：

#### 1) 标准 OpenAI 格式（Open WebUI、OneAPI、vLLM、FastGPT 等）
```text
data: {"choices":[{"delta":{"content":"你好","reasoning_content":"思考..."}}]}
data: [DONE]
```
> **无需修改！** 当前 `createDeepSeekSSEParser` 第 689 行已经原生支持。

#### 2) Dify 格式
```text
data: {"event": "message", "answer": "你好"}
data: {"event": "message_end"}
```
在 `processPatch(obj)` 开头加上：
```js
if (obj.event === 'message' && typeof obj.answer === 'string') {
  emit('content', obj.answer);
  return false;
}
if (obj.event === 'message_end') return true;
```

#### 3) 通用自定义字段格式（如 `{ "text": "..." }`、`{ "data": { "content": "..." }, "finished": true }`）
在 `processPatch(obj)` 里按你抓到的 JSON 结构提取增量文本：
```js
if (typeof obj.text === 'string') {
  emit('content', obj.text);
  return false;
}
if (obj.finished === true) return true;
```

#### 4) 坑点提醒：增量（Delta）vs 全量（Cumulative）
有些自研网页每次 SSE 推的不是“新增的 2 个字”，而是“从头到尾的完整文本”：
- 第 1 条：`{"text": "你"}`
- 第 2 条：`{"text": "你好"}`
- 第 3 条：`{"text": "你好啊"}`

如果直接 `emit('content', obj.text)`，OpenCode 会收到 `你你好你好啊`！
**解法**：在 `createDeepSeekSSEParser` 里加一个 `let prevText = '';`：
```js
if (typeof obj.text === 'string' && obj.text.length > prevText.length) {
  const delta = obj.text.slice(prevText.length);
  prevText = obj.text;
  emit('content', delta);
}
```

> **如果目标网站不是 SSE，而是普通 JSON 一次性返回**（如 `{"reply": "..."}`）：
> 在 `feedLine()` 里去掉 `if (!line.startsWith('data:')) return false;` 的限制，直接 `JSON.parse(line)` 后取 `obj.reply` 并 `return true` 即可。

---

### 第 5 步：适配模型切换与“停止生成”按钮（可选）

- **深度思考 / 模型下拉框**：在 **第 448 行 `prepareNewChat()`** 中，如果目标网页不需要自动点按钮切换模式，可以直接注释掉第 448~470 行的切换代码（自己在网页里选好模型即可）。
- **停止生成按钮**：在 **第 506 行 `stopGeneration()`** 中，把按钮文本/属性匹配改成目标网页的停止按钮选择器，这样在 OpenCode 里按 `Ctrl+C` / `Esc` 取消请求时，网页也会同步停止输出。
- **修改对外暴露的模型名**：同步修改 `deepseek-proxy.mjs` 第 33 行 `MODELS` 数组和 `opencode.json` 中的 `models` 键名。

---

### 第 6 步：适配 DOM 兜底选择器（保险丝）

在 **第 570 行** 和 **第 584 行**，把 `.ds-markdown, [class*="markdown"]` 改成目标网页中“AI 回复气泡”的 CSS 选择器（在 F12 Elements 里查看 AI 回复块的外层 `class`）。

---

## 五、内网调试手册（脱离 OpenCode 独立排错）

出问题时，**不要直接在 OpenCode 里盲猜**，按下面 3 步快速定位是哪一段断了：

### 1. 检查代理与浏览器连接状态
```powershell
# 检查代理健康状态（connected 应为 true）
Invoke-RestMethod http://127.0.0.1:8765/health

# 检查 Edge CDP 调试端口是否存活（应列出当前所有标签页）
Invoke-RestMethod http://127.0.0.1:9222/json/list | Select-Object type, title, url
```

### 2. 开启 DEBUG 日志 + 用 curl 单独测接口
终端 1 启动代理：
```powershell
$env:DEBUG="1"; node deepseek-proxy.mjs
```

终端 2 发送最小测试请求（Win11 自带 `curl.exe`）：
```powershell
# 测试 1：最简非流式对话
curl.exe -s http://127.0.0.1:8765/v1/chat/completions `
  -H "Content-Type: application/json" `
  -d '{\"model\":\"deepseek-chat\",\"stream\":false,\"messages\":[{\"role\":\"user\",\"content\":\"只回复OK两个字\"}]}'

# 测试 2：流式对话（观察是否逐字打印 data: {...}）
curl.exe -N http://127.0.0.1:8765/v1/chat/completions `
  -H "Content-Type: application/json" `
  -d '{\"model\":\"deepseek-chat\",\"stream\":true,\"messages\":[{\"role\":\"user\",\"content\":\"数到5\"}]}'

# 测试 3：模拟 OpenCode 工具调用（检查是否返回 tool_calls 和 finish_reason: tool_calls）
curl.exe -s http://127.0.0.1:8765/v1/chat/completions `
  -H "Content-Type: application/json" `
  -d '{\"model\":\"deepseek-chat\",\"stream\":false,\"messages\":[{\"role\":\"user\",\"content\":\"读取 a.txt\"}],\"tools\":[{\"type\":\"function\",\"function\":{\"name\":\"read\",\"description\":\"Read file\",\"parameters\":{\"type\":\"object\",\"properties\":{\"filePath\":{\"type\":\"string\"}},\"required\":[\"filePath\"]}}}]}'
```

### 3. 常见故障速查表

| 现象 | 原因 | 排查与解法 |
| --- | --- | --- |
| OpenCode 报 `Model unavailable: xxx/yyy` | `opencode.json` 字段不符合官方 Schema 被整份拒绝 | 检查 `models.*` 下必须用 `"tool_call": true`（**不能**写 `"tools": true`）；改完后**完全重启** OpenCode。 |
| 浏览器自己回复了，但 OpenCode 30 秒超时 | L1 JS Hook 和 L2 CDP Network 的 URL 匹配规则没命中目标接口 | 打开 `DEBUG=1` 看是否有 `SSE started` 或 `CDP Network completion started`。没有就按**第四章第 3 步**在 F12 确认真实接口路径。 |
| 代理收到了响应，但写出来的代码没有换行、`__name__` 变成 `name` | L1/L2 都没命中，退化到了 L3 DOM 兜底模式 | 同上，修正 `shouldObserve` 和 `Network.responseReceived` 的 URL 匹配，让原始 SSE 捕获生效即可彻底解决。 |
| OpenCode 把工具调用当纯文本打印出来，没有真正读写文件 | 模型输出了新的工具调用标签格式（如 Qwen 的 `<tool_call>` 变体、GLM 的 `<|observation|>`、或 Markdown 代码块） | 看终端原始文本长什么样，在 `extractToolCalls()`（第 943 行）和 `createToolStreamSplitter()`（第 1000 行）补充对应的正则即可。 |
| OpenCode 报工具参数校验失败（如缺少 `filePath`） | 模型猜错了参数名（如把 `filePath` 写成了 `path`） | 在 `alignToolArgs()`（第 873 行）的 `aliasGroups` 数组里补充对应的参数别名映射。 |
| 提示词填进输入框了，但网页没有点击发送 | 网页使用了 `contenteditable` 编辑器或禁用回车发送 | 按**第四章第 2 步**改用 `execCommand('insertText')` 或直接指定发送按钮选择器。 |
| 内网网站用自签名 HTTPS 证书，Edge 拦在“连接不是私密连接” | 内网证书未受信任 | 在 `ensureBrowserRunning()`（第 82 行）的浏览器启动参数里加上 `'--ignore-certificate-errors'`。 |
| `等待浏览器调试端口 9222 超时` | 端口被占用，或安全软件拦截了无参数启动 | 换一个 `CDP_PORT`（如 `$env:CDP_PORT="9223"`），或确认 `PROFILE_DIR` 有写入权限。 |
| 长对话变慢或报上下文超限 | OpenCode 历史消息太长，超过网页输入框单次字数上限 | 在 OpenCode 中执行 `/compact` 压缩上下文，或开一个新会话。 |

---

## 六、关键代码位置索引（方便离线速查）

| 行号（约） | 函数 / 常量 | 职责 |
| --- | --- | --- |
| L27 | `DEEPSEEK_URL` / `PROFILE_DIR` | 目标 AI 网页地址与独立浏览器配置目录 |
| L33 | `MODELS` | `/v1/models` 返回的模型列表 |
| L185 | `PAGE_OBSERVER_SCRIPT` | L1 注入脚本：`fetch` + `XHR` 被动流监听 |
| L358 | `Network.responseReceived` 等 | L2 CDP 原生网络响应捕获 |
| L418 | `prepareNewChat()` | 跳转新对话、检测登录页、切换深度思考按钮 |
| L473 | `submitPrompt()` | 向输入框填文本并触发发送 |
| L506 | `stopGeneration()` | 取消请求时点击网页停止按钮 |
| L525 | `streamCompletion()` | 调度 L1/L2/L3 捕获、超时与中止控制 |
| L675 | `createDeepSeekSSEParser()` | 将目标网页 SSE 行解析为 `{ reasoning, content }` |
| L803 | `buildPromptFromOpenAI()` | 将 OpenAI `messages` + `tools` 组装成网页提示词 |
| L873 | `alignToolArgs()` | 自动修正模型输出的工具参数别名 |
| L905 | `parseDsmlBlock()` | 解析 DeepSeek 原生 DSML 工具调用标签 |
| L943 | `extractToolCalls()` | 非流式模式下提取所有工具调用 |
| L1000 | `createToolStreamSplitter()` | 流式模式下实时分离普通文本与工具调用块 |
