#!/usr/bin/env python3
"""变更同步脚本：对比 Markdown 转换出的 BBCode 与对应楼层已有内容，不一致则编辑。

处理两个任务（按顺序执行）：
    1. 追放黑话/未实装.md → 目录.json 中 md == "未实装.md" 的楼层；
    2. 目录.json 中按当前顺序最后一个 正文_{序号}.md → 其对应楼层。

不再检查 48 小时修改/编辑窗口或 30 天发布时间窗口，只对比内容：
    - 读取 read.php 返回楼层的 content（NGA 以 BBCode 形式返回）；
    - 将服务端规范化差异（换行变为 <br/>、连续 <br/> 合并、全角括号转半角等）统一后比较；
    - 同时忽略楼层末尾由「卡审」回查追加的 [size=10%]...卡审，编辑重新触发审核[/size] 行；
    - 内容一致则跳过，不一致则调用编辑脚本更新楼层。

所有编辑操作之间间隔不小于 30 秒。

用法：
    python scripts/sync_changed_floors.py --tid 41437854
    python scripts/sync_changed_floors.py --tid 41437854 --dry-run

鉴权与基址同 nga_post.py：环境变量 NGA_COOKIE（或仓库根目录 cookies.txt）、
NGA_BASE_URL（省略时本机 127.0.0.1:20635 可达用本机转发，否则用 https://bbs.nga.cn）。
"""
from __future__ import annotations

import argparse
import contextlib
import html
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from md2bbcode import md2bbscode  # noqa: E402
from nga_post import (  # noqa: E402
    NgaClient,
    NgaError,
    load_cookies,
    resolve_base_url,
)

DEFAULT_TID = 41437854
DEFAULT_DIR = REPO_ROOT / "追放黑话"
DEFAULT_INTERVAL = 30.0
CHAPTER_RE = re.compile(r"^正文_(\d+)\.md$")

# NGA 服务端会把换行存成 <br/>，且可能连续出现多个
BR_RE = re.compile(r"(?:<br\s*/?>\s*)+", re.I)
# 审核回查在楼层末尾追加的标记行
AUDIT_TAIL_RE = re.compile(
    r"(?:<br/>)*\[size=10%\]\d{4}-\d{2}-\d{2} \d{2}:\d{2}，卡审，编辑重新触发审核\[/size\](?:<br/>)*$"
)


class SyncError(Exception):
    """同步流程错误。"""


class Spacer:
    """保证两次写操作之间至少间隔 min_interval 秒。"""

    def __init__(self, min_interval: float):
        self.min_interval = min_interval
        self.last_finished: Optional[float] = None

    @contextlib.contextmanager
    def write(self, label: str, dry_run: bool = False) -> Iterator[None]:
        if not dry_run and self.last_finished is not None and self.min_interval > 0:
            remain = self.min_interval - (time.monotonic() - self.last_finished)
            if remain > 0:
                print(f"[间隔] 等待 {remain:.1f} 秒后执行：{label}", flush=True)
                time.sleep(remain)
        started = time.monotonic()
        print(f"[写操作] {label}", flush=True)
        try:
            yield
        finally:
            if not dry_run:
                self.last_finished = time.monotonic()
                print(f"[写操作结束] {label}（耗时 {self.last_finished - started:.1f} 秒）", flush=True)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def normalize_bbcode(
    text: str,
    *,
    convert_newlines: bool = False,
    strip_audit_tail: bool = False,
) -> str:
    """把 BBCode 规范化为可比较形式，屏蔽 NGA 服务端的等价转换。"""
    s = html.unescape(text or "")
    if convert_newlines:
        s = s.replace("\r\n", "\n").replace("\r", "\n")
        s = s.replace("\n", "<br/>")
    s = BR_RE.sub("<br/>", s)
    s = re.sub(r"^(?:<br/>)+", "", s)
    s = re.sub(r"(?:<br/>)+$", "", s)
    # NGA 会把全角括号转成半角
    s = s.replace("（", "(").replace("）", ")")
    if strip_audit_tail:
        s = AUDIT_TAIL_RE.sub("", s)
        s = re.sub(r"(?:<br/>)+$", "", s)
    return s.strip()


