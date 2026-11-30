# OpenAPI JSON 转 Word 接口文档工具

一个基于 Python + PyQt5 的桌面小工具，用于读取 OpenAPI JSON（如 Postman / Apifox 等导出的 OpenAPI 3.x 规范文件），支持按文件夹/标签层级浏览接口详情，并一键导出为排版规范的 Word（`.docx`）接口文档。

## 文件说明

- `openapi_to_word.py`：PyQt5 图形界面主程序，支持解析 OpenAPI JSON、预览请求/响应结构与示例，以及勾选导出 `.docx` 文档。
- `server.py`：本地测试用 HTTP 后端服务（默认监听 `127.0.0.1:8000`，仅依赖标准库），提供 `GET /health` 及 4 个 `POST` 接口（`/api/login`、`/api/users`、`/api/echo`、`/api/calculate`）。
- `openapi.json`：示例 OpenAPI 规范文件。
- `New Collection.docx`：导出的 Word 接口文档示例。

## 环境依赖

- Python 3.8+
- `python-docx`
- `PyQt5`

安装依赖：

```bash
pip install python-docx PyQt5
```

## 使用方法

1. 启动图形界面工具：

```bash
python openapi_to_word.py
```

2. 在界面中打开或拖入 OpenAPI JSON 文件（如 `openapi.json`），勾选需要导出的接口，点击导出并选择保存路径即可生成 `.docx` 文档。

3. 如需本地联调测试后端接口，可运行：

```bash
python server.py
```
