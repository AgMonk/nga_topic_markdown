#!/usr/bin/env python3
"""NGA 发回复 / 编辑楼层脚本（仅用 Python 标准库，可在 GitHub Actions 直接运行）。

子命令：
    reply  --tid <TID> --md <FILE.md>                在指定主题发布新回复（Markdown 先转 BBCode）
    edit   --tid <TID> --pid <PID> --md <FILE.md>    编辑指定主题的指定楼层（Markdown 先转 BBCode）

基址自动适配（也可用 --base-url 或环境变量 NGA_BASE_URL 强制指定）：
    本机转发（nginx 反代）：http://127.0.0.1:20635/api
        —— 本机健康检查 /__nga_health 可达时自动选用；
    官方域名：https://bbs.nga.cn
        —— 本机转发不可达（如 GitHub Actions 环境）时自动选用。

鉴权（Cookie 三元组 ngaPassportUid / ngaPassportUrlencodedUname / ngaPassportCid）：
    --cookies <cookies.txt>      读取本地 Cookie 文件
    环境变量 NGA_COOKIE          完整 Cookie 字符串（GitHub Actions 走 secret 注入，推荐）
    环境变量 NGA_UID / NGA_UID 等 分开提供（NGA_UID、NGA_UNAME、NGA_CID）
    默认回退：仓库根目录 cookies.txt
    —— 本机代理模式下发 X-Nga-Account（由 nginx 组装上游 Cookie）；官方域名模式下发 Cookie。

其它：
    --raw       输入内容已是 BBCode，不再做 Markdown 转换
    --dry-run   只做转换并打印结果，不发任何写请求

用法示例：
    python scripts/nga_post.py reply --tid 41437854 --md 追放黑话/正文_11.md
    python scripts/nga_post.py edit  --tid 41437854 --pid 810593894 --md 追放黑话/正文_1.md
    python scripts/nga_post.py reply --tid 41437854 --md a.md --base-url https://bbs.nga.cn --dry-run
"""
from __future__ import annotations

import argparse
import gzip
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from md2bbcode import md2bbscode  # noqa: E402

LOCAL_PROXY_BASE = "http://127.0.0.1:20635/api"
LOCAL_HEALTH_URL = "http://127.0.0.1:20635/__nga_health"
OFFICIAL_BASE = "https://bbs.nga.cn"

USER_AGENT = "NGA_WP_JW"
REFERER = "https://bbs.nga.cn/"

COOKIE_UID = "ngaPassportUid"
COOKIE_UNAME = "ngaPassportUrlencodedUname"
COOKIE_CID = "ngaPassportCid"


class NgaError(Exception):
    """NGA 接口/配置错误。"""


# ========== GBK 安全转义 ==========


def is_gbk_encodable(ch: str) -> bool:
    """字符能否无损编码为 GBK（逐字符 encode→decode 往返校验）。"""
    try:
        return ch.encode("gbk").decode("gbk") == ch
    except UnicodeError:
        return False


def encode_not_gbk(text: str) -> str:
    """把 GBK 字符集外的字符替换为 `&#<十进制码点>;` 实体。

    对齐 NGA-WEB-VITE `utils/gbkSafe.ts` / Kotlin `GbkSafe.encodeNotGbk`：
    服务端按 GBK 存储，GBK 外字符（emoji 等）直发会导致转码失败并误报
    `2048:内容过短或过长(6~65530 byte)`。
    """
    out: Optional[List[str]] = None
    for i, ch in enumerate(text):
        cp = ord(ch)
        if not is_gbk_encodable(ch):
            if out is None:
                out = [text[:i]]
            out.append(f"&#{cp};")
        elif out is not None:
            out.append(ch)
    return text if out is None else "".join(out)


def gbk_submit_bytes(text: str) -> int:
    """按 GBK 提交口径估算 post_content 字节数（GBK 外字符按实体 ASCII 计）。"""
    total = 0
    for ch in text:
        cp = ord(ch)
        if cp <= 0x7F:
            total += 1
        elif is_gbk_encodable(ch):
            total += 2
        else:
            total += len(f"&#{cp};")
    return total


