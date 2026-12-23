#!/usr/bin/env python3
"""NGA 每日自动维护流程（供 GitHub Actions 调用，也可本地 --dry-run 预演）。

主流程（目标主题 tid 默认 41437854）：
    1. 扫描 追放黑话/正文_{序号}.md，找出未登记在 目录.json 中的文件；
    2. 缺失章节按序号从小到大依次执行 add_chapter.py（发新回复并追加 目录.json）；
       add_chapter.py 内部会先用「只看自己」模式从后往前检查是否已有之前发送成功
       但未登记的对应楼层（按 md 首个 `# 标题` 匹配），有则直接补写 目录.json、跳过发帖；
    3. 若 目录.json 被修改，仅在本地重新生成 目录.md（不编辑 NGA 主楼）；
    4. 所有发帖操作之间间隔不小于 30 秒。

未实装与最后一个正文章节的内容同步、审核状态回查由同步流程处理：
    scripts/sync_changed_floors.py。

鉴权与基址同 nga_post.py：
    NGA_COOKIE（GitHub Actions Secret）或 cookies.txt；
    NGA_BASE_URL 省略时自动判断本机转发 / 官方域名。
"""
from __future__ import annotations

import argparse
import contextlib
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

from edit_toc import build_catalog_md  # noqa: E402
from nga_post import NgaError, resolve_base_url  # noqa: E402

DEFAULT_TID = 41437854
DEFAULT_DIR = REPO_ROOT / "追放黑话"
BEIJING = timezone(timedelta(hours=8))
DEFAULT_INTERVAL = 30.0

CHAPTER_RE = re.compile(r"^正文_(\d+)\.md$")


class WorkflowError(Exception):
    """流程执行错误。"""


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


def load_catalog(json_path: Path) -> List[Dict[str, Any]]:
    items = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(items, list):
        raise WorkflowError(f"{json_path} 不是 JSON 数组")
    return [item for item in items if isinstance(item, dict)]


def find_chapter_files(folder: Path) -> List[Tuple[int, Path]]:
    out: List[Tuple[int, Path]] = []
    for path in folder.iterdir():
        if not path.is_file():
            continue
        m = CHAPTER_RE.match(path.name)
        if m:
            out.append((int(m.group(1)), path))
    out.sort(key=lambda pair: pair[0])
    return out


def relative_posix(path: Path) -> str:
    return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()


