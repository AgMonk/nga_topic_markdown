#!/usr/bin/env python3
"""变更同步脚本：对比 Markdown 转换出的 BBCode 与对应楼层已有内容，不一致则编辑。

处理任务（按顺序执行）：
    1. 追放黑话/未实装.md → 目录.json 中 md == "未实装.md" 的楼层；
    2. 目录.json 中按当前顺序最后一个 正文_{序号}.md → 其对应楼层；
    3. 追放黑话/目录.md → 当前主题主楼（pid=0，不检查发布时间）；
    4. 若以上同步编辑均未执行，则回查目录.md、最后一个正文与 未实装.md
       对应楼层的审核状态；最后正文回查前同样要求其发布时间在 30 天内。
       若为「审核中」或「审核未通过」，按原 md 路径重新生成 BBCode 并在末尾追加：
           [size=10%]{当前时间}，卡审，编辑重新触发审核[/size]

不再检查 48 小时修改/编辑窗口；最后一个正文章节仍需检查楼层发布时间距今在 30 天内。
其余只对比内容：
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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from md2bbcode import md2bbscode  # noqa: E402
from check_audit import check_audit  # noqa: E402
from nga_post import (  # noqa: E402
    NgaClient,
    NgaError,
    load_cookies,
    resolve_base_url,
)

DEFAULT_TID = 41437854
DEFAULT_DIR = REPO_ROOT / "追放黑话"
BEIJING = timezone(timedelta(hours=8))
WINDOW_30D = 30 * 24 * 3600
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


def read_floor(client: NgaClient, tid: int, pid: int) -> Dict[str, Any]:
    """读取指定楼层，返回接口中的楼层字段（含 content、postdate、postdatetimestamp）。"""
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
            return row
    raise SyncError(f"楼层未返回：tid={tid} pid={pid}")


def floor_post_ts(row: Dict[str, Any]) -> int:
    """楼层发布时间戳；优先 postdatetimestamp，缺省按北京时间解析 postdate。"""
    post_ts = _as_int(row.get("postdatetimestamp"), 0)
    if post_ts <= 0:
        postdate = row.get("postdate")
        if isinstance(postdate, str):
            try:
                post_ts = int(
                    datetime.strptime(postdate, "%Y-%m-%d %H:%M")
                    .replace(tzinfo=BEIJING)
                    .timestamp()
                )
            except ValueError:
                post_ts = 0
    return post_ts


def format_beijing_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def edit_floor_with_audit_line(
    client: NgaClient,
    tid: int,
    pid: int,
    md_path: Path,
    extra_line: str,
) -> Dict[str, Any]:
    """按原 md 路径重新生成完整 BBCode 并在末尾追加卡审行后编辑。"""
    fid = client.resolve_fid(tid)
    prep = client.prepare("modify", fid=fid, tid=tid, pid=pid)
    fid = _as_int(prep.get("fid"), fid) or fid

    md_text = md_path.read_text(encoding="utf-8")
    content = md2bbscode(md_text).rstrip("\n") + "\n" + extra_line

    raw_subject = prep.get("subject")
    subject = html.unescape(raw_subject) if isinstance(raw_subject, str) else ""
    result = client.send_post(
        "modify",
        fid=fid,
        tid=tid,
        pid=pid,
        content_bbcode=content,
        subject=subject,
        append=None,
    )
    result["fid"] = fid
    result["md_file"] = str(md_path)
    result["mode"] = "replace"
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="对比 BBCode 同步未实装/末章/目录，并执行审核状态回查")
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

        # 任务 3：目录.md → 当前主题主楼（pid=0，不检查发布时间）
        catalog_md_path = folder / "目录.md"
        if not catalog_md_path.is_file():
            print("[目录] 缺少 目录.md，跳过")
            summary["results"].append(
                {"task": "catalog", "md": "目录.md", "pid": 0, "action": "skip", "reason": "file_not_found"}
            )
        else:
            tasks.append(
                {
                    "task": "catalog",
                    "md": "目录.md",
                    "pid": 0,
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
            row = read_floor(client, args.tid, pid)
            existing_content = str(row.get("content") or "")

            if task["task"] == "last_chapter":
                post_ts = floor_post_ts(row)
                post_time = format_beijing_time(post_ts) if post_ts else None
                recent_30d = post_ts > 0 and (time.time() - post_ts) <= WINDOW_30D
                result.update(
                    {
                        "post_ts": post_ts,
                        "post_time": post_time,
                        "post_recent_30d": recent_30d,
                    }
                )
                if not recent_30d:
                    reason = "post_older_than_30d" if post_ts > 0 else "post_time_unknown"
                    result.update({"reason": reason})
                    print(
                        f"[{task['task']}] md={md_name} pid={pid} 发布时间={post_time or '未知'}"
                        "，距今超过 30 天或无法判断，跳过"
                    )
                    summary["results"].append(result)
                    continue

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

        # 任务 4：审核状态回查（仅当以上同步编辑均未执行）
        if not summary["operations"]:
            print("[4/4] 未执行同步编辑操作，开始审核状态回查")
            candidates: List[Tuple[str, str, Optional[Path], Optional[int]]] = []
            catalog_md = folder / "目录.md"
            if catalog_md.is_file():
                candidates.append(("catalog", "目录", catalog_md, 0))
            if last_chapter is not None:
                last_entry, last_md_name = last_chapter
                if str(last_entry.get("pid", "")).isdigit():
                    candidates.append(
                        (
                            "last_chapter",
                            f"最后一个正文（{last_md_name}）",
                            folder / last_md_name,
                            int(last_entry["pid"]),
                        )
                    )
            if unreleased_entry is not None and str(unreleased_entry.get("pid", "")).isdigit():
                candidates.append(
                    ("unreleased", "未实装", folder / "未实装.md", int(unreleased_entry["pid"]))
                )

            audit_targets: List[Tuple[str, str, Path, int]] = []
            seen_pids = set()
            for kind, label, md_path, pid in candidates:
                if pid is None or pid in seen_pids:
                    continue
                seen_pids.add(pid)
                assert md_path is not None
                if not md_path.is_file():
                    print(f"[审核回查] 缺少 {md_path}，跳过")
                    continue
                audit_targets.append((kind, label, md_path, pid))

            audit_results: List[Dict[str, Any]] = []
            for kind, label, md_path, pid in audit_targets:
                if kind == "last_chapter":
                    try:
                        row = read_floor(client, args.tid, pid)
                    except SyncError as exc:
                        print(f"[审核回查] {label} pid={pid} 读取发布时间失败，跳过：{exc}")
                        audit_results.append(
                            {
                                "kind": kind,
                                "label": label,
                                "md": md_path.name,
                                "pid": pid,
                                "action": "skip",
                                "reason": "floor_not_found",
                            }
                        )
                        continue
                    post_ts = floor_post_ts(row)
                    post_time = format_beijing_time(post_ts) if post_ts else None
                    recent_30d = post_ts > 0 and (time.time() - post_ts) <= WINDOW_30D
                    if not recent_30d:
                        reason = "post_older_than_30d" if post_ts > 0 else "post_time_unknown"
                        print(
                            f"[审核回查] {label} pid={pid} 发布时间={post_time or '未知'}"
                            "，距今超过 30 天或无法判断，跳过审核回查"
                        )
                        audit_results.append(
                            {
                                "kind": kind,
                                "label": label,
                                "md": md_path.name,
                                "pid": pid,
                                "action": "skip",
                                "reason": reason,
                                "post_time": post_time,
                                "post_recent_30d": False,
                            }
                        )
                        continue

                res = check_audit(client, args.tid, pid)
                print(f"[审核回查] {label} pid={pid} -> {res.get('status')}（{res.get('status_label')}）")
                audit_results.append(
                    {
                        "kind": kind,
                        "label": label,
                        "md": md_path.name,
                        "pid": pid,
                        "status": res.get("status"),
                        "status_label": res.get("status_label"),
                        "type": res.get("type"),
                        "matched_bits": res.get("matched_bits", []),
                    }
                )
                if res.get("status") in ("auditing", "rejected"):
                    line = (
                        f"[size=10%]{datetime.now(BEIJING).strftime('%Y-%m-%d %H:%M')}"
                        "，卡审，编辑重新触发审核[/size]"
                    )
                    print(f"[审核回查] 需触发重新审核：{line}")
                    if args.dry_run:
                        print(f"[计划] 编辑 pid={pid} 并在末尾追加上述行")
                    else:
                        with spacer.write(f"audit_edit pid={pid}"):
                            edit_res = edit_floor_with_audit_line(
                                client, args.tid, pid, md_path, line
                            )
                            print(json.dumps(edit_res, ensure_ascii=False, indent=2), flush=True)
                    summary["operations"].append(f"audit_edit:{md_path.name}:{pid}")
            summary["audit_results"] = audit_results
        else:
            print(f"[4/4] 本次已执行同步编辑 {summary['operations']}，跳过审核状态回查")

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