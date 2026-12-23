#!/usr/bin/env python3
"""Markdown -> NGA BBCode 转换器（Python 移植版）。

来源：NGA-Next/NGA-BBSCODE-FROM-MD/typescript/src/index.ts（逐函数移植），
映射规则见 NGA-BBSCODE-FROM-MD/docs/mapping.md。

用法：
    python md2bbcode.py input.md            # 输出到 stdout
    python md2bbcode.py input.md -o out.bb  # 输出到文件
    python md2bbcode.py - < input.md        # 从 stdin 读入

也可作为模块导入：
    from md2bbcode import md2bbscode
    bbcode = md2bbscode("# 标题\\n\\n**粗体**")
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from typing import List, Optional

# ========== 正则 ==========

FENCE_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})[ \t]*([^\s`~]*)")
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
THEMATIC_CHARS = "*-_"
QUOTE_RE = re.compile(r"^>\s?")
LIST_ITEM_RE = re.compile(r"^( {0,5})([-*+]|\d+[.)])[ \t]+(.*)")
ORDERED_RE = re.compile(r"\d+[.)]")
TABLE_HEADER_CELL_RE = re.compile(r"\|\s*\S")
TABLE_DELIM_CELL_RE = re.compile(r"\s*:?-{1,}:?\s*")
INDENTED_RE = re.compile(r"^ {4,}")
TAB_RE = re.compile(r"^\t")

ESCAPE_RE = re.compile(r"\\[`*_~\[\]()!\\]")
IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
LINK_RE = re.compile(
    r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\"|\s+'[^']*'|\s+\([^)]*\))?\s*\)"
)
# 仅有 pid 参数的 NGA 楼层链接 → [pid=xxx]标题[/pid]
NGA_PID_LINK_RE = re.compile(r"^https?://[^/?#]+/read\.php\?pid=(\d+)$", re.I)
# 仅有 tid 参数的官方主题链接（绝对或站内相对路径）→ [tid=xxx]标题[/tid]
NGA_TID_LINK_RE = re.compile(r"^(?:https?://[^/?#]+)?/read\.php\?tid=(\d+)$", re.I)
AUTOLINK_RE = re.compile(r"<(https?://[^>\s]+)>")
CODE2_RE = re.compile(r"``([^`]+)``")
CODE1_RE = re.compile(r"`([^`]+)`")
DEL_RE = re.compile(r"~~([^~]+)~~")
BOLD_ITALIC_STAR_RE = re.compile(r"\*\*\*([^*\n]+?)\*\*\*")
BOLD_ITALIC_UNDER_RE = re.compile(r"___([^_\n]+?)___")
BOLD_STAR_RE = re.compile(r"\*\*([^*\n]+?)\*\*")
BOLD_UNDER_RE = re.compile(r"__([^_\n]+?)__")
ITALIC_STAR_RE = re.compile(r"(^|[^*a-zA-Z0-9])\*([^*\n]+?)\*([^*a-zA-Z0-9]|$)")
ITALIC_UNDER_RE = re.compile(r"(^|[^_a-zA-Z0-9])_([^_\n]+?)_([^_a-zA-Z0-9]|$)")
HARD_BREAK_RE = re.compile(r"  $")
PLACEHOLDER_RE = re.compile(r"\x00ESC(\d+)\x00")


# ========== 公共 API ==========


def md2bbscode(md: str, preserve_escapes: bool = False) -> str:
    """将 Markdown 字符串转换为 NGA BBCode。"""
    ctx = _Context(normalize_lines(md), 0, [], preserve_escapes)
    _parse_blocks(ctx)
    result = "\n".join(ctx.result)
    # 连续两个及以上换行缩减为一个
    return re.sub(r"\n{2,}", "\n", result)


def normalize_lines(text: str) -> List[str]:
    # 统一 CRLF → LF，移除末尾空行，保留行尾空格（硬换行需要）
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n+$", "", text)
    return text.split("\n")


# ========== 内部类型 ==========


@dataclass
class _FenceMatch:
    indent: int
    marker: str
    length: int
    lang: str


@dataclass
class _HeadingMatch:
    level: int
    text: str


@dataclass
class _ListItem:
    indent: int
    ordered: bool
    marker: str
    content: str


@dataclass
class _TableCell:
    content: str
    align: Optional[str]


class _Context:
    __slots__ = ("lines", "index", "result", "preserve_escapes")

    def __init__(self, lines: List[str], index: int, result: List[str], preserve_escapes: bool):
        self.lines = lines
        self.index = index
        self.result = result
        self.preserve_escapes = preserve_escapes


def _peek(ctx: _Context, offset: int = 0) -> Optional[str]:
    i = ctx.index + offset
    return ctx.lines[i] if i < len(ctx.lines) else None


def _consume(ctx: _Context) -> str:
    line = ctx.lines[ctx.index]
    ctx.index += 1
    return line


def _is_blank(line: Optional[str]) -> bool:
    return line is not None and line.strip() == ""


# ========== 块级解析 ==========


def _parse_blocks(ctx: _Context) -> None:
    while ctx.index < len(ctx.lines):
        line = _peek(ctx)
        assert line is not None

        # 1. Fenced code block
        fence = _match_fence(line)
        if fence:
            _parse_fenced_code(ctx, fence)
            continue

        # 2. 空行 —— 直接跳过（段落分隔靠隐式处理）
        if _is_blank(line):
            ctx.result.append("")
            _consume(ctx)
            continue

        # 3. 表格（需要看下一行是否是分隔行）
        if _match_table_header(line) and _match_table_delimiter(_peek(ctx, 1)):
            _parse_table(ctx)
            continue

        # 4. 标题
        heading = _match_heading(line)
        if heading:
            _consume(ctx)
            ctx.result.append(_render_heading(heading.level, _parse_inline(heading.text, ctx.preserve_escapes)))
            continue

        # 5. 水平线
        if _match_thematic_break(line):
            _consume(ctx)
            ctx.result.append("───────────────────────")
            continue

        # 6. 引用块（可能跨行）
        if _match_quote(line):
            _parse_quote(ctx)
            continue

        # 7. 列表（可能跨行、嵌套）
        if _match_list_item(line):
            _parse_list(ctx)
            continue

        # 8. 缩进式代码块（4+ 空格开头）
        if INDENTED_RE.match(line) or TAB_RE.match(line):
            _parse_indented_code(ctx)
            continue

        # 9. 普通段落
        _consume(ctx)
        ctx.result.append(_parse_inline(line, ctx.preserve_escapes))


# ========== Fenced Code Block ==========


def _match_fence(line: str) -> Optional[_FenceMatch]:
    m = FENCE_RE.match(line)
    if not m:
        return None
    return _FenceMatch(
        indent=len(m.group(1)),
        marker=m.group(2)[0],
        length=len(m.group(2)),
        lang=m.group(3),
    )


def _parse_fenced_code(ctx: _Context, fence: _FenceMatch) -> None:
    _consume(ctx)  # 消耗开始围栏
    lines: List[str] = []
    while ctx.index < len(ctx.lines):
        line = _peek(ctx)
        assert line is not None
        close_match = _match_fence(line)
        if (
            close_match
            and close_match.indent <= fence.indent
            and close_match.marker == fence.marker
            and close_match.length >= fence.length
        ):
            _consume(ctx)  # 消耗结束围栏
            break
        lines.append(line)
        _consume(ctx)
    code_content = "\n".join(lines)
    tag = f"[code={fence.lang}]" if fence.lang else "[code]"
    ctx.result.append(f"{tag}{code_content}[/code]")


# ========== 缩进式代码块 ==========


def _parse_indented_code(ctx: _Context) -> None:
    lines: List[str] = []
    while ctx.index < len(ctx.lines):
        line = _peek(ctx)
        assert line is not None
        if _is_blank(line):
            # 空行可能是代码块的一部分，也可能标志结束：看下一行是否仍然缩进
            nxt = _peek(ctx, 1)
            if nxt is not None and (INDENTED_RE.match(nxt) or TAB_RE.match(nxt)):
                lines.append("")
                _consume(ctx)
                continue
            break
        if INDENTED_RE.match(line):
            lines.append(line[4:])
            _consume(ctx)
            continue
        if TAB_RE.match(line):
            lines.append(line[1:])
            _consume(ctx)
            continue
        break

    if lines:
        ctx.result.append(f"[code]{chr(10).join(lines)}[/code]")


# ========== 标题 ==========


def _match_heading(line: str) -> Optional[_HeadingMatch]:
    m = HEADING_RE.match(line)
    if not m:
        return None
    return _HeadingMatch(level=len(m.group(1)), text=m.group(2))


def _render_heading(level: int, inner: str) -> str:
    if level == 1:
        return f"[h][b][size=160%]{inner}[/size][/b][/h]"
    if level == 2:
        return f"[h][b][size=140%]{inner}[/size][/b][/h]"
    if level == 3:
        return f"[h][b][size=120%]{inner}[/size][/b][/h]"
    if level == 4:
        return f"[h][b]{inner}[/b][/h]"
    if level == 5:
        return f"[h][b][color=gray]{inner}[/color][/b][/h]"
    return f"[h][b][color=silver]{inner}[/color][/b][/h]"


# ========== 水平线 ==========


def _match_thematic_break(line: str) -> bool:
    s = line.strip()
    if len(s) < 3:
        return False
    first = s[0]
    if first not in THEMATIC_CHARS:
        return False
    for ch in s[1:]:
        if ch != first and ch != " " and ch != "\t":
            return False
    return s.count(first) >= 3


# ========== 引用块 ==========


def _match_quote(line: str) -> bool:
    return bool(QUOTE_RE.match(line))


def _parse_quote(ctx: _Context) -> None:
    lines: List[str] = []
    while ctx.index < len(ctx.lines):
        line = _peek(ctx)
        assert line is not None
        if _match_quote(line):
            lines.append(QUOTE_RE.sub("", line, count=1))
            _consume(ctx)
            continue
        if _is_blank(line):
            nxt = _peek(ctx, 1)
            if nxt is not None and _match_quote(nxt):
                _consume(ctx)
                continue
            break
        break

    inner_ctx = _Context(lines if lines else [""], 0, [], ctx.preserve_escapes)
    _parse_blocks(inner_ctx)
    inner = "\n".join(inner_ctx.result)
    ctx.result.append(f"[quote]{inner}[/quote]")


# ========== 列表 ==========


def _match_list_item(line: str) -> Optional[_ListItem]:
    m = LIST_ITEM_RE.match(line)
    if not m:
        return None
    indent_spaces = len(m.group(1))
    marker = m.group(2)
    ordered = bool(ORDERED_RE.fullmatch(marker))
    return _ListItem(
        indent=indent_spaces // 2,
        ordered=ordered,
        marker=marker,
        content=m.group(3),
    )


def _parse_list(ctx: _Context) -> None:
    items: List[_ListItem] = []
    while ctx.index < len(ctx.lines):
        line = _peek(ctx)
        assert line is not None
        item = _match_list_item(line)
        if item:
            items.append(item)
            _consume(ctx)
            continue
        if _is_blank(line):
            nxt = _peek(ctx, 1)
            if nxt is not None and _match_list_item(nxt):
                _consume(ctx)
                continue
            break
        break

    if not items:
        return
    ctx.result.append(_render_list(items, ctx.preserve_escapes))


def _render_list(items: List[_ListItem], preserve_escapes: bool) -> str:
    stack: List[bool] = []  # 记录每层的 ordered
    result = ""
    current_indent = -1

    for item in items:
        while stack and item.indent < current_indent:
            result += "[/list]"
            stack.pop()
            current_indent -= 1

        if item.indent > current_indent:
            result += "[list=1]" if item.ordered else "[list]"
            stack.append(item.ordered)
            current_indent = item.indent
        elif item.indent == current_indent and stack:
            if stack[-1] != item.ordered:
                result += "[/list]"
                stack.pop()
                result += "[list=1]" if item.ordered else "[list]"
                stack.append(item.ordered)

        result += "[*]" + _parse_inline(item.content, preserve_escapes)

    while stack:
        result += "[/list]"
        stack.pop()
    return result


# ========== 表格 ==========


def _match_table_header(line: str) -> bool:
    trimmed = line.strip()
    if not trimmed.startswith("|"):
        return False
    return "|" in trimmed and bool(TABLE_HEADER_CELL_RE.search(trimmed))


def _match_table_delimiter(line: Optional[str]) -> bool:
    if line is None:
        return False
    trimmed = line.strip()
    cells = [c for c in trimmed.split("|") if c.strip() != ""]
    if not cells:
        return False
    return all(TABLE_DELIM_CELL_RE.fullmatch(cell) for cell in cells)


def _parse_table(ctx: _Context) -> None:
    header_line = _consume(ctx)
    delim_line = _consume(ctx)
    aligns = _parse_table_aligns(delim_line)

    data_rows: List[str] = []
    while ctx.index < len(ctx.lines):
        line = _peek(ctx)
        assert line is not None
        if line.strip().startswith("|"):
            data_rows.append(line)
            _consume(ctx)
            continue
        break

    table = "[table]\n"

    header_cells = _parse_table_row(header_line, len(aligns))
    table += "[tr]"
    for i, cell in enumerate(header_cells):
        align = aligns[i] if i < len(aligns) else None
        content = _parse_inline(cell.content, ctx.preserve_escapes)
        if align:
            content = f"[align={align}]{content}[/align]"
        table += f"[td][b]{content}[/b][/td]"
    table += "[/tr]\n"

    for row in data_rows:
        cells = _parse_table_row(row, len(aligns))
        table += "[tr]"
        for i, cell in enumerate(cells):
            align = aligns[i] if i < len(aligns) else None
            content = _parse_inline(cell.content, ctx.preserve_escapes)
            if align:
                content = f"[align={align}]{content}[/align]"
            table += f"[td]{content}[/td]"
        table += "[/tr]\n"

    table += "[/table]"
    ctx.result.append(table)


def _parse_table_aligns(delim_line: str) -> List[Optional[str]]:
    trimmed = delim_line.strip()
    out: List[Optional[str]] = []
    for cell in trimmed.split("|"):
        if cell.strip() == "":
            continue
        c = cell.strip()
        left = c.startswith(":")
        right = c.endswith(":") and len(c) > 1
        if left and right:
            out.append("center")
        elif left:
            out.append("left")
        elif right:
            out.append("right")
        else:
            out.append(None)
    return out


def _parse_table_row(line: str, expected_cols: int) -> List[_TableCell]:
    trimmed = line.strip()
    inner = trimmed
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|"):
        inner = inner[:-1]

    raw_cells: List[str] = []
    current = ""
    i = 0
    while i < len(inner):
        if inner[i] == "\\" and i + 1 < len(inner) and inner[i + 1] == "|":
            current += "|"
            i += 2
            continue
        if inner[i] == "|":
            raw_cells.append(current)
            current = ""
        else:
            current += inner[i]
        i += 1
    raw_cells.append(current)

    cells = [_TableCell(content=c.strip(), align=None) for c in raw_cells]
    while len(cells) < expected_cols:
        cells.append(_TableCell(content="", align=None))
    if len(cells) > expected_cols:
        cells = cells[:expected_cols]
    return cells


# ========== 行内解析 ==========


def _parse_inline(text: str, preserve_escapes: bool = False) -> str:
    result = text

    # 先处理转义（替换为占位符）
    placeholders: List[str] = []
    if not preserve_escapes:
        def _escape_repl(m: re.Match) -> str:
            placeholders.append(m.group(0)[1])
            return f"\x00ESC{len(placeholders) - 1}\x00"

        result = ESCAPE_RE.sub(_escape_repl, result)

    # 处理图片（必须在链接之前）: ![alt](url)
    result = IMAGE_RE.sub(lambda m: f"[img]{m.group(2)}[/img]", result)

    # 处理链接: [text](url) 和 [text](url "title") — 忽略 title
    # 目标若是只有 pid 的楼层链接（…/read.php?pid=N），输出 [pid=N]text[/pid]
    # 目标若是只有 tid 的官方主题链接（…/read.php?tid=N），输出 [tid=N]text[/tid]
    def _link_repl(m: re.Match) -> str:
        text, url = m.group(1), m.group(2)
        pid_match = NGA_PID_LINK_RE.match(url)
        if pid_match:
            return f"[pid={pid_match.group(1)}]{text}[/pid]"
        tid_match = NGA_TID_LINK_RE.match(url)
        if tid_match:
            return f"[tid={tid_match.group(1)}]{text}[/tid]"
        return f"[url={url}]{text}[/url]"

    result = LINK_RE.sub(_link_repl, result)

    # 自动链接 <http://...>
    result = AUTOLINK_RE.sub(lambda m: f"[url={m.group(1)}]{m.group(1)}[/url]", result)

    # 行内代码：先双反引号，再单反引号
    result = CODE2_RE.sub(lambda m: f"[font=Lucida Console]{m.group(1)}[/font]", result)
    result = CODE1_RE.sub(lambda m: f"[font=Lucida Console]{m.group(1)}[/font]", result)

    # 删除线
    result = DEL_RE.sub(lambda m: f"[del]{m.group(1)}[/del]", result)

    # 粗斜体（必须在粗体和斜体之前处理）
    result = BOLD_ITALIC_STAR_RE.sub(lambda m: f"[b][i]{m.group(1)}[/i][/b]", result)
    result = BOLD_ITALIC_UNDER_RE.sub(lambda m: f"[b][i]{m.group(1)}[/i][/b]", result)

    # 粗体
    result = BOLD_STAR_RE.sub(lambda m: f"[b]{m.group(1)}[/b]", result)
    result = BOLD_UNDER_RE.sub(lambda m: f"[b]{m.group(1)}[/b]", result)

    # 斜体（词内不触发）
    result = ITALIC_STAR_RE.sub(
        lambda m: f"{m.group(1)}[i]{m.group(2)}[/i]{m.group(3)}", result
    )
    result = ITALIC_UNDER_RE.sub(
        lambda m: f"{m.group(1)}[i]{m.group(2)}[/i]{m.group(3)}", result
    )

    # 行尾两个空格 → <br>
    result = HARD_BREAK_RE.sub("<br>", result)

    # 恢复转义占位符
    if placeholders:
        result = PLACEHOLDER_RE.sub(lambda m: placeholders[int(m.group(1))], result)

    return result


# ========== CLI ==========


def _read_input(path: str) -> str:
    if path == "-":
        data = sys.stdin.buffer.read()
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("gb18030")
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Markdown → NGA BBCode 转换")
    parser.add_argument("input", help="Markdown 文件路径（- 表示从 stdin 读取）")
    parser.add_argument("-o", "--output", help="输出文件路径（默认 stdout）")
    parser.add_argument(
        "--preserve-escapes",
        action="store_true",
        help="保留 Markdown 反斜杠转义符，不做转义还原",
    )
    args = parser.parse_args(argv)

    result = md2bbscode(_read_input(args.input), preserve_escapes=args.preserve_escapes)
    if args.output:
        with open(args.output, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(result)
    else:
        sys.stdout.buffer.write(result.encode("utf-8"))
        if not result.endswith("\n"):
            sys.stdout.buffer.write(b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())