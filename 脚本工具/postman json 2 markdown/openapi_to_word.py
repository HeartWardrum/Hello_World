#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenAPI JSON 转 Word 接口文档工具（PyQt5 现代简洁 UI，支持文件夹层级）
依赖: python-docx, PyQt5
"""

import json
import os
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

from docx import Document
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor

from PyQt5.QtCore import QRegExp, QSize, Qt
from PyQt5.QtGui import (
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QSyntaxHighlighter,
    QTextCharFormat,
)
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

HTTP_METHODS = ("get", "post", "put", "delete", "patch", "head", "options")

METHOD_COLORS = {
    "GET": ("#059669", "#ECFDF5"),
    "POST": ("#D97706", "#FFFBEB"),
    "PUT": ("#2563EB", "#EFF6FF"),
    "DELETE": ("#DC2626", "#FEF2F2"),
    "PATCH": ("#7C3AED", "#F5F3FF"),
    "HEAD": ("#475569", "#F1F5F9"),
    "OPTIONS": ("#475569", "#F1F5F9"),
}


# =============================================================================
# OpenAPI 解析逻辑
# =============================================================================

def resolve_ref(spec: Dict[str, Any], obj: Any, depth: int = 0) -> Any:
    """递归解析 OpenAPI 中的 $ref 引用。"""
    if depth > 10 or not isinstance(obj, dict):
        return obj
    if "$ref" in obj and isinstance(obj["$ref"], str):
        ref_path = obj["$ref"]
        if ref_path.startswith("#/"):
            parts = ref_path[2:].split("/")
            target: Any = spec
            for part in parts:
                part = part.replace("~1", "/").replace("~0", "~")
                if isinstance(target, dict) and part in target:
                    target = target[part]
                else:
                    return obj
            return resolve_ref(spec, target, depth + 1)
    return obj


def synthesize_example_from_schema(
    spec: Dict[str, Any], schema: Any, depth: int = 0
) -> Any:
    """当缺少 example 时，根据 schema 生成一份示例数据。"""
    if depth > 6 or not isinstance(schema, dict):
        return None
    schema = resolve_ref(spec, schema, depth)
    if not isinstance(schema, dict):
        return None

    if "example" in schema:
        return schema["example"]
    if "default" in schema:
        return schema["default"]
    if "enum" in schema and isinstance(schema["enum"], list) and schema["enum"]:
        return schema["enum"][0]

    for combiner in ("allOf", "oneOf", "anyOf"):
        if combiner in schema and isinstance(schema[combiner], list):
            if combiner == "allOf":
                merged: Dict[str, Any] = {}
                for sub in schema[combiner]:
                    val = synthesize_example_from_schema(spec, sub, depth + 1)
                    if isinstance(val, dict):
                        merged.update(val)
                return merged
            elif schema[combiner]:
                return synthesize_example_from_schema(spec, schema[combiner][0], depth + 1)

    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        schema_type = next((t for t in schema_type if t != "null"), schema_type[0] if schema_type else None)

    if schema_type == "object" or "properties" in schema:
        props = schema.get("properties", {})
        result: Dict[str, Any] = {}
        if isinstance(props, dict):
            for k, v in props.items():
                result[k] = synthesize_example_from_schema(spec, v, depth + 1)
        return result
    if schema_type == "array":
        items = schema.get("items", {})
        item_val = synthesize_example_from_schema(spec, items, depth + 1)
        return [item_val] if item_val is not None else []
    if schema_type == "integer":
        return 0
    if schema_type == "number":
        return 0.0
    if schema_type == "boolean":
        return True
    if schema_type == "string":
        fmt = schema.get("format", "")
        if fmt == "date-time":
            return "2026-01-01T00:00:00Z"
        if fmt == "date":
            return "2026-01-01"
        return ""
    return None


def _value_type_name(val: Any) -> str:
    """根据示例值推断类型名称。"""
    if isinstance(val, bool):
        return "boolean"
    if isinstance(val, int):
        return "integer"
    if isinstance(val, float):
        return "number"
    if isinstance(val, str):
        return "string"
    if isinstance(val, list):
        if val:
            return f"array<{_value_type_name(val[0])}>"
        return "array"
    if isinstance(val, dict):
        return "object"
    return "any"


def extract_fields_from_schema(
    spec: Dict[str, Any],
    schema: Any,
    example: Any = None,
    prefix: str = "",
    depth: int = 0,
) -> List[Dict[str, str]]:
    """从 schema（配合 example）递归提取扁平字段列表，用于生成参数/响应描述表。"""
    rows: List[Dict[str, str]] = []
    if depth > 8:
        return rows

    schema = resolve_ref(spec, schema, depth) if isinstance(schema, dict) else None

    if isinstance(schema, dict):
        if "allOf" in schema and isinstance(schema["allOf"], list):
            for sub in schema["allOf"]:
                rows.extend(extract_fields_from_schema(spec, sub, example, prefix, depth + 1))
            return rows

        schema_type = schema.get("type")
        if isinstance(schema_type, list):
            schema_type = next((t for t in schema_type if t != "null"), "any")

        props = schema.get("properties")
        if isinstance(props, dict) and props:
            required_set = set(schema.get("required", []) or [])
            example_dict = example if isinstance(example, dict) else {}
            for prop_name, prop_schema_raw in props.items():
                prop_schema = resolve_ref(spec, prop_schema_raw, depth + 1)
                if not isinstance(prop_schema, dict):
                    prop_schema = {}

                full_name = f"{prefix}.{prop_name}" if prefix else prop_name
                p_type = prop_schema.get("type", "")
                if isinstance(p_type, list):
                    p_type = "/".join(p_type)
                if p_type == "array":
                    items_schema = resolve_ref(spec, prop_schema.get("items", {}), depth + 1)
                    item_type = items_schema.get("type", "") if isinstance(items_schema, dict) else ""
                    if item_type:
                        p_type = f"array<{item_type}>"
                elif not p_type and "properties" in prop_schema:
                    p_type = "object"

                ex_val = example_dict.get(prop_name, prop_schema.get("example"))
                if not p_type and ex_val is not None:
                    p_type = _value_type_name(ex_val)

                rows.append({
                    "name": full_name,
                    "type": p_type or "any",
                    "required": "是" if prop_name in required_set else "否",
                    "description": str(prop_schema.get("description") or ""),
                })

                if prop_schema.get("properties"):
                    rows.extend(
                        extract_fields_from_schema(spec, prop_schema, ex_val, full_name, depth + 1)
                    )
                elif prop_schema.get("type") == "array":
                    items_schema = resolve_ref(spec, prop_schema.get("items", {}), depth + 1)
                    if isinstance(items_schema, dict) and items_schema.get("properties"):
                        first_item = ex_val[0] if isinstance(ex_val, list) and ex_val else None
                        rows.extend(
                            extract_fields_from_schema(
                                spec, items_schema, first_item, f"{full_name}[]", depth + 1
                            )
                        )
            return rows

        if schema_type == "array":
            items_schema = resolve_ref(spec, schema.get("items", {}), depth + 1)
            first_item = example[0] if isinstance(example, list) and example else None
            if isinstance(items_schema, dict) and items_schema.get("properties"):
                rows.extend(
                    extract_fields_from_schema(
                        spec, items_schema, first_item, f"{prefix}[]" if prefix else "[]", depth + 1
                    )
                )
                return rows

    if isinstance(example, dict):
        for k, v in example.items():
            full_name = f"{prefix}.{k}" if prefix else k
            rows.append({
                "name": full_name,
                "type": _value_type_name(v),
                "required": "",
                "description": "",
            })
            if isinstance(v, dict):
                rows.extend(extract_fields_from_schema(spec, None, v, full_name, depth + 1))
            elif isinstance(v, list) and v and isinstance(v[0], dict):
                rows.extend(extract_fields_from_schema(spec, None, v[0], f"{full_name}[]", depth + 1))

    return rows


def _extract_media_content(
    spec: Dict[str, Any], content: Any
) -> Tuple[str, Optional[Dict[str, Any]], Any]:
    """从 requestBody/response 的 content 中提取 (media_type, schema, example)。"""
    if not isinstance(content, dict) or not content:
        return "", None, None

    media_type = ""
    media = None
    if "application/json" in content:
        media_type = "application/json"
        media = content["application/json"]
    if media is None:
        for k, v in content.items():
            if "json" in k.lower():
                media_type = k
                media = v
                break
    if media is None:
        for k, v in content.items():
            if "html" in k.lower():
                media_type = k
                media = v
                break
    if media is None:
        media_type, media = next(iter(content.items()))

    if not isinstance(media, dict):
        return media_type, None, None

    schema = resolve_ref(spec, media.get("schema"))
    example = None
    if "example" in media:
        example = media["example"]
    elif "examples" in media and isinstance(media["examples"], dict) and media["examples"]:
        first_ex = next(iter(media["examples"].values()))
        first_ex = resolve_ref(spec, first_ex)
        if isinstance(first_ex, dict) and "value" in first_ex:
            example = first_ex["value"]
        else:
            example = first_ex

    if example is None and schema is not None:
        example = synthesize_example_from_schema(spec, schema)

    return media_type, (schema if isinstance(schema, dict) else None), example


def _pick_primary_response(responses: Any) -> Tuple[str, Dict[str, Any]]:
    """选择主响应（优先 200 -> 201 -> 2xx -> default -> 第一个）。"""
    if not isinstance(responses, dict) or not responses:
        return "", {}
    for code in ("200", "201", "204"):
        if code in responses and isinstance(responses[code], dict):
            return code, responses[code]
    for code, resp in responses.items():
        if str(code).startswith("2") and isinstance(resp, dict):
            return str(code), resp
    if "default" in responses and isinstance(responses["default"], dict):
        return "default", responses["default"]
    first_code, first_resp = next(iter(responses.items()))
    return str(first_code), first_resp if isinstance(first_resp, dict) else {}


def _parse_folder_path(tags: Any) -> List[str]:
    """将 OpenAPI tags 解析为文件夹层级路径（支持多级 tags 或 'a/b' 斜杠分隔）。"""
    if not isinstance(tags, list) or not tags:
        return []
    parts: List[str] = []
    for tag in tags:
        text = str(tag or "").strip()
        if not text:
            continue
        for seg in re.split(r"[/\\]+", text):
            seg = seg.strip()
            if seg:
                parts.append(seg)
    return parts


def parse_openapi(file_path: str) -> Dict[str, Any]:
    """解析 OpenAPI JSON 文件，返回文档元信息与接口列表。"""
    with open(file_path, "r", encoding="utf-8") as f:
        spec = json.load(f)

    info = spec.get("info", {}) if isinstance(spec.get("info"), dict) else {}
    doc_title = str(info.get("title") or "接口文档").strip()
    doc_version = str(info.get("version") or "").strip()

    servers = spec.get("servers", [])
    base_url = ""
    if isinstance(servers, list) and servers and isinstance(servers[0], dict):
        base_url = str(servers[0].get("url") or "").rstrip("/")

    endpoints: List[Dict[str, Any]] = []
    paths = spec.get("paths", {})
    if isinstance(paths, dict):
        for path, path_item in paths.items():
            if not isinstance(path_item, dict):
                continue
            path_params = path_item.get("parameters", [])
            if not isinstance(path_params, list):
                path_params = []

            for method in HTTP_METHODS:
                operation = path_item.get(method)
                if not isinstance(operation, dict):
                    continue

                summary = str(
                    operation.get("summary")
                    or operation.get("operationId")
                    or f"{method.upper()} {path}"
                ).strip()
                folder_path = _parse_folder_path(operation.get("tags"))
                tag_str = " / ".join(folder_path) if folder_path else ""

                op_params = operation.get("parameters", [])
                all_params = list(path_params) + (list(op_params) if isinstance(op_params, list) else [])

                req_fields: List[Dict[str, str]] = []
                param_example_obj: Dict[str, Any] = {}
                for p_raw in all_params:
                    p = resolve_ref(spec, p_raw)
                    if not isinstance(p, dict):
                        continue
                    p_name = str(p.get("name") or "")
                    if not p_name:
                        continue
                    p_in = str(p.get("in") or "")
                    p_schema = resolve_ref(spec, p.get("schema", {}))
                    p_type = p_schema.get("type", "string") if isinstance(p_schema, dict) else "string"
                    p_ex = p.get("example")
                    if p_ex is None and isinstance(p_schema, dict):
                        p_ex = synthesize_example_from_schema(spec, p_schema)
                    if p_in in ("query", "path"):
                        param_example_obj[p_name] = p_ex
                    req_fields.append({
                        "name": f"{p_name} ({p_in})" if p_in else p_name,
                        "type": str(p_type),
                        "required": "是" if p.get("required") else "否",
                        "description": str(p.get("description") or ""),
                    })

                req_body = resolve_ref(spec, operation.get("requestBody"))
                req_content_type, req_schema, req_example = "", None, None
                if isinstance(req_body, dict):
                    req_content_type, req_schema, req_example = _extract_media_content(
                        spec, req_body.get("content")
                    )
                    body_fields = extract_fields_from_schema(spec, req_schema, req_example)
                    req_fields.extend(body_fields)

                if req_example is None and param_example_obj:
                    req_example = param_example_obj

                resp_code, resp_obj = _pick_primary_response(operation.get("responses"))
                resp_obj = resolve_ref(spec, resp_obj)
                resp_content_type, resp_schema, resp_example = "", None, None
                if isinstance(resp_obj, dict):
                    resp_content_type, resp_schema, resp_example = _extract_media_content(
                        spec, resp_obj.get("content")
                    )
                resp_fields = extract_fields_from_schema(spec, resp_schema, resp_example)

                endpoints.append({
                    "id": f"{method.upper()} {path}",
                    "folder_path": folder_path,
                    "tag": tag_str,
                    "method": method.upper(),
                    "path": path,
                    "base_url": base_url,
                    "name": summary,
                    "description": str(operation.get("description") or "").strip(),
                    "request_content_type": req_content_type,
                    "request_example": req_example,
                    "request_fields": req_fields,
                    "response_code": resp_code,
                    "response_content_type": resp_content_type,
                    "response_example": resp_example,
                    "response_fields": resp_fields,
                })

    return {
        "title": doc_title,
        "version": doc_version,
        "base_url": base_url,
        "endpoints": endpoints,
    }


def build_folder_tree(endpoints: List[Dict[str, Any]]) -> Dict[str, Any]:
    """将接口列表构建为保序的文件夹树结构。"""
    root: Dict[str, Any] = {"folders": {}, "endpoints": []}
    for ep in endpoints:
        node = root
        for folder_name in ep.get("folder_path", []):
            if folder_name not in node["folders"]:
                node["folders"][folder_name] = {"folders": {}, "endpoints": []}
            node = node["folders"][folder_name]
        node["endpoints"].append(ep)
    return root


_HTML_HINT_RE = re.compile(r"<\s*(?:!doctype\s+html|html|head|body|div|table|p|h[1-6]|ul|ol|script|style)\b", re.IGNORECASE)
_HTML_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


def is_html_payload(data: Any, content_type: str = "") -> bool:
    """判断数据是否为 HTML 内容。"""
    if isinstance(data, str) and data.strip():
        if "html" in (content_type or "").lower():
            return True
        return bool(_HTML_HINT_RE.search(data))
    return "html" in (content_type or "").lower()


def format_html_text(html_str: str) -> str:
    """对压缩或单行 HTML 做轻量缩进美化，保留原始标签与文本。"""
    text = html_str.strip()
    if not text:
        return ""
    if "\n" in text and len(text.splitlines()) >= 3:
        return text

    tokens = re.split(r"(<[^>]+>)", text)
    lines: List[str] = []
    indent = 0
    for tok in tokens:
        part = tok.strip()
        if not part:
            continue
        if part.startswith("</"):
            indent = max(indent - 1, 0)
            lines.append("  " * indent + part)
        elif part.startswith("<") and not part.startswith("<!") and not part.startswith("<?"):
            tag_m = re.match(r"<\s*([a-zA-Z0-9:-]+)", part)
            tag_name = tag_m.group(1).lower() if tag_m else ""
            lines.append("  " * indent + part)
            if not part.endswith("/>") and tag_name not in _HTML_VOID_TAGS:
                indent += 1
        else:
            lines.append("  " * indent + part)
    return "\n".join(lines)


def format_payload_text(data: Any, content_type: str = "") -> str:
    """根据内容类型格式化 JSON、HTML 或纯文本。"""
    if data is None:
        return "" if is_html_payload(data, content_type) else "{}"
    if isinstance(data, str):
        stripped = data.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                return json.dumps(parsed, ensure_ascii=False, indent=2)
            except Exception:
                pass
        if is_html_payload(data, content_type):
            return format_html_text(data)
        return data
    return json.dumps(data, ensure_ascii=False, indent=2)


def format_json_text(data: Any) -> str:
    """兼容旧接口：格式化 JSON/载荷文本。"""
    return format_payload_text(data)


# =============================================================================
# Word 文档导出逻辑
# =============================================================================

def _set_run_font(
    run,
    font_name: str = "微软雅黑",
    size_pt: Optional[float] = None,
    bold: Optional[bool] = None,
    color: Optional[RGBColor] = None,
) -> None:
    """设置中英文字体、字号、加粗和颜色。"""
    run.font.name = font_name
    r_pr = run._element.get_or_add_rPr()
    r_fonts = r_pr.find(qn("w:rFonts"))
    if r_fonts is None:
        r_fonts = OxmlElement("w:rFonts")
        r_pr.insert(0, r_fonts)
    r_fonts.set(qn("w:eastAsia"), font_name)
    r_fonts.set(qn("w:ascii"), font_name)
    r_fonts.set(qn("w:hAnsi"), font_name)
    if size_pt is not None:
        run.font.size = Pt(size_pt)
    if bold is not None:
        run.bold = bold
    if color is not None:
        run.font.color.rgb = color


def _set_cell_shading(cell, fill_hex: str) -> None:
    """设置单元格背景色。"""
    shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex}"/>')
    cell._tc.get_or_add_tcPr().append(shading)


def _set_cell_margins(cell, top: int = 80, bottom: int = 80, left: int = 120, right: int = 120) -> None:
    """设置单元格内边距（单位 dxa，20 dxa = 1pt）。"""
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = OxmlElement("w:tcMar")
    for side, val in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tc_mar.append(node)
    tc_pr.append(tc_mar)


def _set_table_borders(table, color: str = "D0D7DE", sz: str = "4") -> None:
    """为表格设置简洁细边框。"""
    tbl_pr = table._tbl.tblPr
    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        f'  <w:top w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'  <w:left w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'  <w:bottom w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'  <w:right w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'  <w:insideH w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'  <w:insideV w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f"</w:tblBorders>"
    )
    tbl_pr.append(borders)


def _add_section_label(doc: Document, text: str) -> None:
    """添加小节标题（如：请求地址、入参、入参描述、响应、响应描述）。"""
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(8)
    p.paragraph_format.space_after = Pt(3)
    p.paragraph_format.keep_with_next = True
    run = p.add_run(text)
    _set_run_font(run, "微软雅黑", size_pt=10.5, bold=True, color=RGBColor(0x1F, 0x3A, 0x60))


def _add_json_block(doc: Document, json_text: str) -> None:
    """用带底色的单格表格呈现格式化 JSON 代码块。"""
    tbl = doc.add_table(rows=1, cols=1)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    _set_table_borders(tbl, color="D8DEE9", sz="4")
    cell = tbl.cell(0, 0)
    cell.width = Cm(16.0)
    _set_cell_shading(cell, "F6F8FA")
    _set_cell_margins(cell, top=100, bottom=100, left=140, right=140)

    p = cell.paragraphs[0]
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(0)
    p.paragraph_format.line_spacing = 1.15
    run = p.add_run(json_text)
    _set_run_font(run, "Consolas", size_pt=9.0, color=RGBColor(0x24, 0x29, 0x2F))
    r_fonts = run._element.get_or_add_rPr().find(qn("w:rFonts"))
    if r_fonts is not None:
        r_fonts.set(qn("w:eastAsia"), "微软雅黑")


def _add_fields_table(
    doc: Document,
    headers: List[str],
    col_widths_cm: List[float],
    rows_data: List[List[str]],
) -> None:
    """生成参数/响应描述表格（预填字段名与类型，留出说明列供用户填写）。"""
    if not rows_data:
        rows_data = [["" for _ in headers] for _ in range(2)]

    tbl = doc.add_table(rows=1 + len(rows_data), cols=len(headers))
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    _set_table_borders(tbl, color="CBD5E1", sz="4")

    hdr_row = tbl.rows[0]
    tr_pr = hdr_row._tr.get_or_add_trPr()
    tr_pr.append(OxmlElement("w:tblHeader"))
    tr_pr.append(OxmlElement("w:cantSplit"))

    for idx, title in enumerate(headers):
        cell = hdr_row.cells[idx]
        cell.width = Cm(col_widths_cm[idx])
        cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        _set_cell_shading(cell, "2F5496")
        _set_cell_margins(cell, top=80, bottom=80, left=100, right=100)
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        run = p.add_run(title)
        _set_run_font(run, "微软雅黑", size_pt=9.5, bold=True, color=RGBColor(0xFF, 0xFF, 0xFF))

    for r_idx, row_vals in enumerate(rows_data):
        row = tbl.rows[r_idx + 1]
        row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
        bg = "F8FAFC" if r_idx % 2 == 1 else "FFFFFF"
        for c_idx, val in enumerate(row_vals):
            cell = row.cells[c_idx]
            cell.width = Cm(col_widths_cm[c_idx])
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            if bg != "FFFFFF":
                _set_cell_shading(cell, bg)
            _set_cell_margins(cell, top=70, bottom=70, left=100, right=100)
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(0)
            run = p.add_run(val)
            _set_run_font(run, "微软雅黑", size_pt=9.0, color=RGBColor(0x1E, 0x29, 0x3B))


def _write_endpoint_section(
    doc: Document,
    ep: Dict[str, Any],
    number_prefix: str,
    heading_level: int,
    include_base_url: bool,
) -> None:
    """将单个接口写入 Word 文档。"""
    level = min(max(heading_level, 1), 9)
    size_map = {1: 14, 2: 12.5, 3: 11.5}
    h_p = doc.add_heading(level=level)
    h_p.paragraph_format.space_before = Pt(12)
    h_p.paragraph_format.space_after = Pt(6)
    h_run = h_p.add_run(f"{number_prefix} {ep['name']}")
    _set_run_font(
        h_run,
        "微软雅黑",
        size_pt=size_map.get(level, 11),
        bold=True,
        color=RGBColor(0x1F, 0x4E, 0x79),
    )

    _add_section_label(doc, "请求地址")
    url_text = ep["path"]
    if include_base_url and ep.get("base_url"):
        url_text = f"{ep['base_url']}{ep['path']}"
    url_p = doc.add_paragraph()
    url_p.paragraph_format.space_before = Pt(0)
    url_p.paragraph_format.space_after = Pt(4)
    method_run = url_p.add_run(f"[{ep['method']}] ")
    _set_run_font(method_run, "Consolas", size_pt=10, bold=True, color=RGBColor(0x0F, 0x76, 0x6E))
    addr_run = url_p.add_run(url_text)
    _set_run_font(addr_run, "Consolas", size_pt=10, color=RGBColor(0x1E, 0x29, 0x3B))

    _add_section_label(doc, "入参")
    _add_json_block(
        doc, format_payload_text(ep.get("request_example"), ep.get("request_content_type", ""))
    )

    _add_section_label(doc, "入参描述")
    req_rows = [
        [f["name"], f["type"], f["description"]]
        for f in ep.get("request_fields", [])
    ]
    _add_fields_table(
        doc,
        headers=["参数名", "类型", "说明"],
        col_widths_cm=[5.0, 3.0, 8.0],
        rows_data=req_rows,
    )

    _add_section_label(doc, "响应")
    _add_json_block(
        doc, format_payload_text(ep.get("response_example"), ep.get("response_content_type", ""))
    )

    _add_section_label(doc, "响应描述")
    resp_rows = [
        [f["name"], f["type"], f["description"]]
        for f in ep.get("response_fields", [])
    ]
    _add_fields_table(
        doc,
        headers=["字段名", "类型", "说明"],
        col_widths_cm=[5.0, 3.0, 8.0],
        rows_data=resp_rows,
    )


def _write_folder_tree_to_word(
    doc: Document,
    node: Dict[str, Any],
    prefix_nums: List[int],
    include_base_url: bool,
) -> None:
    """递归按文件夹层级写入标题和接口。"""
    seq = 0
    for folder_name, child_node in node["folders"].items():
        seq += 1
        cur_nums = prefix_nums + [seq]
        num_str = ".".join(str(n) for n in cur_nums)
        level = min(len(cur_nums), 9)
        size_map = {1: 15, 2: 13.5, 3: 12}

        f_p = doc.add_heading(level=level)
        f_p.paragraph_format.space_before = Pt(14)
        f_p.paragraph_format.space_after = Pt(6)
        f_run = f_p.add_run(f"{num_str} {folder_name}")
        _set_run_font(
            f_run,
            "微软雅黑",
            size_pt=size_map.get(level, 11.5),
            bold=True,
            color=RGBColor(0x1E, 0x3A, 0x5F),
        )
        _write_folder_tree_to_word(doc, child_node, cur_nums, include_base_url)

    for ep in node["endpoints"]:
        seq += 1
        cur_nums = prefix_nums + [seq]
        num_str = ".".join(str(n) for n in cur_nums)
        _write_endpoint_section(
            doc=doc,
            ep=ep,
            number_prefix=num_str,
            heading_level=len(cur_nums),
            include_base_url=include_base_url,
        )


def export_to_word(
    output_path: str,
    doc_title: str,
    endpoints: List[Dict[str, Any]],
    include_base_url: bool = True,
) -> None:
    """将选中的接口列表按文件夹层级导出为 Word 文档 (.docx)。"""
    doc = Document()

    for section in doc.sections:
        section.top_margin = Cm(2.0)
        section.bottom_margin = Cm(2.0)
        section.left_margin = Cm(2.2)
        section.right_margin = Cm(2.2)

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "微软雅黑"
    normal_style.font.size = Pt(10)
    normal_style._element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "微软雅黑")

    title_p = doc.add_paragraph()
    title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title_p.paragraph_format.space_before = Pt(6)
    title_p.paragraph_format.space_after = Pt(16)
    title_run = title_p.add_run(doc_title or "接口文档")
    _set_run_font(title_run, "微软雅黑", size_pt=20, bold=True, color=RGBColor(0x1F, 0x3A, 0x60))

    tree = build_folder_tree(endpoints)
    _write_folder_tree_to_word(doc, tree, [], include_base_url)

    doc.save(output_path)


# =============================================================================
# PyQt5 现代简洁 UI
# =============================================================================

APP_QSS = """
QMainWindow {
    background-color: #F1F5F9;
}
QWidget {
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", sans-serif;
    font-size: 13px;
    color: #1E293B;
}
QFrame#Card {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 10px;
}
QLabel#AppTitle {
    font-size: 16px;
    font-weight: 700;
    color: #0F172A;
}
QLabel#MutedLabel {
    color: #64748B;
    font-size: 12px;
}
QLabel#CountBadge {
    background-color: #EFF6FF;
    color: #1D4ED8;
    border: 1px solid #BFDBFE;
    border-radius: 11px;
    padding: 2px 10px;
    font-size: 12px;
    font-weight: 600;
}
QLabel#PreviewTitle {
    font-size: 16px;
    font-weight: 700;
    color: #0F172A;
}
QLabel#SectionTag {
    font-size: 12px;
    font-weight: 700;
    color: #475569;
    padding: 4px 0px;
}
QLineEdit {
    background-color: #F8FAFC;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    padding: 6px 10px;
    selection-background-color: #BFDBFE;
    selection-color: #0F172A;
}
QLineEdit:focus {
    background-color: #FFFFFF;
    border: 1.5px solid #2563EB;
}
QLineEdit#UrlBar {
    font-family: "Consolas", "Cascadia Code", monospace;
    font-size: 12.5px;
    background-color: #F8FAFC;
    color: #334155;
    border: 1px solid #E2E8F0;
    border-radius: 6px;
    padding: 5px 10px;
}
QPushButton {
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    padding: 6px 12px;
    color: #334155;
    font-weight: 500;
}
QPushButton:hover {
    background-color: #F8FAFC;
    border-color: #94A3B8;
    color: #0F172A;
}
QPushButton:pressed {
    background-color: #E2E8F0;
}
QPushButton#SmallBtn {
    padding: 4px 10px;
    font-size: 12px;
    border-radius: 5px;
}
QPushButton#PrimaryBtn {
    background-color: #2563EB;
    border: 1px solid #2563EB;
    color: #FFFFFF;
    font-weight: 600;
    font-size: 13.5px;
    padding: 8px 20px;
    border-radius: 7px;
}
QPushButton#PrimaryBtn:hover {
    background-color: #1D4ED8;
    border-color: #1D4ED8;
}
QPushButton#PrimaryBtn:pressed {
    background-color: #1E40AF;
}
QPushButton#PrimaryBtn:disabled {
    background-color: #93C5FD;
    border-color: #93C5FD;
}
QCheckBox {
    spacing: 6px;
    color: #334155;
}
QTreeWidget {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    outline: none;
    padding: 4px;
}
QTreeWidget::item {
    height: 32px;
    border-radius: 5px;
    padding: 2px 4px;
}
QTreeWidget::item:hover {
    background-color: #F1F5F9;
}
QTreeWidget::item:selected {
    background-color: #EFF6FF;
    color: #1E3A8A;
}
QHeaderView::section {
    background-color: #F8FAFC;
    color: #475569;
    font-weight: 600;
    font-size: 12px;
    padding: 6px 8px;
    border: none;
    border-bottom: 1px solid #E2E8F0;
}
QTabWidget::pane {
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    background-color: #FFFFFF;
    top: -1px;
}
QTabBar::tab {
    background-color: #F1F5F9;
    color: #64748B;
    border: 1px solid #E2E8F0;
    border-bottom: none;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    padding: 7px 16px;
    margin-right: 4px;
    font-weight: 500;
}
QTabBar::tab:selected {
    background-color: #FFFFFF;
    color: #2563EB;
    font-weight: 600;
}
QPlainTextEdit#JsonView {
    font-family: "Consolas", "Cascadia Code", "Microsoft YaHei", monospace;
    font-size: 12.5px;
    background-color: #F8FAFC;
    color: #1E293B;
    border: 1px solid #E2E8F0;
    border-radius: 6px;
    padding: 8px;
}
QTableWidget {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 6px;
    gridline-color: #F1F5F9;
    alternate-background-color: #F8FAFC;
    selection-background-color: #EFF6FF;
    selection-color: #1E293B;
}
QTableWidget::item {
    padding: 4px 8px;
}
QSplitter::handle {
    background-color: transparent;
    width: 8px;
}
QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: #CBD5E1;
    border-radius: 4px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover {
    background: #94A3B8;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
QScrollBar:horizontal {
    background: transparent;
    height: 8px;
    margin: 2px;
}
QScrollBar::handle:horizontal {
    background: #CBD5E1;
    border-radius: 4px;
    min-width: 24px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
}
"""


class JsonSyntaxHighlighter(QSyntaxHighlighter):
    """简洁的 JSON 语法高亮器。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.rules: List[Tuple[QRegExp, QTextCharFormat]] = []

        # 字符串值
        str_fmt = QTextCharFormat()
        str_fmt.setForeground(QColor("#059669"))
        self.rules.append((QRegExp(r'"(?:\\.|[^"\\])*"'), str_fmt))

        # JSON Key（带冒号，覆盖上面的字符串颜色）
        key_fmt = QTextCharFormat()
        key_fmt.setForeground(QColor("#0369A1"))
        key_fmt.setFontWeight(QFont.DemiBold)
        self.rules.append((QRegExp(r'"(?:\\.|[^"\\])*"(?=\s*:)'), key_fmt))

        # 数字
        num_fmt = QTextCharFormat()
        num_fmt.setForeground(QColor("#D97706"))
        self.rules.append((QRegExp(r"\b-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?\b"), num_fmt))

        # 布尔与 null
        kw_fmt = QTextCharFormat()
        kw_fmt.setForeground(QColor("#7C3AED"))
        kw_fmt.setFontWeight(QFont.DemiBold)
        self.rules.append((QRegExp(r"\b(?:true|false|null)\b"), kw_fmt))

    def highlightBlock(self, text: str) -> None:
        for pattern, fmt in self.rules:
            index = pattern.indexIn(text)
            while index >= 0:
                length = pattern.matchedLength()
                self.setFormat(index, length, fmt)
                index = pattern.indexIn(text, index + length)


class OpenAPIWordWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("OpenAPI 转 Word 接口文档工具")
        self.resize(1160, 740)
        self.setMinimumSize(900, 580)
        self.setAcceptDrops(True)

        self.endpoints: List[Dict[str, Any]] = []
        self.ep_items: Dict[str, QTreeWidgetItem] = {}  # ep_id -> QTreeWidgetItem
        self.folder_nodes: List[QTreeWidgetItem] = []
        self._updating_checks = False
        self._current_ep: Optional[Dict[str, Any]] = None
        self._current_folder_item: Optional[QTreeWidgetItem] = None

        self._build_ui()

        default_json = os.path.join(os.path.dirname(os.path.abspath(__file__)), "openapi.json")
        if os.path.isfile(default_json):
            self.load_file(default_json)

    # -------------------------------------------------------------------------
    # UI 构建
    # -------------------------------------------------------------------------
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(16, 14, 16, 14)
        root_layout.setSpacing(12)

        # 1. 顶部配置卡片
        top_card = QFrame()
        top_card.setObjectName("Card")
        top_layout = QVBoxLayout(top_card)
        top_layout.setContentsMargins(16, 12, 16, 12)
        top_layout.setSpacing(10)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        lbl_file = QLabel("OpenAPI 文件")
        lbl_file.setFixedWidth(90)
        self.file_edit = QLineEdit()
        self.file_edit.setPlaceholderText("选择或直接拖拽 openapi.json 文件到窗口...")
        self.file_edit.setReadOnly(True)
        btn_browse = QPushButton("选择文件")
        btn_browse.clicked.connect(self.browse_file)
        btn_reload = QPushButton("刷新")
        btn_reload.clicked.connect(self.reload_file)
        row1.addWidget(lbl_file)
        row1.addWidget(self.file_edit, 1)
        row1.addWidget(btn_browse)
        row1.addWidget(btn_reload)
        top_layout.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(12)
        lbl_title = QLabel("Word 大标题")
        lbl_title.setFixedWidth(90)
        self.title_edit = QLineEdit("接口文档")
        self.title_edit.setPlaceholderText("输入导出的 Word 文档大标题")
        self.title_edit.setMaximumWidth(380)
        self.base_url_check = QCheckBox("请求地址包含服务前缀 (servers)")
        self.base_url_check.setChecked(True)
        self.base_url_check.stateChanged.connect(self._refresh_preview)
        row2.addWidget(lbl_title)
        row2.addWidget(self.title_edit, 1)
        row2.addWidget(self.base_url_check)
        row2.addStretch(1)
        top_layout.addLayout(row2)

        root_layout.addWidget(top_card)

        # 2. 中间分栏（左：目录树卡片；右：详情预览卡片）
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        # ---- 左侧目录树卡片 ----
        left_card = QFrame()
        left_card.setObjectName("Card")
        left_layout = QVBoxLayout(left_card)
        left_layout.setContentsMargins(12, 12, 12, 12)
        left_layout.setSpacing(8)

        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索接口中文名、路径、方法或文件夹...")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self.apply_filter)
        self.count_badge = QLabel("已选 0 / 0")
        self.count_badge.setObjectName("CountBadge")
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.count_badge)
        left_layout.addLayout(search_row)

        tool_row = QHBoxLayout()
        tool_row.setSpacing(6)
        for text, slot in (
            ("全选", self.select_all),
            ("清空", self.deselect_all),
            ("反选", self.invert_selection),
            ("展开", self.expand_all),
            ("折叠", self.collapse_all),
        ):
            b = QPushButton(text)
            b.setObjectName("SmallBtn")
            b.clicked.connect(slot)
            tool_row.addWidget(b)
        tool_row.addStretch(1)
        left_layout.addLayout(tool_row)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["文件夹 / 请求中文名", "方法", "路径 / 统计"])
        self.tree.setAlternatingRowColors(False)
        self.tree.setAnimated(True)
        self.tree.setIndentation(20)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_tree_context_menu)

        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setSectionResizeMode(1, QHeaderView.Fixed)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        self.tree.setColumnWidth(0, 240)
        self.tree.setColumnWidth(1, 66)

        self.tree.itemChanged.connect(self._on_item_changed)
        self.tree.currentItemChanged.connect(self._on_current_item_changed)
        left_layout.addWidget(self.tree, 1)

        splitter.addWidget(left_card)

        # ---- 右侧预览卡片 ----
        right_card = QFrame()
        right_card.setObjectName("Card")
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(14, 14, 14, 14)
        right_layout.setSpacing(10)

        self.preview_stack = QStackedWidget()
        right_layout.addWidget(self.preview_stack, 1)

        # 页面 0：空状态
        empty_page = QWidget()
        empty_layout = QVBoxLayout(empty_page)
        empty_lbl = QLabel("在左侧点击任意接口或文件夹查看预览\n\n支持直接拖拽 openapi.json 文件到窗口加载")
        empty_lbl.setAlignment(Qt.AlignCenter)
        empty_lbl.setObjectName("MutedLabel")
        empty_layout.addWidget(empty_lbl)
        self.preview_stack.addWidget(empty_page)

        # 页面 1：文件夹概览页
        folder_page = QWidget()
        folder_layout = QVBoxLayout(folder_page)
        folder_layout.setContentsMargins(16, 24, 16, 16)
        folder_layout.setSpacing(12)
        self.folder_title_lbl = QLabel("📁 文件夹")
        self.folder_title_lbl.setObjectName("PreviewTitle")
        self.folder_stat_lbl = QLabel("")
        self.folder_stat_lbl.setObjectName("MutedLabel")
        folder_btn_row = QHBoxLayout()
        btn_f_all = QPushButton("全选此文件夹")
        btn_f_all.setObjectName("PrimaryBtn")
        btn_f_all.clicked.connect(lambda: self._set_current_folder_checked(True))
        btn_f_none = QPushButton("取消全选此文件夹")
        btn_f_none.clicked.connect(lambda: self._set_current_folder_checked(False))
        folder_btn_row.addWidget(btn_f_all)
        folder_btn_row.addWidget(btn_f_none)
        folder_btn_row.addStretch(1)
        folder_layout.addWidget(self.folder_title_lbl)
        folder_layout.addWidget(self.folder_stat_lbl)
        folder_layout.addSpacing(8)
        folder_layout.addLayout(folder_btn_row)
        folder_layout.addStretch(1)
        self.preview_stack.addWidget(folder_page)

        # 页面 2：接口详情预览页
        ep_page = QWidget()
        ep_layout = QVBoxLayout(ep_page)
        ep_layout.setContentsMargins(0, 0, 0, 0)
        ep_layout.setSpacing(10)

        # 标题 + 分组
        ep_head = QHBoxLayout()
        ep_head.setSpacing(8)
        self.method_badge = QLabel("POST")
        self.method_badge.setAlignment(Qt.AlignCenter)
        self.method_badge.setFixedWidth(64)
        self.ep_title_lbl = QLabel("接口名称")
        self.ep_title_lbl.setObjectName("PreviewTitle")
        self.ep_folder_lbl = QLabel("")
        self.ep_folder_lbl.setObjectName("MutedLabel")
        ep_head.addWidget(self.method_badge)
        ep_head.addWidget(self.ep_title_lbl, 1)
        ep_head.addWidget(self.ep_folder_lbl)
        ep_layout.addLayout(ep_head)

        # 地址栏 + 复制按钮
        url_row = QHBoxLayout()
        url_row.setSpacing(6)
        self.url_bar = QLineEdit()
        self.url_bar.setObjectName("UrlBar")
        self.url_bar.setReadOnly(True)
        btn_copy_url = QPushButton("复制地址")
        btn_copy_url.setObjectName("SmallBtn")
        btn_copy_url.clicked.connect(self._copy_current_url)
        url_row.addWidget(self.url_bar, 1)
        url_row.addWidget(btn_copy_url)
        ep_layout.addLayout(url_row)

        # 入参 / 响应 Tab 页
        self.detail_tabs = QTabWidget()

        # Tab 1: 入参
        req_tab = QWidget()
        req_tab_layout = QVBoxLayout(req_tab)
        req_tab_layout.setContentsMargins(10, 10, 10, 10)
        req_tab_layout.setSpacing(6)
        req_split = QSplitter(Qt.Vertical)
        req_split.setChildrenCollapsible(False)

        req_json_box = QWidget()
        req_json_l = QVBoxLayout(req_json_box)
        req_json_l.setContentsMargins(0, 0, 0, 0)
        req_json_l.setSpacing(4)
        lbl_rj = QLabel("入参 JSON")
        lbl_rj.setObjectName("SectionTag")
        self.req_json_view = QPlainTextEdit()
        self.req_json_view.setObjectName("JsonView")
        self.req_json_view.setReadOnly(True)
        self._req_hl = JsonSyntaxHighlighter(self.req_json_view.document())
        req_json_l.addWidget(lbl_rj)
        req_json_l.addWidget(self.req_json_view, 1)
        req_split.addWidget(req_json_box)

        req_tbl_box = QWidget()
        req_tbl_l = QVBoxLayout(req_tbl_box)
        req_tbl_l.setContentsMargins(0, 6, 0, 0)
        req_tbl_l.setSpacing(4)
        lbl_rt = QLabel("入参描述表（导出后可在 Word 填写「说明」列）")
        lbl_rt.setObjectName("SectionTag")
        self.req_table = self._create_preview_table(["参数名", "类型", "说明"])
        req_tbl_l.addWidget(lbl_rt)
        req_tbl_l.addWidget(self.req_table, 1)
        req_split.addWidget(req_tbl_box)
        req_split.setSizes([240, 180])

        req_tab_layout.addWidget(req_split, 1)
        self.detail_tabs.addTab(req_tab, "入参")

        # Tab 2: 响应
        resp_tab = QWidget()
        resp_tab_layout = QVBoxLayout(resp_tab)
        resp_tab_layout.setContentsMargins(10, 10, 10, 10)
        resp_tab_layout.setSpacing(6)
        resp_split = QSplitter(Qt.Vertical)
        resp_split.setChildrenCollapsible(False)

        resp_json_box = QWidget()
        resp_json_l = QVBoxLayout(resp_json_box)
        resp_json_l.setContentsMargins(0, 0, 0, 0)
        resp_json_l.setSpacing(4)

        resp_hdr_row = QHBoxLayout()
        resp_hdr_row.setSpacing(8)
        self.resp_format_lbl = QLabel("响应 JSON")
        self.resp_format_lbl.setObjectName("SectionTag")
        self.btn_toggle_html_preview = QPushButton("网页预览")
        self.btn_toggle_html_preview.setObjectName("SmallBtn")
        self.btn_toggle_html_preview.setCheckable(True)
        self.btn_toggle_html_preview.toggled.connect(self._on_toggle_html_preview)
        self.btn_toggle_html_preview.setVisible(False)
        resp_hdr_row.addWidget(self.resp_format_lbl)
        resp_hdr_row.addStretch(1)
        resp_hdr_row.addWidget(self.btn_toggle_html_preview)
        resp_json_l.addLayout(resp_hdr_row)

        self.resp_view_stack = QStackedWidget()
        self.resp_json_view = QPlainTextEdit()
        self.resp_json_view.setObjectName("JsonView")
        self.resp_json_view.setReadOnly(True)
        self._resp_hl = JsonSyntaxHighlighter(self.resp_json_view.document())

        self.resp_html_browser = QTextBrowser()
        self.resp_html_browser.setOpenExternalLinks(False)
        self.resp_html_browser.setStyleSheet(
            "background-color: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 6px; padding: 8px;"
        )

        self.resp_view_stack.addWidget(self.resp_json_view)
        self.resp_view_stack.addWidget(self.resp_html_browser)
        resp_json_l.addWidget(self.resp_view_stack, 1)
        resp_split.addWidget(resp_json_box)

        resp_tbl_box = QWidget()
        resp_tbl_l = QVBoxLayout(resp_tbl_box)
        resp_tbl_l.setContentsMargins(0, 6, 0, 0)
        resp_tbl_l.setSpacing(4)
        lbl_pt = QLabel("响应描述表（导出后可在 Word 填写「说明」列）")
        lbl_pt.setObjectName("SectionTag")
        self.resp_table = self._create_preview_table(["字段名", "类型", "说明"])
        resp_tbl_l.addWidget(lbl_pt)
        resp_tbl_l.addWidget(self.resp_table, 1)
        resp_split.addWidget(resp_tbl_box)
        resp_split.setSizes([240, 180])

        resp_tab_layout.addWidget(resp_split, 1)
        self.detail_tabs.addTab(resp_tab, "响应")

        ep_layout.addWidget(self.detail_tabs, 1)
        self.preview_stack.addWidget(ep_page)

        splitter.addWidget(right_card)
        splitter.setSizes([520, 600])
        root_layout.addWidget(splitter, 1)

        # 3. 底部状态与导出栏
        bottom_bar = QHBoxLayout()
        bottom_bar.setSpacing(12)
        self.status_lbl = QLabel("请选择或拖拽 OpenAPI JSON 文件")
        self.status_lbl.setObjectName("MutedLabel")
        self.export_btn = QPushButton("导出 Word 文档 (0)")
        self.export_btn.setObjectName("PrimaryBtn")
        self.export_btn.setMinimumWidth(180)
        self.export_btn.clicked.connect(self.export_word)
        bottom_bar.addWidget(self.status_lbl, 1)
        bottom_bar.addWidget(self.export_btn)
        root_layout.addLayout(bottom_bar)

    def _create_preview_table(self, headers: List[str]) -> QTableWidget:
        tbl = QTableWidget(0, len(headers))
        tbl.setHorizontalHeaderLabels(headers)
        tbl.setAlternatingRowColors(True)
        tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
        tbl.verticalHeader().setVisible(False)
        tbl.verticalHeader().setDefaultSectionSize(28)
        hh = tbl.horizontalHeader()
        for idx in range(len(headers)):
            if idx == len(headers) - 1:
                hh.setSectionResizeMode(idx, QHeaderView.Stretch)
            else:
                hh.setSectionResizeMode(idx, QHeaderView.ResizeToContents)
        return tbl

    # -------------------------------------------------------------------------
    # 拖拽加载支持
    # -------------------------------------------------------------------------
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.toLocalFile().lower().endswith(".json"):
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if path.lower().endswith(".json") and os.path.isfile(path):
                self.load_file(path)
                break

    # -------------------------------------------------------------------------
    # 文件加载与树形目录构建
    # -------------------------------------------------------------------------
    def browse_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择 OpenAPI JSON 文件",
            os.path.dirname(self.file_edit.text()) or os.getcwd(),
            "JSON 文件 (*.json);;所有文件 (*.*)",
        )
        if path:
            self.load_file(path)

    def reload_file(self) -> None:
        path = self.file_edit.text().strip()
        if path and os.path.isfile(path):
            self.load_file(path)

    def load_file(self, path: str) -> None:
        try:
            data = parse_openapi(path)
        except Exception as exc:
            QMessageBox.critical(self, "加载失败", f"无法解析 OpenAPI 文件：\n{exc}")
            return

        self.file_edit.setText(path)
        self.title_edit.setText(data["title"])
        self.endpoints = data["endpoints"]
        self._build_tree_widget()
        self.status_lbl.setText(f"已加载 {len(self.endpoints)} 个接口  ·  支持勾选文件夹一键全选")

        # 默认聚焦第一个接口预览
        if self.endpoints:
            first_item = self.ep_items.get(self.endpoints[0]["id"])
            if first_item:
                self.tree.setCurrentItem(first_item)
        else:
            self.preview_stack.setCurrentIndex(0)

    def _build_tree_widget(self) -> None:
        self._updating_checks = True
        self.tree.clear()
        self.ep_items.clear()
        self.folder_nodes.clear()

        folder_tree = build_folder_tree(self.endpoints)
        self._populate_tree_node(self.tree.invisibleRootItem(), folder_tree)
        self.tree.expandAll()
        self._updating_checks = False
        self._sync_folder_stats_and_counts()
        self.apply_filter()

    def _populate_tree_node(self, parent: QTreeWidgetItem, node: Dict[str, Any]) -> None:
        bold_font = QFont()
        bold_font.setBold(True)
        method_font = QFont("Consolas", 9)
        method_font.setBold(True)

        for folder_name, child_node in node["folders"].items():
            f_item = QTreeWidgetItem(parent)
            f_item.setText(0, f"📁  {folder_name}")
            f_item.setFont(0, bold_font)
            f_item.setForeground(0, QColor("#1E3A5F"))
            f_item.setForeground(2, QColor("#64748B"))
            f_item.setFlags(f_item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
            f_item.setCheckState(0, Qt.Checked)
            f_item.setData(0, Qt.UserRole, {"kind": "folder", "name": folder_name})
            self.folder_nodes.append(f_item)
            self._populate_tree_node(f_item, child_node)

        for ep in node["endpoints"]:
            e_item = QTreeWidgetItem(parent)
            e_item.setText(0, ep["name"])
            e_item.setText(1, ep["method"])
            e_item.setTextAlignment(1, Qt.AlignCenter)
            e_item.setFont(1, method_font)
            fg_hex, _ = METHOD_COLORS.get(ep["method"], ("#475569", "#F1F5F9"))
            e_item.setForeground(1, QColor(fg_hex))
            e_item.setText(2, ep["path"])
            e_item.setForeground(2, QColor("#64748B"))
            e_item.setToolTip(0, f"{ep['name']}\n[{ep['method']}] {ep['path']}")
            e_item.setToolTip(2, ep["path"])
            e_item.setFlags(e_item.flags() | Qt.ItemIsUserCheckable)
            e_item.setCheckState(0, Qt.Checked)
            e_item.setData(0, Qt.UserRole, {"kind": "endpoint", "ep": ep})
            self.ep_items[ep["id"]] = e_item

    # -------------------------------------------------------------------------
    # 勾选状态、筛选与右键菜单
    # -------------------------------------------------------------------------
    def _collect_descendant_ep_items(self, item: QTreeWidgetItem) -> List[QTreeWidgetItem]:
        result: List[QTreeWidgetItem] = []
        for i in range(item.childCount()):
            child = item.child(i)
            meta = child.data(0, Qt.UserRole) or {}
            if meta.get("kind") == "endpoint":
                result.append(child)
            elif meta.get("kind") == "folder":
                result.extend(self._collect_descendant_ep_items(child))
        return result

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._updating_checks or column != 0:
            return
        self._sync_folder_stats_and_counts()
        if item is self._current_folder_item:
            self._show_folder_preview(item)

    def _sync_folder_stats_and_counts(self) -> None:
        self._updating_checks = True
        for f_item in self.folder_nodes:
            eps = self._collect_descendant_ep_items(f_item)
            total = len(eps)
            checked = sum(1 for e in eps if e.checkState(0) == Qt.Checked)
            f_item.setText(2, f"已选 {checked} / {total}")
        self._updating_checks = False

        total_all = len(self.endpoints)
        checked_all = len(self.get_selected_endpoints())
        self.count_badge.setText(f"已选 {checked_all} / {total_all}")
        self.export_btn.setText(f"导出 Word 文档 ({checked_all})")
        self.export_btn.setEnabled(checked_all > 0)

    def get_selected_endpoints(self) -> List[Dict[str, Any]]:
        selected: List[Dict[str, Any]] = []
        for ep in self.endpoints:
            item = self.ep_items.get(ep["id"])
            if item is not None and item.checkState(0) == Qt.Checked:
                selected.append(ep)
        return selected

    def apply_filter(self) -> None:
        kw = self.search_edit.text().strip().lower()

        def _filter_node(item: QTreeWidgetItem) -> bool:
            meta = item.data(0, Qt.UserRole) or {}
            if meta.get("kind") == "endpoint":
                ep = meta["ep"]
                visible = (
                    not kw
                    or kw in ep["name"].lower()
                    or kw in ep["path"].lower()
                    or kw in ep["method"].lower()
                    or kw in ep["tag"].lower()
                )
                item.setHidden(not visible)
                return visible

            # 文件夹节点：自身匹配或任一子节点匹配则显示
            folder_name = str(meta.get("name", "")).lower()
            any_visible = False
            for i in range(item.childCount()):
                if _filter_node(item.child(i)):
                    any_visible = True
            if kw and kw in folder_name:
                # 文件夹名命中时显示其下所有内容
                self._set_subtree_hidden(item, False)
                any_visible = True
            item.setHidden(not any_visible)
            return any_visible

        root = self.tree.invisibleRootItem()
        for i in range(root.childCount()):
            _filter_node(root.child(i))

    def _set_subtree_hidden(self, item: QTreeWidgetItem, hidden: bool) -> None:
        item.setHidden(hidden)
        for i in range(item.childCount()):
            self._set_subtree_hidden(item.child(i), hidden)

    def select_all(self) -> None:
        self._set_visible_endpoints_checked(Qt.Checked)

    def deselect_all(self) -> None:
        self._set_visible_endpoints_checked(Qt.Unchecked)

    def invert_selection(self) -> None:
        self._updating_checks = True
        for item in self.ep_items.values():
            if not item.isHidden():
                new_state = Qt.Unchecked if item.checkState(0) == Qt.Checked else Qt.Checked
                item.setCheckState(0, new_state)
        self._updating_checks = False
        self._sync_folder_stats_and_counts()

    def _set_visible_endpoints_checked(self, state: Qt.CheckState) -> None:
        self._updating_checks = True
        for item in self.ep_items.values():
            if not item.isHidden():
                item.setCheckState(0, state)
        self._updating_checks = False
        self._sync_folder_stats_and_counts()

    def expand_all(self) -> None:
        self.tree.expandAll()

    def collapse_all(self) -> None:
        self.tree.collapseAll()

    def _show_tree_context_menu(self, pos) -> None:
        item = self.tree.itemAt(pos)
        if not item:
            return
        meta = item.data(0, Qt.UserRole) or {}
        if meta.get("kind") != "folder":
            return

        menu = QMenu(self)
        act_all = menu.addAction("全选此文件夹")
        act_none = menu.addAction("取消全选此文件夹")
        menu.addSeparator()
        act_expand = menu.addAction("展开此文件夹")
        act_collapse = menu.addAction("折叠此文件夹")

        chosen = menu.exec_(self.tree.viewport().mapToGlobal(pos))
        if chosen == act_all:
            item.setCheckState(0, Qt.Checked)
        elif chosen == act_none:
            item.setCheckState(0, Qt.Unchecked)
        elif chosen == act_expand:
            self._set_subtree_expanded(item, True)
        elif chosen == act_collapse:
            self._set_subtree_expanded(item, False)

    def _set_subtree_expanded(self, item: QTreeWidgetItem, expanded: bool) -> None:
        item.setExpanded(expanded)
        for i in range(item.childCount()):
            self._set_subtree_expanded(item.child(i), expanded)

    # -------------------------------------------------------------------------
    # 右侧预览
    # -------------------------------------------------------------------------
    def _on_current_item_changed(
        self, current: Optional[QTreeWidgetItem], _prev: Optional[QTreeWidgetItem]
    ) -> None:
        if current is None:
            self._current_ep = None
            self._current_folder_item = None
            self.preview_stack.setCurrentIndex(0)
            return

        meta = current.data(0, Qt.UserRole) or {}
        if meta.get("kind") == "folder":
            self._current_ep = None
            self._current_folder_item = current
            self._show_folder_preview(current)
            self.preview_stack.setCurrentIndex(1)
        elif meta.get("kind") == "endpoint":
            self._current_folder_item = None
            self._current_ep = meta["ep"]
            self._refresh_preview()
            self.preview_stack.setCurrentIndex(2)

    def _show_folder_preview(self, folder_item: QTreeWidgetItem) -> None:
        meta = folder_item.data(0, Qt.UserRole) or {}
        eps = self._collect_descendant_ep_items(folder_item)
        total = len(eps)
        checked = sum(1 for e in eps if e.checkState(0) == Qt.Checked)
        self.folder_title_lbl.setText(f"📁  {meta.get('name', '')}")
        self.folder_stat_lbl.setText(f"该文件夹（含子目录）共包含 {total} 个接口，当前已勾选 {checked} 个。")

    def _set_current_folder_checked(self, checked: bool) -> None:
        if self._current_folder_item is not None:
            self._current_folder_item.setCheckState(0, Qt.Checked if checked else Qt.Unchecked)
            self._show_folder_preview(self._current_folder_item)

    def _refresh_preview(self) -> None:
        ep = self._current_ep
        if not ep:
            return

        method = ep["method"]
        fg_hex, bg_hex = METHOD_COLORS.get(method, ("#475569", "#F1F5F9"))
        self.method_badge.setText(method)
        self.method_badge.setStyleSheet(
            f"background-color: {bg_hex}; color: {fg_hex}; "
            f"border: 1px solid {fg_hex}44; border-radius: 5px; "
            f"font-family: Consolas; font-weight: 700; font-size: 12px; padding: 3px 6px;"
        )
        self.ep_title_lbl.setText(ep["name"])
        self.ep_folder_lbl.setText(f"📁 {ep['tag']}" if ep.get("tag") else "根目录")

        url = (
            f"{ep['base_url']}{ep['path']}"
            if (self.base_url_check.isChecked() and ep.get("base_url"))
            else ep["path"]
        )
        self.url_bar.setText(url)

        req_ct = ep.get("request_content_type", "")
        resp_ct = ep.get("response_content_type", "")
        self.req_json_view.setPlainText(format_payload_text(ep.get("request_example"), req_ct))

        resp_raw = ep.get("response_example")
        resp_formatted = format_payload_text(resp_raw, resp_ct)
        self.resp_json_view.setPlainText(resp_formatted)

        is_html = is_html_payload(resp_raw, resp_ct)
        if is_html:
            ct_note = f" ({resp_ct})" if resp_ct else ""
            self.resp_format_lbl.setText(f"响应 HTML{ct_note}")
            self.resp_html_browser.setHtml(resp_raw if isinstance(resp_raw, str) else resp_formatted)
            self.btn_toggle_html_preview.setVisible(True)
        else:
            ct_note = f" ({resp_ct})" if resp_ct and "json" not in resp_ct.lower() else ""
            self.resp_format_lbl.setText(f"响应内容{ct_note}" if ct_note else "响应 JSON")
            self.btn_toggle_html_preview.setChecked(False)
            self.btn_toggle_html_preview.setVisible(False)
            self.resp_view_stack.setCurrentIndex(0)

        req_rows = [
            [f["name"], f["type"], f["description"]]
            for f in ep.get("request_fields", [])
        ]
        self._fill_table(self.req_table, req_rows)

        resp_rows = [
            [f["name"], f["type"], f["description"]]
            for f in ep.get("response_fields", [])
        ]
        self._fill_table(self.resp_table, resp_rows)

    def _on_toggle_html_preview(self, checked: bool) -> None:
        self.resp_view_stack.setCurrentIndex(1 if checked else 0)
        self.btn_toggle_html_preview.setText("查看源码" if checked else "网页预览")

    def _fill_table(self, tbl: QTableWidget, rows: List[List[str]]) -> None:
        tbl.setRowCount(len(rows))
        for r_idx, row_vals in enumerate(rows):
            for c_idx, val in enumerate(row_vals):
                tbl.setItem(r_idx, c_idx, QTableWidgetItem(val))

    def _copy_current_url(self) -> None:
        url = self.url_bar.text().strip()
        if url:
            QApplication.clipboard().setText(url)
            self.status_lbl.setText(f"已复制请求地址：{url}")

    # -------------------------------------------------------------------------
    # 导出 Word
    # -------------------------------------------------------------------------
    def export_word(self) -> None:
        chosen = self.get_selected_endpoints()
        if not chosen:
            QMessageBox.warning(self, "提示", "请至少勾选一个要导出的请求。")
            return

        doc_title = self.title_edit.text().strip() or "接口文档"
        safe_name = "".join(c for c in doc_title if c not in r'\/:*?"<>|').strip() or "接口文档"
        initial_dir = os.path.dirname(self.file_edit.text().strip()) or os.getcwd()
        default_out = os.path.join(initial_dir, f"{safe_name}.docx")

        output_path, _ = QFileDialog.getSaveFileName(
            self,
            "保存 Word 接口文档",
            default_out,
            "Word 文档 (*.docx)",
        )
        if not output_path:
            return
        if not output_path.lower().endswith(".docx"):
            output_path += ".docx"

        try:
            export_to_word(
                output_path=output_path,
                doc_title=doc_title,
                endpoints=chosen,
                include_base_url=self.base_url_check.isChecked(),
            )
        except Exception as exc:
            QMessageBox.critical(self, "导出失败", f"生成 Word 文档时出错：\n{exc}")
            return

        self.status_lbl.setText(f"导出成功（{len(chosen)} 个接口）：{output_path}")

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle("导出成功")
        box.setText(f"已成功导出 {len(chosen)} 个接口到 Word 文档！")
        box.setInformativeText(output_path)
        btn_open = box.addButton("打开文档", QMessageBox.AcceptRole)
        btn_dir = box.addButton("打开所在文件夹", QMessageBox.ActionRole)
        box.addButton("关闭", QMessageBox.RejectRole)
        box.exec_()

        clicked = box.clickedButton()
        if clicked == btn_open:
            try:
                if sys.platform.startswith("win"):
                    os.startfile(output_path)
            except Exception:
                pass
        elif clicked == btn_dir:
            try:
                if sys.platform.startswith("win"):
                    subprocess.Popen(["explorer", "/select,", os.path.normpath(output_path)])
            except Exception:
                pass


def main() -> None:
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    app.setStyleSheet(APP_QSS)
    win = OpenAPIWordWindow()
    win.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
