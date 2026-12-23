#!/usr/bin/env python3
"""增加章节脚本：把指定 md 作为新回复发到指定 tid，成功后追加进 目录.json。

流程：
    1. 读取 --md 指定的 Markdown 文件，转换为 BBCode；
    2. 向 --tid 指定的主题发送新回复（post.php prepare(action=reply) + sendPost）；
    3. 回复成功 → 从响应跳转地址解析出新楼层的 pid；
    4. 按现有格式向 <目录>/目录.json 末尾追加 {"title", "pid", "md"}：
         title：优先 --title，否则取 md 第一个 `# 标题`；
         pid  ：回复响应解析出的 pid；
         md   ：md 文件名（basename，如 正文_12.md）。
    本脚本不再触发目录编辑；需要更新主楼目录时，另行执行：
         python scripts/edit_toc.py --tid <目录主楼所在 tid>

用法：
    python scripts/add_chapter.py --tid 41437854 --md 追放黑话/正文_12.md
    python scripts/add_chapter.py --tid 48157607 --md 追放黑话/正文_12.md --dry-run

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
    do_reply,
    load_cookies,
    resolve_base_url,
)

HEADING_RE = re.compile(r"^#\s+(.+?)(?:\s+#+)?\s*$")


def extract_title(md_text: str) -> Optional[str]:
    for line in md_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        m = HEADING_RE.match(line.strip())
        if m:
            title = m.group(1).strip()
            if title:
                return title
    return None


def append_entry(json_path: Path, entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    items = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(items, list):
        raise NgaError(f"{json_path} 不是 JSON 数组")
    # 同一 pid 已存在（例如重跑脚本）时不重复追加
    for item in items:
        if isinstance(item, dict) and str(item.get("pid")) == str(entry["pid"]):
            item.update(entry)
            break
    else:
        items.append(entry)
    json_path.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return items


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="发布新章节回复并追加 目录.json（不触发目录编辑）")
    parser.add_argument("--tid", type=int, required=True, help="发布新回复的目标主题 tid")
    parser.add_argument("--md", required=True, metavar="FILE", help="章节 Markdown 文件路径")
    parser.add_argument("--title", default=None, help="目录标题（默认取 md 第一个 `# 标题`）")
    parser.add_argument(
        "--dir",
        default=str(REPO_ROOT / "追放黑话"),
        help="目录所在文件夹（含 目录.json；默认 追放黑话）",
    )
    parser.add_argument("--fid", type=int, default=None, help="版面 fid（省略时自动从 read.php 读取）")
    parser.add_argument("--cookies", default=None, metavar="FILE", help="Cookie 文件路径")
    parser.add_argument("--base-url", default=None, help="请求基址（省略时自动选择本机转发/官方域名）")
    parser.add_argument("--timeout", type=float, default=60.0, help="请求超时秒数（默认 60）")
    parser.add_argument("--dry-run", action="store_true", help="只转换并打印，不发送回复、不改 目录.json")
    args = parser.parse_args(argv)

    reply_pid: Optional[int] = None
    try:
        md_path = Path(args.md)
        if not md_path.is_absolute():
            md_path = REPO_ROOT / md_path
        if not md_path.is_file():
            raise NgaError(f"Markdown 文件不存在: {md_path}")
        md_text = md_path.read_text(encoding="utf-8")
        bbcode = md2bbscode(md_text)

        title = (args.title or extract_title(md_text) or md_path.stem).strip()
        md_name = md_path.name

        folder = Path(args.dir)
        if not folder.is_absolute():
            folder = REPO_ROOT / folder
        json_path = folder / "目录.json"

        if args.dry_run:
            items = json.loads(json_path.read_text(encoding="utf-8"))
            result = {
                "ok": True,
                "dry_run": True,
                "action": "add_chapter",
                "tid": args.tid,
                "title": title,
                "md": md_name,
                "entry_preview": {"title": title, "pid": "<new pid>", "md": md_name},
                "existing_entries": len(items),
                "bbcode": bbcode,
            }
            sys.stdout.buffer.write(
                json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
            )
            return 0

        base_url = resolve_base_url(args.base_url)
        client = NgaClient(base_url, load_cookies(args.cookies), timeout=args.timeout)

        # 1) 发新回复
        reply = do_reply(client, tid=args.tid, content_bbcode=bbcode, fid=args.fid)
        reply_pid = int(reply.get("pid") or 0)
        if reply_pid <= 0:
            raise NgaError(f"回复已提交但响应中未解析到 pid：{json.dumps(reply, ensure_ascii=False)}")

        # 2) 追加 目录.json
        entry = {"title": title, "pid": reply_pid, "md": md_name}
        items = append_entry(json_path, entry)

        result = {
            "ok": True,
            "action": "add_chapter",
            "tid": args.tid,
            "pid": reply_pid,
            "url": reply.get("url", ""),
            "entry": entry,
            "catalog_json": str(json_path),
            "entries": len(items),
            "next": f"python scripts/edit_toc.py --tid {args.tid}",
            "base_url": base_url,
        }
        sys.stdout.buffer.write(
            json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        )
        return 0
    except NgaError as exc:
        err: Dict[str, Any] = {"ok": False, "error": str(exc)}
        if reply_pid:
            err["reply_pid"] = reply_pid
        sys.stderr.buffer.write(json.dumps(err, ensure_ascii=False, indent=2).encode("utf-8") + b"\n")
        return 1
    except (OSError, json.JSONDecodeError) as exc:
        err = {"ok": False, "error": str(exc)}
        if reply_pid:
            err["reply_pid"] = reply_pid
        sys.stderr.buffer.write(json.dumps(err, ensure_ascii=False, indent=2).encode("utf-8") + b"\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())