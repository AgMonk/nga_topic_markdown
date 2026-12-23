#!/usr/bin/env python3
"""增加章节脚本：把指定 md 作为新回复发到指定 tid，成功后追加进 目录.json。

流程：
    1. 读取 --md 指定的 Markdown 文件，转换为 BBCode；
    2. 先检查 目录.json 是否已有该 md 的条目，有则直接跳过；
    3. 再用「只看自己」模式（read.php?authorid=<当前uid>）从最后一页、页内倒序
       扫描自己在目标主题中的回复；若找到未登记且标题（楼层首个 [h] 标题）与目标
       md 首个 `# 标题` 一致的楼层，则视为上次已发送成功但未登记，直接把该 pid
       追加进 目录.json，跳过发帖；
    4. 仍未找到时，向 --tid 指定的主题发送新回复（post.php prepare(action=reply) + sendPost）；
    5. 回复成功 → 从响应跳转地址解析出新楼层的 pid；
    6. 按现有格式向 <目录>/目录.json 末尾追加 {"title", "pid", "md"}，
       并立即按 目录.json + 目录头.md 重新生成 目录.md，保证两者始终同步：
         title：优先 --title，否则取 md 第一个 `# 标题`；
         pid  ：复用楼层的 pid 或回复响应解析出的 pid；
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
import html
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from md2bbcode import md2bbscode  # noqa: E402
from edit_toc import build_catalog_md  # noqa: E402
from nga_post import (  # noqa: E402
    NgaClient,
    NgaError,
    do_reply,
    load_cookies,
    resolve_base_url,
)

HEADING_RE = re.compile(r"^#\s+(.+?)(?:\s+#+)?\s*$")
HEADING_BLOCK_RE = re.compile(r"\[h\](.*?)\[/h\]", re.I | re.S)
BBCODE_TAG_RE = re.compile(r"\[/?[a-z0-9]+(?:=[^\]]*)?\]", re.I)


def extract_title(md_text: str) -> Optional[str]:
    for line in md_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        m = HEADING_RE.match(line.strip())
        if m:
            title = m.group(1).strip()
            if title:
                return title
    return None


def append_entry(json_path: Path, entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    folder = json_path.parent
    header_path = folder / "目录头.md"
    catalog_md_path = folder / "目录.md"
    if not header_path.is_file():
        raise NgaError(f"缺少 {header_path}，无法同步生成 目录.md")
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
    # 先确认能生成合法目录，再写入 目录.json 与 目录.md
    md_text = build_catalog_md(header_path.read_text(encoding="utf-8"), items)
    json_path.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    catalog_md_path.write_text(md_text, encoding="utf-8", newline="\n")
    return items


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _iter_rows(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = data.get("__R")
    if isinstance(rows, dict):
        values = rows.values()
    elif isinstance(rows, list):
        values = rows
    else:
        values = []
    return [row for row in values if isinstance(row, dict)]


def find_catalog_entry(items: List[Dict[str, Any]], md_name: str) -> Optional[Dict[str, Any]]:
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        if Path(str(item.get("md", ""))).name != md_name:
            continue
        if str(item.get("pid", "")).isdigit():
            return item
    return None


def resolve_self_uid(client: NgaClient, tid: int) -> int:
    """获取当前登录账号 uid，用于 read.php 的「只看自己」authorid 过滤。"""
    uid = _as_int(getattr(client, "uid", ""), 0)
    if uid > 0:
        return uid
    payload = client.request_json(
        "GET",
        "read.php",
        query={"tid": tid, "__output": 8, "__inchst": "UTF8"},
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    cu = data.get("__CU") if isinstance(data, dict) else None
    uid = _as_int(cu.get("uid"), 0) if isinstance(cu, dict) else 0
    if uid <= 0:
        raise NgaError("无法获取当前登录账号 uid，不能执行「只看自己」楼层恢复扫描")
    return uid


def fetch_own_replies_newest_first(client: NgaClient, tid: int, uid: int) -> List[Dict[str, Any]]:
    """用 authorid（只看自己）从最后一页、页内倒序读取自己的楼层（最新在前）。"""
    def fetch_page(page: Any) -> Dict[str, Any]:
        query: Dict[str, Any] = {
            "tid": tid,
            "authorid": uid,
            "__output": 8,
            "__inchst": "UTF8",
        }
        if page is not None:
            query["page"] = page
        payload = client.request_json("GET", "read.php", query=query)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise NgaError(f"读取「只看自己」楼层失败：tid={tid} page={page}")
        return data

    last_data = fetch_page("e")
    raw_page = last_data.get("__PAGE")
    if isinstance(raw_page, dict):
        last_page = _as_int(raw_page.get("total") or raw_page.get("page") or 1, 1)
    else:
        last_page = _as_int(raw_page, 1)
    if last_page < 1:
        last_page = 1

    rows: List[Dict[str, Any]] = []
    for page_num in range(last_page, 0, -1):
        page_data = last_data if page_num == last_page else fetch_page(page_num)
        for row in reversed(_iter_rows(page_data)):
            rows.append(row)
    return rows


def normalize_title(text: str) -> str:
    s = html.unescape(text or "")
    s = BBCODE_TAG_RE.sub("", s)
    s = s.replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", " ", s).strip()


def extract_reply_title(content: str) -> Optional[str]:
    """提取楼层 BBCode 中第一个 [h] 标题的纯文本。"""
    m = HEADING_BLOCK_RE.search(content or "")
    if not m:
        return None
    title = normalize_title(m.group(1))
    return title or None


def find_unregistered_reply(
    client: NgaClient,
    tid: int,
    target_title: str,
    catalog: List[Dict[str, Any]],
) -> Optional[Tuple[int, Dict[str, Any]]]:
    """用「只看自己」从后往前扫描未登记楼层，返回标题匹配的 (pid, row)。"""
    uid = resolve_self_uid(client, tid)
    own_rows = fetch_own_replies_newest_first(client, tid, uid)
    catalog_pids = {
        _as_int(item.get("pid"), -1)
        for item in catalog
        if isinstance(item, dict) and str(item.get("pid", "")).isdigit()
    }
    normalized_target = normalize_title(target_title)
    if not normalized_target:
        return None
    for row in own_rows:
        pid = _as_int(row.get("pid"), 0)
        if pid <= 0 or pid in catalog_pids:
            continue
        raw_author = row.get("authorid")
        if raw_author not in (None, "") and _as_int(raw_author, -1) != uid:
            continue
        content = str(row.get("content") or "")
        if extract_reply_title(content) == normalized_target:
            return pid, row
    return None


def build_result(
    *,
    tid: int,
    md_name: str,
    title: str,
    entry: Dict[str, Any],
    items: List[Dict[str, Any]],
    json_path: Path,
    base_url: str,
    reused: bool,
    reason: Optional[str],
    url: str = "",
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "ok": True,
        "action": "add_chapter",
        "tid": tid,
        "pid": entry["pid"],
        "url": url,
        "reused": reused,
        "entry": entry,
        "catalog_json": str(json_path),
        "catalog_md": str(json_path.parent / "目录.md"),
        "entries": len(items),
        "next": f"python scripts/edit_toc.py --tid {tid}",
        "base_url": base_url,
    }
    if reason:
        result["reason"] = reason
    return result


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="发布新章节回复并追加 目录.json（先做只看自己恢复扫描）")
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
        items = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(items, list):
            raise NgaError(f"{json_path} 不是 JSON 数组")

        # 0) 目录.json 已有该 md 条目：直接跳过，避免重复发帖
        existing_entry = find_catalog_entry(items, md_name)
        if existing_entry is not None:
            entry = {
                "title": str(existing_entry.get("title") or title),
                "pid": int(existing_entry["pid"]),
                "md": md_name,
            }
            result = build_result(
                tid=args.tid,
                md_name=md_name,
                title=title,
                entry=entry,
                items=items,
                json_path=json_path,
                base_url="",
                reused=True,
                reason="already_in_catalog",
            )
            result["dry_run"] = args.dry_run
            result["existing_entries"] = len(items)
            sys.stdout.buffer.write(
                json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
            )
            return 0

        base_url = resolve_base_url(args.base_url)
        if not args.dry_run and not (folder / "目录头.md").is_file():
            raise NgaError(f"缺少 {folder / '目录头.md'}，无法同步生成 目录.md")
        client = NgaClient(base_url, load_cookies(args.cookies), timeout=args.timeout)

        # 1) 只看自己：按标题从后往前找回已发送成功但未登记的楼层
        target_title = extract_reply_title(bbcode) or normalize_title(title)
        matched = find_unregistered_reply(client, args.tid, target_title, items)
        if matched is not None:
            matched_pid, _row = matched
            entry = {"title": title, "pid": matched_pid, "md": md_name}
            if args.dry_run:
                result = {
                    "ok": True,
                    "dry_run": True,
                    "action": "add_chapter",
                    "tid": args.tid,
                    "pid": matched_pid,
                    "reused": True,
                    "reason": "existing_reply_found",
                    "title": title,
                    "md": md_name,
                    "entry_preview": entry,
                    "existing_entries": len(items),
                    "bbcode": bbcode,
                    "base_url": base_url,
                }
                sys.stdout.buffer.write(
                    json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
                )
                return 0
            items = append_entry(json_path, entry)
            result = build_result(
                tid=args.tid,
                md_name=md_name,
                title=title,
                entry=entry,
                items=items,
                json_path=json_path,
                base_url=base_url,
                reused=True,
                reason="existing_reply_found",
            )
            sys.stdout.buffer.write(
                json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
            )
            return 0

        if args.dry_run:
            result = {
                "ok": True,
                "dry_run": True,
                "action": "add_chapter",
                "tid": args.tid,
                "reused": False,
                "recovery_checked": True,
                "title": title,
                "md": md_name,
                "entry_preview": {"title": title, "pid": "<new pid>", "md": md_name},
                "existing_entries": len(items),
                "bbcode": bbcode,
                "base_url": base_url,
            }
            sys.stdout.buffer.write(
                json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
            )
            return 0

        # 2) 发新回复
        reply = do_reply(client, tid=args.tid, content_bbcode=bbcode, fid=args.fid)
        reply_pid = int(reply.get("pid") or 0)
        if reply_pid <= 0:
            raise NgaError(f"回复已提交但响应中未解析到 pid：{json.dumps(reply, ensure_ascii=False)}")

        # 3) 追加 目录.json
        entry = {"title": title, "pid": reply_pid, "md": md_name}
        items = append_entry(json_path, entry)

        result = build_result(
            tid=args.tid,
            md_name=md_name,
            title=title,
            entry=entry,
            items=items,
            json_path=json_path,
            base_url=base_url,
            reused=False,
            reason=None,
            url=reply.get("url", ""),
        )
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