#!/usr/bin/env python3
"""目录编辑脚本：目录.json → 目录.md（拼接 目录头.md）→ BBCode → 编辑指定 tid 主楼。

流程：
    1. 读取 <目录>/目录.json（字段：title、pid、md）；
    2. 生成 Markdown 列表 `- [title](https://bbs.nga.cn/read.php?pid=<pid>)`；
    3. 拼接 <目录>/目录头.md（若其中末尾已带旧的目录列表，会先剥掉，避免重复），
       写入 <目录>/目录.md；
    4. 用 md2bbcode 把 目录.md 转成 BBCode（纯 pid 链接会变成 [pid=<pid>]title[/pid]）；
    5. 调用 nga_post 编辑指定 tid 的主楼（pid=0）。

用法：
    python scripts/edit_toc.py --tid 48157607
    python scripts/edit_toc.py --tid 48157607 --dry-run     # 只生成 目录.md 并打印 BBCode，不联网
    python scripts/edit_toc.py --tid 48157607 --dir 追放黑话

鉴权与基址同 nga_post.py：环境变量 NGA_COOKIE（或仓库根目录 cookies.txt）、
NGA_BASE_URL（省略时本机 127.0.0.1:20635 可达用本机转发，否则用 https://bbs.nga.cn）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from md2bbcode import md2bbscode  # noqa: E402
from nga_post import (  # noqa: E402
    NgaClient,
    NgaError,
    do_edit,
    load_cookies,
    resolve_base_url,
)

LIST_ITEM_RE = re.compile(r"^\s*-\s+\[.+\]\(.+\)\s*$")
PID_URL_TEMPLATE = "https://bbs.nga.cn/read.php?pid={pid}"


def build_list_lines(items: List[Dict[str, Any]]) -> List[str]:
    if not isinstance(items, list) or not items:
        raise NgaError("目录.json 为空或格式不是数组")
    lines: List[str] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise NgaError(f"目录.json 第 {i + 1} 项不是对象")
        title = str(item.get("title", "")).strip()
        pid = item.get("pid")
        if not title:
            raise NgaError(f"目录.json 第 {i + 1} 项缺少 title")
        if pid is None or not str(pid).isdigit():
            raise NgaError(f"目录.json 第 {i + 1} 项 pid 非法: {pid!r}")
        lines.append(f"- [{title}]({PID_URL_TEMPLATE.format(pid=int(pid))})")
    return lines


def strip_trailing_list(header_text: str) -> str:
    """剥掉 目录头.md 末尾已有的 `- [标题](链接)` 目录列表行。"""
    lines = header_text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n").split("\n")
    end = len(lines)
    while end > 0 and LIST_ITEM_RE.match(lines[end - 1]):
        end -= 1
    return "\n".join(lines[:end])


def build_catalog_md(header_text: str, items: List[Dict[str, Any]]) -> str:
    list_block = "\n".join(build_list_lines(items))
    header = strip_trailing_list(header_text).rstrip("\n")
    if not header.strip():
        return list_block + "\n"
    return f"{header}\n\n{list_block}\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="根据 目录.json 生成 目录.md 并编辑指定 tid 主楼")
    parser.add_argument("--tid", type=int, required=True, help="要编辑主楼的主题 tid")
    parser.add_argument(
        "--dir",
        default=str(REPO_ROOT / "追放黑话"),
        help="目录所在文件夹（含 目录.json、目录头.md、目录.md；默认 追放黑话）",
    )
    parser.add_argument("--cookies", default=None, metavar="FILE", help="Cookie 文件路径")
    parser.add_argument("--base-url", default=None, help="请求基址（省略时自动选择本机转发/官方域名）")
    parser.add_argument("--timeout", type=float, default=60.0, help="请求超时秒数（默认 60）")
    parser.add_argument("--dry-run", action="store_true", help="只生成 目录.md 并打印 BBCode，不联网")
    args = parser.parse_args(argv)

    try:
        folder = Path(args.dir)
        if not folder.is_absolute():
            folder = REPO_ROOT / folder
        json_path = folder / "目录.json"
        header_path = folder / "目录头.md"
        md_path = folder / "目录.md"

        if not json_path.is_file():
            raise NgaError(f"缺少 {json_path}")
        if not header_path.is_file():
            raise NgaError(f"缺少 {header_path}")

        items = json.loads(json_path.read_text(encoding="utf-8"))
        header_text = header_path.read_text(encoding="utf-8")
        md_text = build_catalog_md(header_text, items)
        md_path.write_text(md_text, encoding="utf-8", newline="\n")

        bbcode = md2bbscode(md_text)

        if args.dry_run:
            result = {
                "ok": True,
                "dry_run": True,
                "tid": args.tid,
                "pid": 0,
                "catalog_md": str(md_path),
                "entries": len(items),
                "md": md_text,
                "bbcode": bbcode,
            }
            sys.stdout.buffer.write(
                json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
            )
            return 0

        base_url = resolve_base_url(args.base_url)
        client = NgaClient(base_url, load_cookies(args.cookies), timeout=args.timeout)
        result = do_edit(client, tid=args.tid, pid=0, content_bbcode=bbcode, fid=None, subject=None)
        result["catalog_md"] = str(md_path)
        result["base_url"] = base_url
        sys.stdout.buffer.write(
            json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        )
        return 0
    except NgaError as exc:
        sys.stderr.buffer.write(
            json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        )
        return 1
    except (OSError, json.JSONDecodeError) as exc:
        sys.stderr.buffer.write(
            json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())