#!/usr/bin/env python3
"""未实装编辑脚本：把 追放黑话/未实装.md 转成 BBCode，编辑到指定 tid、pid 的楼层。

用法：
    python scripts/edit_unreleased.py --tid 41437854 --pid 779267226
    python scripts/edit_unreleased.py --tid 48157607 --pid 0 --dry-run   # 只转换并打印 BBCode，不联网
    python scripts/edit_unreleased.py --tid 41437854 --pid 779267226 --append 1
        # 楼层超过修改时限、服务端只允许追加时使用：--append 1（末尾）/ --append 2（开头）

可选参数：
    --md <FILE>       指定 Markdown 文件（默认 追放黑话/未实装.md）
    --subject <TEXT>  新标题（仅编辑主楼时需要，默认沿用服务端原标题）
    --fid <FID>       版面 fid（默认从 read.php 自动读取）
    --cookies / --base-url / --timeout  同 nga_post.py
    --raw             输入内容已是 BBCode，不做 Markdown 转换

鉴权与基址同 nga_post.py：环境变量 NGA_COOKIE（或仓库根目录 cookies.txt）、
NGA_BASE_URL（省略时本机 127.0.0.1:20635 可达用本机转发，否则用 https://bbs.nga.cn）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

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

DEFAULT_MD = REPO_ROOT / "追放黑话" / "未实装.md"


def _read_markdown(path: Path) -> str:
    if not path.is_file():
        raise NgaError(f"Markdown 文件不存在: {path}")
    return path.read_text(encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="把 未实装.md 转成 BBCode 并编辑到指定 tid、pid 的楼层")
    parser.add_argument("--tid", type=int, required=True, help="主题 tid")
    parser.add_argument("--pid", type=int, required=True, help="要编辑的楼层 pid（主楼为 0）")
    parser.add_argument("--md", default=str(DEFAULT_MD), metavar="FILE", help="Markdown 文件路径（默认 追放黑话/未实装.md）")
    parser.add_argument("--subject", default=None, help="新标题（仅编辑主楼时需要，默认沿用原帖标题）")
    parser.add_argument("--fid", type=int, default=None, help="版面 fid（省略时自动从 read.php 读取）")
    parser.add_argument("--append", type=int, choices=(1, 2), default=None, help="超过修改时限时的追加位置：1=末尾，2=开头")
    parser.add_argument("--cookies", default=None, metavar="FILE", help="Cookie 文件路径")
    parser.add_argument("--base-url", default=None, help="请求基址（省略时自动选择本机转发/官方域名）")
    parser.add_argument("--timeout", type=float, default=60.0, help="请求超时秒数（默认 60）")
    parser.add_argument("--raw", action="store_true", help="输入内容已是 BBCode，不做 Markdown 转换")
    parser.add_argument("--dry-run", action="store_true", help="只转换并打印 BBCode，不联网")
    args = parser.parse_args(argv)

    try:
        md_path = Path(args.md)
        if not md_path.is_absolute():
            md_path = REPO_ROOT / md_path
        md_text = _read_markdown(md_path)
        bbcode = md_text if args.raw else md2bbscode(md_text)

        if args.dry_run:
            result = {
                "ok": True,
                "dry_run": True,
                "action": "modify",
                "tid": args.tid,
                "pid": args.pid,
                "md_file": str(md_path),
                "bbcode": bbcode,
            }
            sys.stdout.buffer.write(
                json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
            )
            return 0

        base_url = resolve_base_url(args.base_url)
        client = NgaClient(base_url, load_cookies(args.cookies), timeout=args.timeout)
        result = do_edit(
            client,
            tid=args.tid,
            pid=args.pid,
            content_bbcode=bbcode,
            fid=args.fid,
            subject=args.subject,
            append=args.append,
        )
        result["md_file"] = str(md_path)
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


if __name__ == "__main__":
    raise SystemExit(main())