def bbcode_equal(desired: str, existing: str) -> Tuple[bool, str, str]:
    """比较目标 BBCode 与楼层已有内容，返回 (是否一致, 规范化已有, 规范化目标)。"""
    desired_norm = normalize_bbcode(desired, convert_newlines=True)
    existing_norm = normalize_bbcode(existing, strip_audit_tail=True)
    return existing_norm == desired_norm, existing_norm, desired_norm


def first_diff_pos(a: str, b: str) -> int:
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return i
    return min(len(a), len(b))


def load_catalog(json_path: Path) -> List[Dict[str, Any]]:
    items = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(items, list):
        raise SyncError(f"{json_path} 不是 JSON 数组")
    return [item for item in items if isinstance(item, dict)]


def find_entry(catalog: List[Dict[str, Any]], md_name: str) -> Optional[Dict[str, Any]]:
    for item in reversed(catalog):
        if Path(str(item.get("md", ""))).name == md_name:
            return item
    return None


def find_last_chapter_entry(catalog: List[Dict[str, Any]]) -> Optional[Tuple[Dict[str, Any], str]]:
    """按 目录.json 当前顺序取最后一个 正文_{序号}.md 条目。"""
    for item in reversed(catalog):
        md_name = Path(str(item.get("md", ""))).name
        if CHAPTER_RE.match(md_name):
            return item, md_name
    return None