def run_script(script_name: str, script_args: List[str]) -> Any:
    cmd = [sys.executable, str(SCRIPT_DIR / script_name), *[str(a) for a in script_args]]
    print("$ " + " ".join(cmd), flush=True)
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
    )
    out = proc.stdout.decode("utf-8", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace")
    if out.strip():
        print(out.rstrip(), flush=True)
    if err.strip():
        print(err.rstrip(), file=sys.stderr, flush=True)
    if proc.returncode != 0:
        raise WorkflowError(f"{script_name} 执行失败（exit {proc.returncode}）")
    try:
        return json.loads(out) if out.strip() else None
    except json.JSONDecodeError:
        return None


def format_beijing_time(ts: Optional[float] = None) -> str:
    if ts is None:
        dt = datetime.now(BEIJING)
    else:
        dt = datetime.fromtimestamp(ts, BEIJING)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="NGA 每日自动维护主流程（增加章节 + 本地更新目录.md，不编辑主楼）")
    parser.add_argument("--tid", type=int, default=DEFAULT_TID, help=f"目标主题 tid（默认 {DEFAULT_TID}）")
    parser.add_argument("--dir", default=str(DEFAULT_DIR), help="目录与章节 Markdown 所在文件夹（默认 追放黑话）")
    parser.add_argument("--cookies", default=None, metavar="FILE", help="Cookie 文件路径（默认 NGA_COOKIE 或 cookies.txt）")
    parser.add_argument("--base-url", default=None, help="请求基址（省略时自动判断本机转发/官方域名）")
    parser.add_argument("--min-interval", type=float, default=DEFAULT_INTERVAL, help="发帖/编辑操作最小间隔秒数（默认 30）")
    parser.add_argument("--now", type=int, default=None, help="调试用：覆盖当前 Unix 时间戳")
    parser.add_argument("--dry-run", action="store_true", help="只预演和打印，不发帖/不编辑/不改仓库文件")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    folder = Path(args.dir)
    if not folder.is_absolute():
        folder = REPO_ROOT / folder
    catalog_json = folder / "目录.json"
    header_md = folder / "目录头.md"
    catalog_md = folder / "目录.md"
    tid = args.tid
    now = float(args.now) if args.now else time.time()
    dry_run = args.dry_run

    summary: Dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "tid": tid,
        "now_beijing": format_beijing_time(now),
        "operations": [],
    }

    try:
        if not catalog_json.is_file():
            raise WorkflowError(f"缺少 {catalog_json}")

        base_url = resolve_base_url(args.base_url)
        spacer = Spacer(args.min_interval)
        cookie_args: List[str] = []
        if args.cookies:
            cookie_args += ["--cookies", args.cookies]
        if args.base_url:
            cookie_args += ["--base-url", args.base_url]

        catalog_before = catalog_json.read_bytes()
        catalog = load_catalog(catalog_json)
        chapter_files = find_chapter_files(folder)
        catalog_mds = {Path(str(item.get("md", ""))).name for item in catalog}
        missing = [(num, path) for num, path in chapter_files if path.name not in catalog_mds]
        had_missing = bool(missing)

        print(f"[1/2] 目标 tid={tid}，正文章节 {len(chapter_files)} 个，目录 {len(catalog)} 项，缺失 {len(missing)} 个")
        summary["missing_chapters"] = [path.name for _, path in missing]

        recovered: List[Dict[str, Any]] = []
        added: List[str] = []
        for num, path in missing:
            rel = relative_posix(path)
            print(f"[增加章节] 序号={num} 文件={rel}")
            if dry_run:
                with spacer.write(f"add_chapter {path.name}", dry_run=True):
                    result = run_script(
                        "add_chapter.py",
                        ["--tid", tid, "--md", rel, "--dir", str(folder), *cookie_args, "--dry-run"],
                    )
            else:
                with spacer.write(f"add_chapter {path.name}"):
                    result = run_script(
                        "add_chapter.py",
                        ["--tid", tid, "--md", rel, "--dir", str(folder), *cookie_args],
                    )
            if isinstance(result, dict) and result.get("reused"):
                entry = result.get("entry") or result.get("entry_preview") or {}
                recovered.append(
                    {
                        "title": entry.get("title", ""),
                        "pid": result.get("pid") or entry.get("pid"),
                        "md": path.name,
                    }
                )
                print(
                    f"[恢复未登记楼层] md={path.name} -> pid={result.get('pid') or entry.get('pid')} "
                    f"标题={entry.get('title', '')}",
                    flush=True,
                )
            else:
                added.append(path.name)
        if recovered:
            summary["recovered_chapters"] = recovered

        catalog_changed = had_missing if dry_run else (catalog_json.read_bytes() != catalog_before)
        if added:
            summary["operations"].extend(f"add_chapter:{name}" for name in added)
        summary["catalog_changed"] = catalog_changed

        if not header_md.is_file():
            raise WorkflowError(f"缺少 {header_md}")
        current_items = load_catalog(catalog_json)
        if current_items:
            desired_md_text = build_catalog_md(header_md.read_text(encoding="utf-8"), current_items)
            existing_md_text = catalog_md.read_text(encoding="utf-8") if catalog_md.is_file() else None
            md_out_of_sync = existing_md_text != desired_md_text
            if dry_run:
                if catalog_changed or md_out_of_sync:
                    print("[2/2] 目录.json 已变更或 目录.md 不同步，计划重新生成 目录.md（不编辑 NGA 主楼）")
                    print(f"[计划] 根据 目录.json + 目录头.md 写入 {catalog_md}")
                else:
                    print("[2/2] 目录.json 与 目录.md 一致，跳过目录更新")
            elif md_out_of_sync:
                catalog_md.write_text(desired_md_text, encoding="utf-8", newline="\n")
                summary["catalog_md_updated"] = True
                print("[2/2] 目录.md 与 目录.json 不一致，已重新生成同步（不编辑 NGA 主楼，仅提交仓库改动）")
            elif catalog_changed:
                print("[2/2] 目录.json 已变更，目录.md 已同步（不编辑 NGA 主楼，仅提交仓库改动）")
            else:
                print("[2/2] 目录.json 与 目录.md 一致，跳过目录更新")
        else:
            print("[2/2] 目录.json 为空，跳过目录更新")

        summary["base_url"] = base_url
        sys.stdout.buffer.write(
            json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        )
        return 0
    except (WorkflowError, NgaError, OSError, json.JSONDecodeError) as exc:
        err = {"ok": False, "dry_run": dry_run, "tid": tid, "error": str(exc), "operations": summary.get("operations", [])}
        sys.stderr.buffer.write(json.dumps(err, ensure_ascii=False, indent=2).encode("utf-8") + b"\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())