MENTION_RE = re.compile(r"\[@([^\]\r\n]{2,30}?)\]")


def extract_mention(content: str) -> Optional[str]:
    """提取 `[@用户名]`，去重保序、最多 5 个，tab 拼接（官方 post.js 规则）。"""
    names: List[str] = []
    for m in MENTION_RE.finditer(content):
        name = m.group(1).strip()
        if name and name not in names:
            names.append(name)
        if len(names) >= 5:
            break
    return "\t".join(names) if names else None


# ========== Cookie 解析 ==========


def parse_cookie_string(raw: str) -> Dict[str, str]:
    """从 Cookie 字符串（`k=v; k=v`，也兼容换行/制表分隔）提取三元组。"""
    cookies: Dict[str, str] = {}
    for m in re.finditer(r"([A-Za-z0-9_]+)=([^\s;]+)", raw):
        key, value = m.group(1), m.group(2)
        if key in (COOKIE_UID, COOKIE_UNAME, COOKIE_CID):
            cookies[key] = value
    return cookies


def load_cookies(cookies_path: Optional[str]) -> Dict[str, str]:
    raw: Optional[str] = None
    if cookies_path:
        path = Path(cookies_path)
        if not path.is_file():
            raise NgaError(f"Cookie 文件不存在: {cookies_path}")
        raw = path.read_text(encoding="utf-8", errors="ignore")
    elif os.environ.get("NGA_COOKIE"):
        raw = os.environ["NGA_COOKIE"]

    cookies: Dict[str, str]
    if raw is not None:
        cookies = parse_cookie_string(raw)
    else:
        cookies = {}
        uid = os.environ.get("NGA_UID", "").strip()
        uname = os.environ.get("NGA_UNAME", "").strip()
        cid = os.environ.get("NGA_CID", "").strip()
        if uid:
            cookies[COOKIE_UID] = uid
        if uname:
            cookies[COOKIE_UNAME] = uname
        if cid:
            cookies[COOKIE_CID] = cid
        if not cookies:
            default_path = Path(__file__).resolve().parent.parent / "cookies.txt"
            if default_path.is_file():
                cookies = parse_cookie_string(
                    default_path.read_text(encoding="utf-8", errors="ignore")
                )

    if not cookies.get(COOKIE_UID) or not cookies.get(COOKIE_CID):
        raise NgaError(
            "缺少 NGA 登录 Cookie：请用 --cookies 指定文件，或设置环境变量 "
            "NGA_COOKIE（完整 Cookie 字符串）/ NGA_UID + NGA_CID"
        )
    return cookies


# ========== 基址选择 ==========


