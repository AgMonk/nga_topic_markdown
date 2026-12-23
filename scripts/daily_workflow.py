#!/usr/bin/env python3
"""NGA 每日自动维护流程（供 GitHub Actions 调用，也可本地 --dry-run 预演）。

流程（目标主题 tid 默认 41437854）：
    1. 扫描 追放黑话/正文_{序号}.md，找出未登记在 目录.json 中的文件，
       按序号从小到大依次执行 add_chapter.py（发新回复并追加 目录.json）；
    2. 若 目录.json 被修改，执行 edit_toc.py 重新生成 目录.md 并编辑主楼；
    3. 若仓库内 追放黑话/未实装.md 在 48 小时内被提交修改，且其对应楼层
       48 小时内未被编辑（读取楼层 alterinfo 的 E 时间戳），执行 edit_unreleased.py；
    4. 取 目录.json 中最后一个 正文_{序号}.md，按与未实装相同的逻辑检查同步：
       楼层发布时间距今必须在 30 天内，且 md 在 48 小时内被提交修改、
       对应楼层 48 小时内未被编辑，则执行编辑；
       若第 1 步执行了发新回复操作（增加章节），则跳过本检查；
    5. 若以上发帖/编辑操作均未执行，则回查最后一个 正文_{序号}.md 与 未实装.md
       对应楼层的审核状态；若为「审核中」或「审核未通过」，编辑原楼层内容，
       在末尾追加一行：
           [size=10%]{当前时间}，卡审，编辑重新触发审核[/size]
    6. 所有发帖/编辑操作之间间隔不小于 30 秒。

鉴权与基址同 nga_post.py：
    NGA_COOKIE（GitHub Actions Secret）或 cookies.txt；
    NGA_BASE_URL 省略时自动判断本机转发 / 官方域名。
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

from check_audit import check_audit  # noqa: E402
from md2bbcode import md2bbscode  # noqa: E402
from nga_post import (  # noqa: E402
    NgaClient,
    NgaError,
    load_cookies,
    resolve_base_url,
)

DEFAULT_TID = 41437854
DEFAULT_DIR = REPO_ROOT / "追放黑话"
BEIJING = timezone(timedelta(hours=8))
WINDOW_48H = 48 * 3600
WINDOW_30D = 30 * 24 * 3600
DEFAULT_INTERVAL = 30.0

CHAPTER_RE = re.compile(r"^正文_(\d+)\.md$")
EDIT_TIMESTAMP_RE = re.compile(r"\[E(\d+)")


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


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def load_catalog(json_path: Path) -> List[Dict[str, Any]]:
    items = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(items, list):
        raise WorkflowError(f"{json_path} 不是 JSON 数组")
    return [item for item in items if isinstance(item, dict)]


def find_entry(catalog: List[Dict[str, Any]], md_name: str) -> Optional[Dict[str, Any]]:
    for item in catalog:
        if Path(str(item.get("md", ""))).name == md_name:
            return item
    return None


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


def git_last_commit_ts(path: Path) -> int:
    """取文件在 git 历史中最后一次被提交修改的时间戳（UTC epoch 秒）。"""
    rel = relative_posix(path)
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "log", "-1", "--format=%ct", "--", rel],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        print(f"[警告] git log 读取 {rel} 失败：{proc.stderr.strip()}", file=sys.stderr)
        return 0
    for token in proc.stdout.split():
        if token.isdigit():
            return int(token)
    return 0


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


def read_floor_meta(client: NgaClient, tid: int, pid: int) -> Optional[Dict[str, Any]]:
    """读取指定楼层，返回发布时间与最后编辑时间（alterinfo 的 E 时间戳，缺省用发帖时间）。"""
    payload = client.request_json(
        "GET",
        "read.php",
        query={"tid": tid, "pid": pid, "__output": 8, "__inchst": "UTF8"},
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    rows = data.get("__R")
    values = rows.values() if isinstance(rows, dict) else (rows if isinstance(rows, list) else [])
    for row in values:
        if isinstance(row, dict) and _as_int(row.get("pid"), -1) == pid:
            alterinfo = str(row.get("alterinfo") or "")
            post_ts = _as_int(row.get("postdatetimestamp"), 0)
            postdate = row.get("postdate")
            if post_ts <= 0 and isinstance(postdate, str):
                try:
                    post_ts = int(datetime.strptime(postdate, "%Y-%m-%d %H:%M").replace(tzinfo=BEIJING).timestamp())
                except ValueError:
                    post_ts = 0
            m = EDIT_TIMESTAMP_RE.search(alterinfo)
            if m:
                last_edit = int(m.group(1))
                source = "alterinfo"
            else:
                last_edit = post_ts
                source = "postdatetimestamp"
            return {
                "pid": pid,
                "type": _as_int(row.get("type"), 0),
                "post_ts": post_ts,
                "post_time": format_beijing_time(post_ts) if post_ts else None,
                "last_edit": last_edit,
                "last_edit_source": source,
                "alterinfo": alterinfo,
                "postdate": postdate,
            }
    return None


def find_last_chapter_entry(catalog: List[Dict[str, Any]]) -> Optional[Tuple[Dict[str, Any], str]]:
    """取 目录.json 中按当前顺序最后一个 正文_{序号}.md 条目。"""
    for item in reversed(catalog):
        md_name = Path(str(item.get("md", ""))).name
        if CHAPTER_RE.match(md_name):
            return item, md_name
    return None


def edit_floor_with_audit_line(
    client: NgaClient,
    tid: int,
    pid: int,
    md_path: Path,
    extra_line: str,
) -> Dict[str, Any]:
    """编辑原楼层：可整帖编辑时发送原 Markdown+追加行，只允许追加时仅提交追加行。"""
    fid = client.resolve_fid(tid)
    prep = client.prepare("modify", fid=fid, tid=tid, pid=pid)
    fid = _as_int(prep.get("fid"), fid) or fid
    server_append = _as_int(prep.get("modify_append"), 0)

    if server_append:
        content = extra_line
        append: Optional[int] = 1
    else:
        md_text = md_path.read_text(encoding="utf-8")
        content = md2bbscode(md_text).rstrip("\n") + "\n" + extra_line
        append = None

    raw_subject = prep.get("subject")
    subject = html.unescape(raw_subject) if isinstance(raw_subject, str) else ""
    result = client.send_post(
        "modify",
        fid=fid,
        tid=tid,
        pid=pid,
        content_bbcode=content,
        subject=subject,
        append=append,
    )
    result["fid"] = fid
    result["md_file"] = str(md_path)
    result["mode"] = "append" if server_append else "replace"
    return result


def format_beijing_time(ts: Optional[float] = None) -> str:
    if ts is None:
        dt = datetime.now(BEIJING)
    else:
        dt = datetime.fromtimestamp(ts, BEIJING)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="NGA 每日自动维护流程（增加章节/目录编辑/未实装编辑/审核回查）")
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
    unreleased_md = folder / "未实装.md"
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
        if not unreleased_md.is_file():
            raise WorkflowError(f"缺少 {unreleased_md}")

        base_url = resolve_base_url(args.base_url)
        cookies = load_cookies(args.cookies)
        client = NgaClient(base_url, cookies, timeout=60.0)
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

        print(f"[1/5] 目标 tid={tid}，正文章节 {len(chapter_files)} 个，目录 {len(catalog)} 项，缺失 {len(missing)} 个")
        summary["missing_chapters"] = [path.name for _, path in missing]

        added: List[str] = []
        for num, path in missing:
            rel = relative_posix(path)
            print(f"[增加章节] 序号={num} 文件={rel}")
            if dry_run:
                with spacer.write(f"add_chapter {path.name}", dry_run=True):
                    run_script(
                        "add_chapter.py",
                        ["--tid", tid, "--md", rel, "--dir", str(folder), *cookie_args, "--dry-run"],
                    )
                added.append(path.name)
            else:
                with spacer.write(f"add_chapter {path.name}"):
                    run_script(
                        "add_chapter.py",
                        ["--tid", tid, "--md", rel, "--dir", str(folder), *cookie_args],
                    )
                added.append(path.name)

        catalog_changed = bool(missing) if dry_run else (catalog_json.read_bytes() != catalog_before)
        if added:
            summary["operations"].extend(f"add_chapter:{name}" for name in added)
        summary["catalog_changed"] = catalog_changed

        if catalog_changed:
            print("[2/5] 目录.json 已变更，执行目录编辑")
            if dry_run:
                print(f"[计划] edit_toc --tid {tid} --dir {folder}")
            else:
                with spacer.write("edit_toc"):
                    run_script("edit_toc.py", ["--tid", tid, "--dir", str(folder), *cookie_args])
            summary["operations"].append("edit_toc")
        else:
            print("[2/5] 目录.json 未变更，跳过目录编辑")

        # 重新加载目录，供未实装/审核回查使用
        catalog = load_catalog(catalog_json)

        # 3) 未实装编辑
        print("[3/5] 检查 未实装.md 是否需要在 48 小时窗口内同步")
        unreleased_info: Dict[str, Any] = {"checked": False, "edited": False}
        unreleased_entry = find_entry(catalog, "未实装.md")
        if unreleased_entry is None or not str(unreleased_entry.get("pid", "")).isdigit():
            print("[未实装] 目录.json 中未找到有效条目，跳过")
            unreleased_info["reason"] = "catalog_entry_missing"
        else:
            unreleased_pid = int(unreleased_entry["pid"])
            file_ts = git_last_commit_ts(unreleased_md)
            meta = read_floor_meta(client, tid, unreleased_pid)
            unreleased_info = {
                "checked": True,
                "pid": unreleased_pid,
                "file_commit_ts": file_ts,
                "file_commit_time": format_beijing_time(file_ts) if file_ts else None,
                "floor_meta": meta,
            }
            if meta is None:
                print(f"[未实装] 未读到楼层 pid={unreleased_pid}，跳过")
                unreleased_info["reason"] = "floor_not_found"
            else:
                floor_ts = _as_int(meta.get("last_edit"), 0)
                file_recent = file_ts > 0 and (now - file_ts) <= WINDOW_48H
                floor_recent = floor_ts > 0 and (now - floor_ts) <= WINDOW_48H
                unreleased_info.update({"file_recent_48h": file_recent, "floor_recent_48h": floor_recent})
                print(
                    f"[未实装] pid={unreleased_pid} 文件最近提交={unreleased_info['file_commit_time']} "
                    f"(48h内={file_recent})，楼层最后编辑={format_beijing_time(floor_ts) if floor_ts else '未知'} "
                    f"(48h内={floor_recent})"
                )
                if file_recent and not floor_recent:
                    rel = relative_posix(unreleased_md)
                    if dry_run:
                        print(f"[计划] edit_unreleased --tid {tid} --pid {unreleased_pid} --md {rel}")
                    else:
                        with spacer.write(f"edit_unreleased pid={unreleased_pid}"):
                            run_script(
                                "edit_unreleased.py",
                                ["--tid", tid, "--pid", str(unreleased_pid), "--md", rel, *cookie_args],
                            )
                    summary["operations"].append(f"edit_unreleased:{unreleased_pid}")
                    unreleased_info["edited"] = True
                else:
                    unreleased_info["reason"] = "window_not_matched"
        summary["unreleased"] = unreleased_info

        # 4) 目录.json 最后一个正文 md 的同步检查（逻辑同未实装；楼层发布时间须在 30 天内）
        #    若第一步执行了发新回复操作（add_chapter），则跳过本检查
        print("[4/5] 检查 目录.json 最后一个正文 md 是否需要在 48 小时窗口内同步（发布时间须在 30 天内）")
        last_chapter_info: Dict[str, Any] = {"checked": False, "edited": False}
        if added:
            print("[末章] 第一步已执行发新回复操作，跳过最后一个正文 md 检查")
            last_chapter_info.update(
                {"skipped": True, "reason": "new_reply_performed", "added": list(added)}
            )
        else:
            last_chapter = find_last_chapter_entry(catalog)
            if last_chapter is None:
                print("[末章] 目录.json 中未找到正文条目，跳过")
                last_chapter_info["reason"] = "catalog_entry_missing"
            else:
                last_entry, last_md_name = last_chapter
                last_md_path = folder / last_md_name
                if not str(last_entry.get("pid", "")).isdigit():
                    print(f"[末章] {last_md_name} 缺少有效 pid，跳过")
                    last_chapter_info.update({"md": last_md_name, "reason": "invalid_pid"})
                elif not last_md_path.is_file():
                    print(f"[末章] Markdown 文件不存在：{last_md_path}，跳过")
                    last_chapter_info.update({"md": last_md_name, "reason": "file_not_found"})
                else:
                    last_pid = int(last_entry["pid"])
                    file_ts = git_last_commit_ts(last_md_path)
                    meta = read_floor_meta(client, tid, last_pid)
                    last_chapter_info = {
                        "checked": True,
                        "md": last_md_name,
                        "pid": last_pid,
                        "file_commit_ts": file_ts,
                        "file_commit_time": format_beijing_time(file_ts) if file_ts else None,
                        "floor_meta": meta,
                    }
                    if meta is None:
                        print(f"[末章] 未读到楼层 pid={last_pid}，跳过")
                        last_chapter_info["reason"] = "floor_not_found"
                    else:
                        post_ts = _as_int(meta.get("post_ts"), 0)
                        floor_ts = _as_int(meta.get("last_edit"), 0)
                        post_recent_30d = post_ts > 0 and (now - post_ts) <= WINDOW_30D
                        last_chapter_info.update(
                            {
                                "post_time": format_beijing_time(post_ts) if post_ts else None,
                                "post_recent_30d": post_recent_30d,
                            }
                        )
                        if not post_recent_30d:
                            print(
                                f"[末章] pid={last_pid} 发布时间={format_beijing_time(post_ts) if post_ts else '未知'}"
                                "，距今超过 30 天或无法判断，跳过"
                            )
                            last_chapter_info["reason"] = (
                                "post_older_than_30d" if post_ts > 0 else "post_time_unknown"
                            )
                        else:
                            file_recent = file_ts > 0 and (now - file_ts) <= WINDOW_48H
                            floor_recent = floor_ts > 0 and (now - floor_ts) <= WINDOW_48H
                            last_chapter_info.update(
                                {"file_recent_48h": file_recent, "floor_recent_48h": floor_recent}
                            )
                            print(
                                f"[末章] md={last_md_name} pid={last_pid} "
                                f"文件最近提交={last_chapter_info['file_commit_time']} (48h内={file_recent})，"
                                f"楼层最后编辑={format_beijing_time(floor_ts) if floor_ts else '未知'} "
                                f"(48h内={floor_recent})"
                            )
                            if file_recent and not floor_recent:
                                rel = relative_posix(last_md_path)
                                if dry_run:
                                    print(f"[计划] 编辑末章楼层 --tid {tid} --pid {last_pid} --md {rel}")
                                else:
                                    with spacer.write(f"edit_last_chapter {last_md_name} pid={last_pid}"):
                                        run_script(
                                            "nga_post.py",
                                            ["edit", "--tid", tid, "--pid", str(last_pid), "--md", rel, *cookie_args],
                                        )
                                summary["operations"].append(f"edit_last_chapter:{last_md_name}:{last_pid}")
                                last_chapter_info["edited"] = True
                            else:
                                last_chapter_info["reason"] = "window_not_matched"
        summary["last_chapter"] = last_chapter_info

        # 5) 审核状态回查（仅当以上发帖/编辑操作均未执行）
        if not summary["operations"]:
            print("[5/5] 未执行发帖/编辑操作，开始审核状态回查")
            targets: List[Tuple[str, Path, int]] = []
            seen_pids = set()
            candidates: List[Tuple[str, Optional[Path]]] = []
            if chapter_files:
                candidates.append((f"最后一个正文（{chapter_files[-1][1].name}）", chapter_files[-1][1]))
            candidates.append(("未实装", unreleased_md))
            for label, md_path in candidates:
                if md_path is None:
                    continue
                entry = find_entry(catalog, md_path.name)
                if entry is None or not str(entry.get("pid", "")).isdigit():
                    print(f"[审核回查] 目录.json 中未找到 {md_path.name} 的有效 pid，跳过")
                    continue
                pid = int(entry["pid"])
                if pid in seen_pids:
                    continue
                seen_pids.add(pid)
                targets.append((label, md_path, pid))

            audit_results: List[Dict[str, Any]] = []
            for label, md_path, pid in targets:
                res = check_audit(client, tid, pid)
                print(f"[审核回查] {label} pid={pid} -> {res.get('status')}（{res.get('status_label')}）")
                audit_results.append(
                    {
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
                    if dry_run:
                        print(f"[计划] 编辑 pid={pid} 并在末尾追加上述行")
                    else:
                        with spacer.write(f"audit_edit pid={pid}"):
                            edit_res = edit_floor_with_audit_line(client, tid, pid, md_path, line)
                            print(json.dumps(edit_res, ensure_ascii=False, indent=2), flush=True)
                    summary["operations"].append(f"audit_edit:{md_path.name}:{pid}")
            summary["audit_results"] = audit_results
        else:
            print(f"[5/5] 本次已执行写操作 {summary['operations']}，跳过审核状态回查")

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