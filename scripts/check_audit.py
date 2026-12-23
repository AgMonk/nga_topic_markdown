#!/usr/bin/env python3
"""NGA 楼层审核状态检查（只读，仅用 Python 标准库，可在 GitHub Actions 直接运行）。

用法：
    python scripts/check_audit.py --tid 25209967
    python scripts/check_audit.py --tid 25209967 --pid 487060184
    python scripts/check_audit.py --tid 48157607 --pid 891701780

说明：
    --pid 省略（或传 0）时检查主楼；指定 pid 时检查该回复楼层。

判据（官方 common.js 的 post bit 定义，对应 read.php 返回楼层的 type 字段）：
    512     (1 << 9)  正等待审核（审核中；主楼与回复均可能出现）
    16384   (1 << 14) 正等待审核（审核中；仅主题位）
    67108864(1 << 26) 审核未通过

输出 JSON：
    status = normal     正常（未命中审核位）
             auditing   审核中（正等待审核）
             rejected   审核未通过
             not_found  接口未返回该楼层（可能不存在、已删除，或当前账号不可见）
    found=false 时无法仅凭本接口判定审核结果，status 为 not_found。

退出码：0=检查完成（无论审核状态如何）；1=请求/配置错误。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from nga_post import (  # noqa: E402
    NgaClient,
    NgaError,
    load_cookies,
    resolve_base_url,
)

# 官方 common.js PB 位表
AUDIT_PENDING_BITS: Tuple[Tuple[int, str], ...] = (
    (512, "正等待审核"),
    (16384, "正等待审核(主题)"),
)
AUDIT_REJECTED_BITS: Tuple[Tuple[int, str], ...] = (
    (67108864, "审核未通过"),
)

STATUS_LABELS = {
    "normal": "正常",
    "auditing": "审核中（正等待审核）",
    "rejected": "审核未通过",
    "not_found": "未返回该楼层（可能不存在、已删除或当前账号不可见）",
}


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
    return [r for r in values if isinstance(r, dict)]


def classify_post_type(post_type: int) -> Tuple[str, List[str]]:
    """根据楼层 type 位判定审核状态，返回 (status, 命中的位说明)。"""
    rejected = [f"{name}({bit})" for bit, name in AUDIT_REJECTED_BITS if post_type & bit]
    if rejected:
        # 同时带审核中与未通过位时以未通过为准
        pending = [f"{name}({bit})" for bit, name in AUDIT_PENDING_BITS if post_type & bit]
        return "rejected", rejected + pending
    pending = [f"{name}({bit})" for bit, name in AUDIT_PENDING_BITS if post_type & bit]
    if pending:
        return "auditing", pending
    return "normal", []


def check_audit(client: NgaClient, tid: int, pid: Optional[int] = None) -> Dict[str, Any]:
    """读取指定 tid/pid 楼层并判定审核状态。pid 省略或为 0 时检查主楼。"""
    target_pid = _as_int(pid) if pid is not None else 0
    query: Dict[str, Any] = {"__output": 8, "__inchst": "UTF8", "tid": tid}
    if target_pid:
        query["pid"] = target_pid

    payload = client.request_json("GET", "read.php", query=query)
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        err = payload.get("error") if isinstance(payload, dict) else None
        raise NgaError(f"读取主题 tid={tid} 失败：{err if err is not None else payload}")

    topic = data.get("__T") if isinstance(data.get("__T"), dict) else {}
    rows = _iter_rows(data)

    target_row: Optional[Dict[str, Any]] = None
    if target_pid:
        for row in rows:
            if _as_int(row.get("pid"), -1) == target_pid:
                target_row = row
                break
    else:
        for row in rows:
            if _as_int(row.get("pid"), -1) == 0:
                target_row = row
                break
        if target_row is None:
            for row in rows:
                if _as_int(row.get("lou"), -1) == 0:
                    target_row = row
                    break

    result: Dict[str, Any] = {
        "tid": tid,
        "pid": target_pid,
        "is_main_floor": target_pid == 0,
        "found": target_row is not None,
        "status": "not_found",
        "status_label": STATUS_LABELS["not_found"],
        "type": None,
        "type_hex": None,
        "matched_bits": [],
        "topic_type": _as_int(topic.get("type"), 0) if topic else None,
        "subject": topic.get("subject") if topic else None,
    }

    if target_row is not None:
        post_type = _as_int(target_row.get("type"), 0)
        status, matched = classify_post_type(post_type)
        result.update(
            {
                "status": status,
                "status_label": STATUS_LABELS[status],
                "type": post_type,
                "type_hex": f"0x{post_type:X}",
                "matched_bits": matched,
                "subject": target_row.get("subject", topic.get("subject")),
                "author": target_row.get("author") or target_row.get("username"),
                "pid": _as_int(target_row.get("pid"), target_pid),
            }
        )
        return result

    # 主楼未被返回时，topic 自身 type 仍可能带审核位，可作为兜底参考
    if target_pid == 0 and topic:
        topic_type = _as_int(topic.get("type"), 0)
        status, matched = classify_post_type(topic_type)
        if status != "normal":
            result.update(
                {
                    "status": status,
                    "status_label": STATUS_LABELS[status],
                    "type": topic_type,
                    "type_hex": f"0x{topic_type:X}",
                    "matched_bits": matched,
                    "note": "楼层行未返回，依据 __T.type 判定",
                }
            )
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="检查 NGA 楼层审核状态（审核中 / 审核未通过）")
    parser.add_argument("--tid", type=int, required=True, help="主题 tid")
    parser.add_argument("--pid", type=int, default=None, help="楼层 pid（省略或 0 表示主楼）")
    parser.add_argument(
        "--cookies",
        default=None,
        metavar="FILE",
        help="Cookie 文件路径（默认读环境变量 NGA_COOKIE 或仓库根目录 cookies.txt）",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="请求基址：本机转发 http://127.0.0.1:20635/api 或官方 https://bbs.nga.cn（省略时自动选择）",
    )
    parser.add_argument("--timeout", type=float, default=60.0, help="请求超时秒数（默认 60）")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        base_url = resolve_base_url(args.base_url)
        cookies = load_cookies(args.cookies)
        client = NgaClient(base_url, cookies, timeout=args.timeout)
        result = check_audit(client, args.tid, args.pid)
        result["base_url"] = base_url
        sys.stdout.buffer.write(
            json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        )
        return 0
    except NgaError as exc:
        err = {"ok": False, "error": str(exc)}
        sys.stderr.buffer.write(
            json.dumps(err, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())