def _is_local_proxy(base_url: str) -> bool:
    host = (urllib.parse.urlparse(base_url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _local_proxy_alive(timeout: float = 1.5) -> bool:
    try:
        req = urllib.request.Request(LOCAL_HEALTH_URL, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def resolve_base_url(explicit: Optional[str]) -> str:
    if explicit:
        return explicit.rstrip("/")
    env = os.environ.get("NGA_BASE_URL", "").strip()
    if env:
        return env.rstrip("/")
    if _local_proxy_alive():
        return LOCAL_PROXY_BASE
    return OFFICIAL_BASE


# ========== JSON 解析（兼容 JS 变量包裹与裸键） ==========


def _strip_js_var_store(text: str) -> str:
    """剥离 `window.script_muti_get_var_store=...` 包裹（含 HTML 包裹形态）。"""
    marker = "window.script_muti_get_var_store"
    at = text.find(marker)
    if at < 0:
        return text.strip()
    eq = text.find("=", at + len(marker))
    if eq < 0:
        return text.strip()
    i = eq + 1
    n = len(text)
    while i < n and text[i].isspace():
        i += 1
    if i >= n or text[i] not in "{[":
        return text.strip()
    start = i
    depth = 0
    quote: Optional[str] = None
    escaped = False
    while i < n:
        ch = text[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
        i += 1
    return text[start:]


def _quote_bare_keys(text: str) -> str:
    """给 JS 对象字面量中的裸键补双引号（跳过字符串字面量内部）。"""
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ('"', "'"):
            quote = ch
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == quote:
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i = j
            continue
        if ch in "{,":
            j = i + 1
            while j < n and text[j].isspace():
                j += 1
            key_start = j
            if j < n and (text[j].isalnum() or text[j] in "_$"):
                while j < n and (text[j].isalnum() or text[j] in "_$"):
                    j += 1
                key = text[key_start:j]
                k = j
                while k < n and text[k].isspace():
                    k += 1
                if k < n and text[k] == ":":
                    out.append(ch + text[i + 1 : key_start] + f'"{key}"')
                    i = j
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def parse_loose_json(text: str) -> Any:
    body = _strip_js_var_store(text).replace("\t", "\\t")
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return json.loads(_quote_bare_keys(body))


def _error_text(err: Any) -> str:
    if isinstance(err, str):
        return err
    if isinstance(err, list):
        return str(err[0]) if err else str(err)
    if isinstance(err, dict):
        first = err.get("0")
        if first not in (None, ""):
            return str(first)
        msg = err.get("__MESSAGE")
        if isinstance(msg, str):
            return msg
        if isinstance(msg, list) and len(msg) > 1 and msg[1]:
            return str(msg[1])
        if isinstance(msg, dict):
            return str(msg.get("1") or msg)
    return json.dumps(err, ensure_ascii=False)


def _normalize_message(msg: Any) -> Optional[List[str]]:
    """把 `__MESSAGE`（数组或 `{"0":..,"1":..}` 对象）归一为字符串列表。"""
    if isinstance(msg, list):
        return ["" if x is None else str(x) for x in msg]
    if isinstance(msg, dict):
        def _key(item: Tuple[str, Any]) -> Tuple[int, str]:
            k = str(item[0])
            return (int(k), k) if k.lstrip("-").isdigit() else (10**9, k)

        return ["" if v is None else str(v) for _, v in sorted(msg.items(), key=_key)]
    if isinstance(msg, str):
        return [msg]
    return None


def _is_error_code(value: str) -> bool:
    return value not in ("", "0")


# ========== 客户端 ==========


class NgaClient:
    def __init__(self, base_url: str, cookies: Dict[str, str], timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self.uid = cookies.get(COOKIE_UID, "")
        self.uname = cookies.get(COOKIE_UNAME, "")
        self.cid = cookies.get(COOKIE_CID, "")
        self.timeout = timeout

    # ----- 请求头 -----

    def _headers(self) -> Dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Referer": REFERER,
            "Accept": "application/json, text/plain, */*",
            "Accept-Encoding": "gzip",
        }
        cookie_parts = [f"{COOKIE_UID}={self.uid}"]
        if self.uname:
            cookie_parts.append(f"{COOKIE_UNAME}={self.uname}")
        cookie_parts.append(f"{COOKIE_CID}={self.cid}")
        headers["Cookie"] = "; ".join(cookie_parts)

        # 本机 nginx 按 X-Nga-Account 组装上游 Cookie；官方域名下该头被忽略
        account: Dict[str, str] = {"uid": self.uid, "cid": self.cid}
        if self.uname:
            account["uname"] = self.uname
        headers["X-Nga-Account"] = json.dumps(account, ensure_ascii=False, separators=(",", ":"))
        return headers

    # ----- 底层 HTTP -----

    def _open(self, method: str, url: str, body: Optional[Dict[str, Any]] = None) -> Tuple[int, Any, bytes]:
        headers = self._headers()
        data: Optional[bytes] = None
        if body is not None:
            pairs = [(k, str(v)) for k, v in body.items() if v is not None and str(v) != ""]
            data = urllib.parse.urlencode(pairs).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                resp_headers = resp.headers
                if (resp_headers.get("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return resp.status, resp_headers, raw
        except urllib.error.HTTPError as e:
            raw = e.read() if e.fp is not None else b""
            if (e.headers.get("Content-Encoding") or "").lower() == "gzip" and raw:
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            return e.code, e.headers, raw
        except urllib.error.URLError as e:
            raise NgaError(f"网络请求失败（{url}）：{e.reason}") from e

    def request_json(
        self,
        method: str,
        path: str,
        query: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        if query:
            pairs = [(k, str(v)) for k, v in query.items() if v is not None and str(v) != ""]
            if pairs:
                url += "?" + urllib.parse.urlencode(pairs)

        status, headers, raw = self._open(method, url, body)
        if not raw:
            raise NgaError(f"空响应（HTTP {status}，{url}）")

        ct = headers.get("Content-Type", "") or ""
        m = re.search(r"charset=([\w-]+)", ct, re.I)
        cs = m.group(1).lower() if m else ""
        primary = "utf-8" if "utf" in cs else "gb18030"
        fallback = "utf-8" if primary == "gb18030" else "gb18030"

        last_exc: Optional[Exception] = None
        for enc in (primary, fallback):
            try:
                text = raw.decode(enc)
            except UnicodeDecodeError as exc:
                last_exc = exc
                continue
            try:
                payload = parse_loose_json(text)
                if status < 200 or status >= 300:
                    # 非 2xx 但带业务错误体（error / __MESSAGE）时交上层解析
                    if not _has_error_payload(payload):
                        raise NgaError(f"HTTP {status}（{url}）")
                return payload
            except (json.JSONDecodeError, ValueError) as exc:
                last_exc = exc
                continue

        if status < 200 or status >= 300:
            raise NgaError(f"HTTP {status}（{url}）")
        raise NgaError(f"无法解析响应（{url}）：{last_exc}")

    # ----- 只读：查主题所属版面 -----

    def resolve_fid(self, tid: int) -> int:
        payload = self.request_json(
            "GET", "read.php", query={"tid": tid, "__output": 8, "__inchst": "UTF8"}
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            err = payload.get("error") if isinstance(payload, dict) else None
            raise NgaError(f"读取主题 tid={tid} 失败：{_error_text(err) if err is not None else payload}")
        topic = data.get("__T") or {}
        fid = topic.get("fid") if isinstance(topic, dict) else None
        if fid is None or str(fid) == "":
            raise NgaError(f"读取主题 tid={tid} 的 __T.fid 失败（响应缺少 fid）")
        return int(fid)

    # ----- 写：prepare -----

    def prepare(
        self,
        action: str,
        fid: Optional[int] = None,
        tid: Optional[int] = None,
        pid: Optional[int] = None,
        comment: bool = False,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"action": action}
        if fid is not None:
            body["fid"] = fid
        if tid is not None:
            body["tid"] = tid
        if pid is not None:
            body["pid"] = pid
        if comment:
            body["comment"] = 1

        payload = self.request_json(
            "POST", "post.php", query={"__output": 8, "__inchst": "UTF8"}, body=body
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        msg = _normalize_message(data.get("__MESSAGE")) if isinstance(data, dict) else None
        if msg and _is_error_code(msg[0]):
            text = msg[1] if len(msg) > 1 and msg[1] else msg[0]
            raise NgaError(f"prepare({action}) 失败：{text}")
        if not isinstance(data, dict) or data.get("fid") is None:
            err = payload.get("error") if isinstance(payload, dict) else None
            if err is not None:
                raise NgaError(f"prepare({action}) 失败：{_error_text(err)}")
            raise NgaError(f"prepare({action}) 失败：响应缺少 data/fid")
        return data

    # ----- 写：sendPost -----

    def send_post(
        self,
        action: str,
        fid: int,
        tid: Optional[int],
        pid: Optional[int],
        content_bbcode: str,
        subject: Optional[str] = None,
        append: Optional[int] = None,
        comment: bool = False,
    ) -> Dict[str, Any]:
        content = content_bbcode
        if action == "reply" and gbk_submit_bytes(content) < 6:
            content += "[b][/b]"  # 服务端要求 6~65530 GBK 字节
        if gbk_submit_bytes(content) > 65530:
            raise NgaError(f"post_content 超过 65530 GBK 字节上限（当前约 {gbk_submit_bytes(content)}）")

        body: Dict[str, Any] = {
            "action": action,
            "fid": fid,
            "step": 2,
            "nojump": 1,
            "lite": "htmljs",
            "tid": tid,
            "pid": pid if pid is not None else 0,
        }
        if action in ("new", "modify") and subject:
            body["post_subject"] = subject
        body["post_content"] = encode_not_gbk(content)
        mention = extract_mention(content)
        if mention:
            body["mention"] = mention
        # hidden: 0=不改变（非编辑类动作）；2=不隐藏（对齐 web-vite 的 modify 提交）
        body["hidden"] = 2 if action == "modify" else 0
        body["self_reply"] = 0
        if append:
            body["modify_append"] = append
        if comment:
            body["comment"] = 1
        body["__inchst"] = "UTF-8"

        payload = self.request_json("POST", "post.php", body=body)
        data = payload.get("data") if isinstance(payload, dict) else None

        # 形态一（回复/引用/编辑）：data.__MESSAGE[0] 为空 = 成功，[1] 文案，[6] 跳转地址
        data_msg = _normalize_message(data.get("__MESSAGE")) if isinstance(data, dict) else None
        if data_msg:
            if not data_msg[0]:
                url = data_msg[6] if len(data_msg) > 6 else ""
                from_url = _parse_redirect(url)
                return {
                    "ok": True,
                    "action": action,
                    "message": (data_msg[1] if len(data_msg) > 1 else "") or "发贴完毕",
                    "tid": from_url.get("tid") or _to_int(data_msg[5] if len(data_msg) > 5 else None) or tid or 0,
                    "pid": from_url.get("pid") or 0,
                    "url": url,
                }
            text = data_msg[1] if len(data_msg) > 1 and data_msg[1] else data_msg[0]
            raise NgaError(f"发帖失败：{text}")

        # 形态二（新主题）：error.__MESSAGE = {"0": ":发贴完毕 …", "1": "", "2": <tid>}
        err = payload.get("error") if isinstance(payload, dict) else None
        err_msg = (
            _normalize_message(err.get("__MESSAGE"))
            if isinstance(err, dict) and "__MESSAGE" in err
            else None
        )
        if err_msg:
            head = err_msg[0]
            ok_shape = head.startswith(":") or (
                head == "" and len(err_msg) > 1 and bool(err_msg[1] or (len(err_msg) > 2 and err_msg[2]))
            )
            if ok_shape:
                return {
                    "ok": True,
                    "action": action,
                    "message": head.lstrip(":") or (err_msg[1] if len(err_msg) > 1 else "") or "发贴完毕",
                    "tid": _to_int(err_msg[2] if len(err_msg) > 2 else None) or tid or 0,
                    "pid": 0,
                    "url": "",
                }
            text = err_msg[1] if len(err_msg) > 1 and err_msg[1] else head
            raise NgaError(f"发帖失败：{text}")

        if err is not None:
            raise NgaError(f"发帖失败：{_error_text(err)}")
        raise NgaError("发帖失败：响应缺少 __MESSAGE")


def _has_error_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("error") is not None:
        return True
    if payload.get("code") not in (None, 0, "0"):
        return True
    data = payload.get("data")
    if isinstance(data, dict) and data.get("__MESSAGE") is not None:
        return True
    return False


def _to_int(value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _parse_redirect(url: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    if not url:
        return out
    m = re.search(r"[?&]tid=(\d+)", url)
    if m:
        out["tid"] = int(m.group(1))
    m = re.search(r"#pid(\d+)Anchor", url) or re.search(r"[?&]pid=(\d+)", url)
    if m:
        out["pid"] = int(m.group(1))
    return out


# ========== 高层动作 ==========


def do_reply(client: NgaClient, tid: int, content_bbcode: str, fid: Optional[int] = None, dry_run: bool = False) -> Dict[str, Any]:
    if fid is None:
        fid = client.resolve_fid(tid)
    if dry_run:
        return {"ok": True, "dry_run": True, "action": "reply", "tid": tid, "fid": fid, "pid": 0, "bbcode": content_bbcode}
    prep = client.prepare("reply", fid=fid, tid=tid, pid=0)
    fid = _to_int(prep.get("fid")) or fid
    result = client.send_post("reply", fid=fid, tid=tid, pid=0, content_bbcode=content_bbcode)
    result["fid"] = fid
    return result


def do_edit(
    client: NgaClient,
    tid: int,
    pid: int,
    content_bbcode: str,
    fid: Optional[int] = None,
    subject: Optional[str] = None,
    append: Optional[int] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    if fid is None:
        fid = client.resolve_fid(tid)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "modify",
            "tid": tid,
            "pid": pid,
            "fid": fid,
            "subject": subject or "",
            "modify_append": append,
            "bbcode": content_bbcode,
        }

    prep = client.prepare("modify", fid=fid, tid=tid, pid=pid)
    fid = _to_int(prep.get("fid")) or fid
    server_append = _to_int(prep.get("modify_append"))
    if server_append and not append:
        raise NgaError(
            "该楼层已超过修改时限，服务端只接受追加：请在命令中加 --append 1（追加到末尾）"
            "或 --append 2（追加到开头），且 --md 只提供要追加的内容"
        )
    if subject is None:
        raw_subject = prep.get("subject")
        subject = html.unescape(raw_subject) if isinstance(raw_subject, str) else ""
    result = client.send_post(
        "modify",
        fid=fid,
        tid=tid,
        pid=pid,
        content_bbcode=content_bbcode,
        subject=subject,
        append=append,
    )
    result["fid"] = fid
    return result


# ========== CLI ==========


def _read_markdown(path: str) -> str:
    if path == "-":
        raw = sys.stdin.buffer.read()
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("gb18030")
    p = Path(path)
    if not p.is_file():
        raise NgaError(f"Markdown 文件不存在: {path}")
    return p.read_text(encoding="utf-8")


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--tid", type=int, required=True, help="主题 tid")
    parser.add_argument("--md", required=True, metavar="FILE", help="Markdown 文件路径（- 表示 stdin）")
    parser.add_argument("--fid", type=int, default=None, help="版面 fid（省略时自动从 read.php 读取）")
    parser.add_argument("--cookies", default=None, metavar="FILE", help="Cookie 文件路径（默认读环境变量 NGA_COOKIE 或仓库根目录 cookies.txt）")
    parser.add_argument("--base-url", default=None, help="请求基址：本机转发 http://127.0.0.1:20635/api 或官方 https://bbs.nga.cn（省略时自动选择）")
    parser.add_argument("--timeout", type=float, default=60.0, help="请求超时秒数（默认 60）")
    parser.add_argument("--raw", action="store_true", help="输入内容已是 BBCode，不做 Markdown 转换")
    parser.add_argument("--dry-run", action="store_true", help="只转换并打印结果，不发送写请求")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="NGA 发回复 / 编辑楼层（Markdown → BBCode）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_reply = sub.add_parser("reply", help="在指定 tid 发布新回复")
    _add_common(p_reply)

    p_edit = sub.add_parser("edit", help="编辑指定 tid、pid 的楼层")
    _add_common(p_edit)
    p_edit.add_argument("--pid", type=int, required=True, help="要编辑的楼层 pid（主楼为 0）")
    p_edit.add_argument("--subject", default=None, help="新标题（仅编辑主楼时需要，默认沿用服务端返回的原标题）")
    p_edit.add_argument("--append", type=int, choices=(1, 2), default=None, help="超过修改时限时的追加位置：1=末尾，2=开头")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        md_text = _read_markdown(args.md)
        content = md_text if args.raw else md2bbscode(md_text)

        base_url = resolve_base_url(args.base_url)
        cookies = load_cookies(args.cookies)
        client = NgaClient(base_url, cookies, timeout=args.timeout)

        if args.command == "reply":
            result = do_reply(client, args.tid, content, fid=args.fid, dry_run=args.dry_run)
        elif args.command == "edit":
            result = do_edit(
                client,
                args.tid,
                args.pid,
                content,
                fid=args.fid,
                subject=args.subject,
                append=args.append,
                dry_run=args.dry_run,
            )
        else:  # pragma: no cover
            parser.error("未知子命令")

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