def relative_posix(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def run_script(script_name: str, script_args: List[str]) -> Any:
    cmd = [sys.executable, str(SCRIPT_DIR / script_name), *[str(a) for a in script_args]]
    print("$ " + " ".join(cmd), flush=True)
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True)
    out = proc.stdout.decode("utf-8", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace")
    if out.strip():
        print(out.rstrip(), flush=True)
    if err.strip():
        print(err.rstrip(), file=sys.stderr, flush=True)
    if proc.returncode != 0:
        raise SyncError(f"{script_name} 执行失败（exit {proc.returncode}）")
    try:
        return json.loads(out) if out.strip() else None
    except json.JSONDecodeError:
        return None


def read_floor_content(client: NgaClient, tid: int, pid: int) -> str:
    """读取楼层返回的 content（NGA 原始 BBCode 文本）。"""
    payload = client.request_json(
        "GET",
        "read.php",
        query={"tid": tid, "pid": pid, "__output": 8, "__inchst": "UTF8"},
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise SyncError(f"读取楼层失败：tid={tid} pid={pid}")
    rows = data.get("__R")
    values = rows.values() if isinstance(rows, dict) else (rows if isinstance(rows, list) else [])
    for row in values:
        if isinstance(row, dict) and _as_int(row.get("pid"), -1) == pid:
            return str(row.get("content") or "")
    raise SyncError(f"楼层未返回：tid={tid} pid={pid}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="对比 BBCode 与楼层已有内容，同步未实装与最后一个正文章节")
    parser.add_argument("--tid", type=int, default=DEFAULT_TID, help=f"目标主题 tid（默认 {DEFAULT_TID}）")
    parser.add_argument("--dir", default=str(DEFAULT_DIR), help="目录与 Markdown 所在文件夹（默认 追放黑话）")
    parser.add_argument("--cookies", default=None, metavar="FILE", help="Cookie 文件路径")
    parser.add_argument("--base-url", default=None, help="请求基址（省略时自动判断本机转发/官方域名）")
    parser.add_argument("--timeout", type=float, default=60.0, help="请求超时秒数（默认 60）")
    parser.add_argument("--min-interval", type=float, default=DEFAULT_INTERVAL, help="编辑操作最小间隔秒数（默认 30）")
    parser.add_argument("--dry-run", action="store_true", help="只对比并打印计划，不编辑楼层")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    folder = Path(args.dir)
    if not folder.is_absolute():
        folder = REPO_ROOT / folder
    catalog_json = folder / "目录.json"

    summary: Dict[str, Any] = {
        "ok": True,
        "dry_run": args.dry_run,
        "tid": args.tid,
        "operations": [],
        "results": [],
    }
    try:
        if not catalog_json.is_file():
            raise SyncError(f"缺少 {catalog_json}")
        catalog = load_catalog(catalog_json)
        base_url = resolve_base_url(args.base_url)
        client = NgaClient(base_url, load_cookies(args.cookies), timeout=args.timeout)
        spacer = Spacer(args.min_interval)
        cookie_args: List[str] = []
        if args.cookies:
            cookie_args += ["--cookies", args.cookies]
        if args.base_url:
            cookie_args += ["--base-url", args.base_url]

        tasks: List[Dict[str, Any]] = []

        # 任务 1：未实装.md
        unreleased_entry = find_entry(catalog, "未实装.md")
        if unreleased_entry is None or not str(unreleased_entry.get("pid", "")).isdigit():
            print("[未实装] 目录.json 中未找到有效条目，跳过")
            summary["results"].append(
                {"task": "unreleased", "md": "未实装.md", "action": "skip", "reason": "catalog_entry_missing"}
            )
        else:
            tasks.append(
                {
                    "task": "unreleased",
                    "md": "未实装.md",
                    "pid": int(unreleased_entry["pid"]),
                    "editor": "edit_unreleased.py",
                }
            )

        # 任务 2：目录.json 最后一个正文 md
        last_chapter = find_last_chapter_entry(catalog)
        if last_chapter is None:
            print("[末章] 目录.json 中未找到正文条目，跳过")
            summary["results"].append(
                {"task": "last_chapter", "md": None, "action": "skip", "reason": "catalog_entry_missing"}
            )
        else:
            last_entry, last_md_name = last_chapter
            if not str(last_entry.get("pid", "")).isdigit():
                print(f"[末章] {last_md_name} 缺少有效 pid，跳过")
                summary["results"].append(
                    {"task": "last_chapter", "md": last_md_name, "action": "skip", "reason": "invalid_pid"}
                )
            else:
                tasks.append(
                    {
                        "task": "last_chapter",
                        "md": last_md_name,
                        "pid": int(last_entry["pid"]),
                        "editor": "nga_post.py",
                    }
                )

        for task in tasks:
            md_name: str = task["md"]
            pid: int = task["pid"]
            md_path = folder / md_name
            result: Dict[str, Any] = {
                "task": task["task"],
                "md": md_name,
                "pid": pid,
                "action": "skip",
            }
            if not md_path.is_file():
                print(f"[{task['task']}] Markdown 文件不存在：{md_path}，跳过")
                result["reason"] = "file_not_found"
                summary["results"].append(result)
                continue

            md_text = md_path.read_text(encoding="utf-8")
            desired_bbcode = md2bbscode(md_text)
            existing_content = read_floor_content(client, args.tid, pid)
            equal, existing_norm, desired_norm = bbcode_equal(desired_bbcode, existing_content)
            result.update(
                {
                    "match": equal,
                    "existing_len": len(existing_content),
                    "existing_normalized_len": len(existing_norm),
                    "desired_normalized_len": len(desired_norm),
                }
            )
            if equal:
                print(
                    f"[{task['task']}] md={md_name} pid={pid} 内容一致，跳过"
                )
            else:
                diff_pos = first_diff_pos(existing_norm, desired_norm)
                result.update({"action": "edit", "first_diff_pos": diff_pos})
                print(
                    f"[{task['task']}] md={md_name} pid={pid} 内容不一致"
                    f"（已有 {len(existing_norm)} 字符，目标 {len(desired_norm)} 字符，"
                    f"首个差异位置 {diff_pos}）"
                )
                rel = relative_posix(md_path)
                if args.dry_run:
                    print(f"[计划] 编辑 pid={pid}：--tid {args.tid} --pid {pid} --md {rel}")
                else:
                    with spacer.write(f"{task['task']} 编辑 pid={pid}"):
                        if task["editor"] == "edit_unreleased.py":
                            run_script(
                                "edit_unreleased.py",
                                ["--tid", args.tid, "--pid", str(pid), "--md", rel, *cookie_args],
                            )
                        else:
                            run_script(
                                "nga_post.py",
                                ["edit", "--tid", args.tid, "--pid", str(pid), "--md", rel, *cookie_args],
                            )
                summary["operations"].append(f"sync_edit:{md_name}:{pid}")
            summary["results"].append(result)

        summary["base_url"] = base_url
        sys.stdout.buffer.write(
            json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        )
        return 0
    except (SyncError, NgaError, OSError, json.JSONDecodeError) as exc:
        err = {"ok": False, "dry_run": args.dry_run, "tid": args.tid, "error": str(exc), "operations": summary.get("operations", [])}
        sys.stderr.buffer.write(json.dumps(err, ensure_ascii=False, indent=2).encode("utf-8") + b"\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())