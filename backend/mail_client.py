"""Real IMAP & SMTP engine with NetEase IMAP ID support, batch parallel sync, and MIME parsing."""
import base64
import concurrent.futures
import email
import html
import imaplib
import mimetypes
import quopri
import re
import secrets
import smtplib
import socket
import ssl
import threading
from datetime import datetime, timezone
from email.header import Header, decode_header
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import unquote

from .config import ATTACHMENTS_DIR, DEFAULT_SYNC_LIMIT, USE_POSTGRES, ensure_directories
from .database import (
    get_account,
    save_message_with_attachments,
    save_messages_batch,
    update_account_sync_state,
    update_attachment_storage,
    utc_now_iso,
)
from .providers import get_provider
from .security import sanitize_email_html_dom, sanitize_header_value, validate_mail_endpoint

# Enable RFC 2971 IMAP ID command (critical for NetEase 163 / 126 / Yeah / 网易企业邮)
if "ID" not in imaplib.Commands:
    imaplib.Commands["ID"] = ("AUTH", "NONAUTH", "SELECTED")

# Raise imaplib response line limit (default 1 MB can fail on large mailboxes / batch fetches)
imaplib._MAXLINE = max(getattr(imaplib, "_MAXLINE", 1_000_000), 10_000_000)

CONNECT_TIMEOUT = 15
FETCH_TIMEOUT = 45
BATCH_FIRST_COUNT = 6           # First batch stays snappy so newest emails stream to UI immediately
BATCH_MAX_COUNT = 10            # Subsequent batches pack up to 10 emails per UID FETCH command
BATCH_MAX_BYTES = 1_500_000     # ~1.5 MB soft cap per batch based on RFC822.SIZE
LARGE_MESSAGE_THRESHOLD = 512 * 1024  # Emails >512 KB fetch header+text only; attachments load lazily on demand
MAX_LAZY_CACHE_BYTES = 25 * 1024 * 1024  # Disk cache cap for on-demand fetched attachments
PARALLEL_SPLIT_MIN_REMAINING = 10  # Open 2nd IMAP conn only when enough remaining emails benefit

_SENT_FOLDER_CACHE: Dict[Tuple[int, str, str], Optional[str]] = {}
_SENT_CACHE_LOCK = threading.Lock()


def decode_mime_words(raw: Optional[str]) -> str:
    if not raw:
        return ""
    parts = []
    for chunk, charset in decode_header(raw):
        if isinstance(chunk, bytes):
            encodings = [charset, "utf-8", "gb18030", "gbk", "big5", "latin-1"]
            decoded = None
            for enc in encodings:
                if not enc:
                    continue
                try:
                    decoded = chunk.decode(enc, errors="strict")
                    break
                except (UnicodeDecodeError, LookupError):
                    continue
            if decoded is None:
                decoded = chunk.decode("utf-8", errors="replace")
            parts.append(decoded)
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def decode_imap_utf7(name: str) -> str:
    """Decode IMAP Modified UTF-7 folder names (e.g. &XfJT0ZAB- -> 已发送)."""
    res = []
    i = 0
    n = len(name)
    while i < n:
        if name[i] == "&":
            end = name.find("-", i + 1)
            if end == -1:
                res.append(name[i:])
                break
            if end == i + 1:
                res.append("&")
            else:
                b64 = name[i + 1 : end].replace(",", "/")
                pad = (-len(b64)) % 4
                try:
                    raw = base64.b64decode(b64 + "=" * pad)
                    res.append(raw.decode("utf-16-be", errors="replace"))
                except Exception:
                    res.append(name[i : end + 1])
            i = end + 1
        else:
            res.append(name[i])
            i += 1
    return "".join(res)


def _friendly_error(exc: Exception, stage: str, host: str, port: int) -> str:
    text = str(exc)
    low = text.lower()
    if isinstance(exc, socket.timeout) or "timed out" in low:
        return f"{stage} 连接超时（{host}:{port}）。请检查网络连通性、端口放行情况，或境外邮箱（如 Gmail/Yahoo）的访问线路。"
    if isinstance(exc, socket.gaierror):
        return f"{stage} 域名无法解析（{host}），请检查服务器地址是否正确。"
    if "unsafe login" in low:
        return f"{stage} 被邮箱安全策略拦截（Unsafe Login）。请确认已开启 IMAP 服务并使用客户端授权密码。"
    if "authentication failed" in low or "invalid credentials" in low or "login failed" in low or "535" in low:
        return f"{stage} 身份认证失败：请确认填写的是「客户端授权码 / 应用专用密码」（而非网页登录密码），且已在原邮箱设置中开启 IMAP/SMTP 服务。"
    if "network is unreachable" in low or "errno 101" in low:
        if "smtp" in stage.lower():
            return f"{stage} 网络不可达（{host}:{port}）：当前云平台免费版可能封锁了对外 SMTP 465/587 发信端口；请改用本地版（127.0.0.1:8765）发信或迁移至放行 SMTP 的服务器。"
        return f"{stage} 网络不可达（{host}:{port}），请检查服务器网络或端口限制。"
    if "ssl" in low or "wrong version number" in low:
        return f"{stage} SSL/TLS 握手失败（{host}:{port}）：请核对端口与加密模式是否匹配（SSL 通常为 993/465，STARTTLS 为 143/587）。"
    return f"{stage} 失败（{host}:{port}）：{text}"


def _set_imap_timeout(conn: imaplib.IMAP4, timeout: float) -> None:
    try:
        sock = getattr(conn, "sock", None)
        if sock is not None:
            sock.settimeout(timeout)
    except Exception:
        pass


def _open_imap(host: str, port: int, security: str) -> imaplib.IMAP4:
    validate_mail_endpoint(host, port, role="IMAP 服务器")
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    sec = (security or "ssl").lower()
    if sec == "ssl":
        conn = imaplib.IMAP4_SSL(host, int(port), ssl_context=ctx, timeout=CONNECT_TIMEOUT)
    else:
        conn = imaplib.IMAP4(host, int(port), timeout=CONNECT_TIMEOUT)
        if sec == "starttls":
            conn.starttls(ssl_context=ctx)
    try:
        sock = getattr(conn, "sock", None)
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass
    return conn


def _send_imap_id(conn: imaplib.IMAP4) -> None:
    try:
        conn._simple_command(
            "ID",
            '("name" "OmniMail" "version" "1.0.0" "vendor" "OmniMail" "support-email" "support@omnimail.local")',
        )
    except Exception:
        pass


def _open_smtp(host: str, port: int, security: str) -> smtplib.SMTP:
    validate_mail_endpoint(host, port, role="SMTP 服务器")
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    sec = (security or "ssl").lower()
    if sec == "ssl":
        server = smtplib.SMTP_SSL(host, int(port), timeout=CONNECT_TIMEOUT, context=ctx)
    else:
        server = smtplib.SMTP(host, int(port), timeout=CONNECT_TIMEOUT)
        server.ehlo()
        if sec == "starttls":
            server.starttls(context=ctx)
            server.ehlo()
    return server


def test_connection(config: Dict[str, Any]) -> Dict[str, Any]:
    """Verify both IMAP and SMTP credentials & connectivity in parallel before saving."""
    email_addr = (config.get("email") or "").strip()
    password = config.get("password") or ""
    provider = get_provider(config.get("provider_id", "custom"))

    imap_host = (config.get("imap_host") or provider["imap_host"]).strip()
    imap_port = int(config.get("imap_port") or provider["imap_port"] or 993)
    imap_security = (config.get("imap_security") or provider["imap_security"] or "ssl").lower()

    smtp_host = (config.get("smtp_host") or provider["smtp_host"]).strip()
    smtp_port = int(config.get("smtp_port") or provider["smtp_port"] or 465)
    smtp_security = (config.get("smtp_security") or provider["smtp_security"] or "ssl").lower()

    if not email_addr or not password:
        return {"ok": False, "imap_ok": False, "smtp_ok": False, "message": "请填写邮箱地址与授权码/密码"}
    if not imap_host or not smtp_host:
        return {"ok": False, "imap_ok": False, "smtp_ok": False, "message": "请填写完整的 IMAP 与 SMTP 服务器地址"}

    def _check_imap() -> Tuple[bool, str, int]:
        conn = None
        try:
            conn = _open_imap(imap_host, imap_port, imap_security)
            conn.login(email_addr, password)
            _send_imap_id(conn)
            typ, data = conn.select("INBOX", readonly=True)
            if typ != "OK":
                raise RuntimeError(f"无法打开 INBOX：{data}")
            try:
                count = int(data[0].decode()) if data and data[0] else 0
            except Exception:
                count = 0
            return True, f"IMAP 收信正常（收件箱共 {count} 封）", count
        except Exception as exc:
            return False, _friendly_error(exc, "IMAP 收信", imap_host, imap_port), 0
        finally:
            if conn:
                try:
                    conn.logout()
                except Exception:
                    pass

    def _check_smtp() -> Tuple[bool, str]:
        server = None
        try:
            server = _open_smtp(smtp_host, smtp_port, smtp_security)
            server.login(email_addr, password)
            return True, "SMTP 发信认证通过"
        except Exception as exc:
            return False, _friendly_error(exc, "SMTP 发信", smtp_host, smtp_port)
        finally:
            if server:
                try:
                    server.quit()
                except Exception:
                    pass

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_imap = pool.submit(_check_imap)
        f_smtp = pool.submit(_check_smtp)
        imap_ok, imap_msg, inbox_count = f_imap.result()
        smtp_ok, smtp_msg = f_smtp.result()

    ok = imap_ok and smtp_ok
    summary = "IMAP 与 SMTP 均验证通过，可以保存并开始同步！" if ok else f"{imap_msg}；{smtp_msg}"
    return {
        "ok": ok,
        "imap_ok": imap_ok,
        "smtp_ok": smtp_ok,
        "imap_message": imap_msg,
        "smtp_message": smtp_msg,
        "inbox_count": inbox_count,
        "message": summary,
    }


def _strip_html_to_text(html_content: str) -> str:
    if not html_content:
        return ""
    cleaned = re.sub(r"(?is)<(script|style|head|title)[^>]*>.*?</\1>", " ", html_content)
    cleaned = re.sub(r"(?i)<br\s*/?>", "\n", cleaned)
    cleaned = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"[ \t\r\f\v]+", " ", cleaned)
    cleaned = re.sub(r"\n\s*\n+", "\n\n", cleaned)
    return cleaned.strip()


def _make_snippet(text: str, max_len: int = 160) -> str:
    one_line = re.sub(r"\s+", " ", (text or "").strip())
    if len(one_line) <= max_len:
        return one_line
    return one_line[: max_len - 1] + "…"


def _parse_date_iso(raw_date: Optional[str]) -> str:
    if not raw_date:
        return utc_now_iso()
    try:
        dt = parsedate_to_datetime(raw_date)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return utc_now_iso()


def _decode_part_payload(part: email.message.Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset()
    for enc in (charset, "utf-8", "gb18030", "gbk", "big5", "latin-1"):
        if not enc:
            continue
        try:
            return payload.decode(enc, errors="strict")
        except (UnicodeDecodeError, LookupError):
            continue
    return payload.decode("utf-8", errors="replace")


def _safe_filename(name: str) -> str:
    name = decode_mime_words(name) or "attachment.bin"
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r'[\x00-\x1f<>:"|?*]+', "_", name).strip()
    return name[:180] or "attachment.bin"


def _parse_raw_email(
    raw_bytes: bytes,
    account_id: int,
    remote_uid: str,
    folder: str,
    remote_folder: str,
    is_read: bool,
    is_starred: bool,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    msg = email.message_from_bytes(raw_bytes)

    from_name_raw, from_addr = parseaddr(msg.get("From", ""))
    sender_name = decode_mime_words(from_name_raw) or from_addr
    sender_email = (from_addr or "").strip()

    to_list = [decode_mime_words(v) for v in msg.get_all("To", [])]
    cc_list = [decode_mime_words(v) for v in msg.get_all("Cc", [])]
    subject = decode_mime_words(msg.get("Subject", "")) or "(无主题)"
    date_iso = _parse_date_iso(msg.get("Date"))
    message_id = (msg.get("Message-ID") or "").strip()
    in_reply_to = (msg.get("In-Reply-To") or "").strip()

    # Keep concise header snapshot for inspection
    header_lines = []
    for k in ("From", "To", "Cc", "Date", "Subject", "Message-ID", "Reply-To", "Return-Path", "X-Mailer"):
        v = msg.get(k)
        if v:
            header_lines.append(f"{k}: {decode_mime_words(v)}")
    raw_headers = "\n".join(header_lines)

    body_text_parts: List[str] = []
    body_html_parts: List[str] = []
    attachments: List[Dict[str, Any]] = []

    ensure_directories()
    acc_dir = ATTACHMENTS_DIR / f"acc_{account_id}"

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = (part.get_content_type() or "application/octet-stream").lower()
            disp = (part.get("Content-Disposition") or "").lower()
            raw_fname = part.get_filename()
            cid = (part.get("Content-ID") or "").strip().strip("<>")

            is_att = "attachment" in disp or bool(raw_fname) or (cid and not ctype.startswith("text/"))
            if is_att:
                data = part.get_payload(decode=True)
                if data is None:
                    continue
                fname = _safe_filename(raw_fname or (f"inline_{cid}{mimetypes.guess_extension(ctype) or ''}" if cid else "attachment.bin"))
                acc_dir.mkdir(parents=True, exist_ok=True)
                disk_name = f"{secrets.token_hex(6)}_{fname}"
                disk_path = acc_dir / disk_name
                disk_path.write_bytes(data)
                attachments.append(
                    {
                        "filename": fname,
                        "content_type": ctype,
                        "size_bytes": len(data),
                        "storage_path": f"acc_{account_id}/{disk_name}",
                        "content_id": cid,
                        "content_blob": data if (USE_POSTGRES and len(data) <= 512 * 1024) else None,
                    }
                )
            elif ctype == "text/plain":
                body_text_parts.append(_decode_part_payload(part))
            elif ctype == "text/html":
                body_html_parts.append(_decode_part_payload(part))
    else:
        ctype = (msg.get_content_type() or "text/plain").lower()
        content = _decode_part_payload(msg)
        if ctype == "text/html":
            body_html_parts.append(content)
        else:
            body_text_parts.append(content)

    body_html = "\n".join(body_html_parts).strip()
    body_text = "\n".join(body_text_parts).strip()
    if not body_text and body_html:
        body_text = _strip_html_to_text(body_html)

    snippet = _make_snippet(body_text or subject)

    msg_dict = {
        "account_id": account_id,
        "remote_uid": remote_uid,
        "message_id": message_id,
        "folder": folder,
        "remote_folder": remote_folder,
        "sender_name": sender_name,
        "sender_email": sender_email,
        "recipients": ", ".join(to_list),
        "cc": ", ".join(cc_list),
        "subject": subject,
        "snippet": snippet,
        "body_text": body_text,
        "body_html": body_html,
        "raw_headers": raw_headers,
        "date_iso": date_iso,
        "is_read": is_read,
        "is_starred": is_starred,
        "in_reply_to": in_reply_to,
    }
    return msg_dict, attachments


def _detect_sent_folder(conn: imaplib.IMAP4) -> Optional[str]:
    try:
        typ, lines = conn.list()
        if typ != "OK" or not lines:
            return None
        candidates = []
        for raw_line in lines:
            if not raw_line:
                continue
            line = raw_line.decode("utf-8", errors="replace")
            # Parse flags and mailbox name
            match = re.match(r'^\(([^)]*)\)\s+"?([^"\s]+)"?\s+(.+)$', line)
            if not match:
                continue
            flags, _delim, mbox = match.group(1), match.group(2), match.group(3).strip()
            raw_mbox = mbox.strip('"')
            decoded = decode_imap_utf7(raw_mbox)
            if "\\Sent" in flags:
                return raw_mbox
            low = decoded.lower()
            if any(k in low for k in ("sent", "已发送", "已寄出")):
                candidates.append(raw_mbox)
        return candidates[0] if candidates else None
    except Exception:
        return None


def _get_cached_sent_folder(conn: imaplib.IMAP4, account: Dict[str, Any]) -> Tuple[Optional[str], bool]:
    cache_key = (account["id"], account["imap_host"], account["email"])
    with _SENT_CACHE_LOCK:
        if cache_key in _SENT_FOLDER_CACHE:
            return _SENT_FOLDER_CACHE[cache_key], True
    detected = _detect_sent_folder(conn)
    with _SENT_CACHE_LOCK:
        _SENT_FOLDER_CACHE[cache_key] = detected
    return detected, False


def _invalidate_sent_folder_cache(account: Dict[str, Any]) -> None:
    cache_key = (account["id"], account["imap_host"], account["email"])
    with _SENT_CACHE_LOCK:
        _SENT_FOLDER_CACHE.pop(cache_key, None)


def _quote_imap_folder(name: str) -> str:
    return f'"{name}"' if (" " in name and not (name.startswith('"') and name.endswith('"'))) else name


def _parse_recent_meta_rows(data: Any) -> List[Tuple[str, int, str]]:
    """Parse sequence-range FETCH (UID FLAGS RFC822.SIZE) rows into newest-first (uid, size, flags)."""
    out: List[Tuple[str, int, str]] = []
    seen: Set[str] = set()
    for item in data or []:
        raw = item[0] if isinstance(item, tuple) else item
        if not isinstance(raw, bytes):
            continue
        m_uid = re.search(rb"\bUID\s+(\d+)", raw)
        if not m_uid:
            continue
        uid = m_uid.group(1).decode("ascii")
        if uid in seen:
            continue
        seen.add(uid)
        m_sz = re.search(rb"\bRFC822\.SIZE\s+(\d+)", raw)
        size = int(m_sz.group(1)) if m_sz else 0
        m_fl = re.search(rb"\bFLAGS\s+\(([^)]*)\)", raw)
        flags = m_fl.group(1).decode("ascii", errors="ignore") if m_fl else ""
        out.append((uid, size, flags))
    out.reverse()  # newest first
    return out


def _list_recent_folder_metas(
    conn: imaplib.IMAP4,
    sel_data: Any,
    folder_limit: int,
) -> List[Tuple[str, int, str]]:
    """Fetch UIDs, sizes, and flags for the newest `folder_limit` emails in 1 RTT (avoids SEARCH ALL)."""
    total_msgs: Optional[int] = None
    if sel_data and sel_data[0]:
        try:
            total_msgs = int(sel_data[0].decode("ascii", errors="ignore").strip())
        except Exception:
            total_msgs = None

    if total_msgs is not None:
        if total_msgs <= 0:
            return []
        start_seq = max(1, total_msgs - folder_limit + 1)
        try:
            typ, meta_data = conn.fetch(f"{start_seq}:{total_msgs}", "(UID FLAGS RFC822.SIZE)")
            if typ == "OK" and meta_data:
                metas = _parse_recent_meta_rows(meta_data)
                if metas:
                    return metas
        except Exception:
            pass

    # Fallback for non-standard servers where SELECT count or range FETCH failed
    typ, uid_data = conn.uid("SEARCH", None, "ALL")
    if typ != "OK" or not uid_data or not uid_data[0]:
        return []
    all_uids = uid_data[0].decode("ascii", errors="ignore").split()
    recent_uids = all_uids[-folder_limit:] if len(all_uids) > folder_limit else all_uids
    recent_uids.reverse()
    return [(uid, 0, "") for uid in recent_uids]


def _build_adaptive_batches(missing_metas: List[Tuple[str, int, str]]) -> List[List[Tuple[str, int, str]]]:
    """Pack newest-first messages into size-aware batches for multi-UID IMAP FETCH."""
    if not missing_metas:
        return []

    batches: List[List[Tuple[str, int, str]]] = []
    cur: List[Tuple[str, int, str]] = []
    cur_bytes = 0
    total_missing = len(missing_metas)

    for entry in missing_metas:
        _uid, size_bytes, _flags = entry
        est_size = size_bytes if size_bytes > 0 else 45_000
        # Keep the very first batch slightly smaller when syncing many emails so newest arrive in UI fastest
        max_cnt = BATCH_FIRST_COUNT if (not batches and total_missing >= 12) else BATCH_MAX_COUNT

        if cur and (len(cur) >= max_cnt or (cur_bytes + est_size > BATCH_MAX_BYTES)):
            batches.append(cur)
            cur = []
            cur_bytes = 0

        cur.append(entry)
        cur_bytes += est_size
        if est_size >= BATCH_MAX_BYTES:
            batches.append(cur)
            cur = []
            cur_bytes = 0

    if cur:
        batches.append(cur)
    return batches


def _parse_batch_fetch_response(fetched: Any) -> Dict[str, Tuple[bytes, str]]:
    """Extract {uid: (raw_bytes, flags_str)} from single or multi-UID IMAP FETCH responses."""
    parsed: Dict[str, Tuple[bytes, str]] = {}
    if not fetched:
        return parsed
    n = len(fetched)
    i = 0
    while i < n:
        item = fetched[i]
        if isinstance(item, tuple) and len(item) >= 2:
            meta = item[0] or b""
            raw_bytes = item[1] or b""
            # RFC 3501 permits FLAGS/UID either before the literal or in the trailing bytes element
            if i + 1 < n and isinstance(fetched[i + 1], bytes):
                meta = meta + b" " + fetched[i + 1]
            m_uid = re.search(rb"\bUID\s+(\d+)", meta)
            m_fl = re.search(rb"\bFLAGS\s+\(([^)]*)\)", meta)
            if m_uid and raw_bytes:
                uid = m_uid.group(1).decode("ascii")
                flags_str = m_fl.group(1).decode("ascii", errors="ignore") if m_fl else ""
                parsed[uid] = (raw_bytes, flags_str)
        i += 1
    return parsed


def _fetch_single_uid_fallback(
    conn: imaplib.IMAP4,
    uid: str,
) -> Optional[Tuple[bytes, str]]:
    try:
        typ, fetched = conn.uid("FETCH", uid, "(FLAGS BODY.PEEK[])")
        if typ != "OK" or not fetched:
            return None
        raw_bytes = None
        flags_bytes = b""
        for item in fetched:
            if isinstance(item, tuple) and len(item) >= 2:
                flags_bytes += item[0] or b""
                raw_bytes = item[1]
            elif isinstance(item, bytes):
                flags_bytes += b" " + item
        if not raw_bytes:
            return None
        return raw_bytes, flags_bytes.decode("ascii", errors="ignore")
    except Exception:
        return None


def _fetch_and_save_batches(
    conn: imaplib.IMAP4,
    batches: List[List[Tuple[str, int, str]]],
    user_id: int,
    account_id: int,
    remote_folder: str,
    local_folder: str,
) -> Tuple[int, List[str]]:
    """Fetch a list of UID batches over one IMAP connection and persist each batch atomically."""
    inserted_total = 0
    saved_uids: List[str] = []
    _set_imap_timeout(conn, FETCH_TIMEOUT)

    for batch in batches:
        uid_list = [m[0] for m in batch]
        meta_flags = {m[0]: m[2] for m in batch}
        body_map: Dict[str, Tuple[bytes, str]] = {}

        if len(uid_list) == 1:
            single = _fetch_single_uid_fallback(conn, uid_list[0])
            if single:
                body_map[uid_list[0]] = single
        else:
            try:
                typ, fetched = conn.uid("FETCH", ",".join(uid_list), "(UID FLAGS BODY.PEEK[])")
                if typ == "OK" and fetched:
                    body_map = _parse_batch_fetch_response(fetched)
            except Exception:
                body_map = {}

            # Graceful per-UID fallback if the server dropped or formatted any item unusually
            for uid in uid_list:
                if uid not in body_map:
                    single = _fetch_single_uid_fallback(conn, uid)
                    if single:
                        body_map[uid] = single

        parsed_items: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
        batch_uids: List[str] = []
        for uid in uid_list:
            entry = body_map.get(uid)
            if not entry:
                continue
            raw_bytes, fetched_flags = entry
            flags_str = fetched_flags or meta_flags.get(uid, "")
            is_read = ("\\Seen" in flags_str) or (local_folder == "SENT")
            is_starred = "\\Flagged" in flags_str
            try:
                msg_dict, atts = _parse_raw_email(
                    raw_bytes=raw_bytes,
                    account_id=account_id,
                    remote_uid=uid,
                    folder=local_folder,
                    remote_folder=remote_folder,
                    is_read=is_read,
                    is_starred=is_starred,
                )
                parsed_items.append((msg_dict, atts))
                batch_uids.append(uid)
            except Exception:
                continue

        if parsed_items:
            inserted_total += save_messages_batch(user_id, parsed_items)
            saved_uids.extend(batch_uids)

    return inserted_total, saved_uids


def _run_secondary_imap_worker(
    account: Dict[str, Any],
    remote_folder: str,
    local_folder: str,
    batches: List[List[Tuple[str, int, str]]],
    user_id: int,
) -> Tuple[bool, int, List[str]]:
    """Open a 2nd read-only IMAP connection to parallelize remaining batches; fails cleanly if rejected."""
    conn2 = None
    try:
        conn2 = _open_imap(account["imap_host"], account["imap_port"], account["imap_security"])
        conn2.login(account["email"], account["password"])
        _send_imap_id(conn2)
        typ, _ = conn2.select(_quote_imap_folder(remote_folder), readonly=True)
        if typ != "OK":
            return False, 0, []
        ins, uids = _fetch_and_save_batches(
            conn2, batches, user_id, account["id"], remote_folder, local_folder
        )
        return True, ins, uids
    except Exception:
        return False, 0, []
    finally:
        if conn2:
            try:
                conn2.logout()
            except Exception:
                pass


def _decode_transfer_bytes(raw: bytes, encoding: str) -> bytes:
    enc = (encoding or "").strip().lower()
    if enc == "base64":
        try:
            return base64.b64decode(raw, validate=False)
        except Exception:
            return raw
    if enc == "quoted-printable":
        try:
            return quopri.decodestring(raw)
        except Exception:
            return raw
    return raw


def _decode_text_bytes(raw: bytes, charset: Optional[str]) -> str:
    for enc in (charset, "utf-8", "gb18030", "gbk", "big5", "latin-1"):
        if not enc:
            continue
        try:
            return raw.decode(enc, errors="strict")
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _decode_rfc2231_or_mime_name(val: str) -> str:
    if not val:
        return ""
    s = val.strip()
    # RFC 2231 format: charset'lang'percent-encoded (e.g. UTF-8''%E6%B5%8B%E8%AF%95.pdf)
    if "''" in s and not s.startswith("=?"):
        parts = s.split("''", 1)
        charset = parts[0].split("'", 1)[0].strip() or "utf-8"
        try:
            return unquote(parts[1], encoding=charset, errors="replace")
        except Exception:
            return unquote(parts[1])
    return decode_mime_words(s)


def _flatten_imap_fetch_items(fetched: Any) -> List[bytes]:
    """Reassemble IMAP FETCH entries (merging literal tuples back into parseable byte lines)."""
    lines: List[bytes] = []
    if not fetched:
        return lines
    buf = bytearray()
    for item in fetched:
        if isinstance(item, tuple) and len(item) >= 2:
            head = item[0] or b""
            lit = item[1] or b""
            # Replace trailing {len} with a quoted string representation so the S-exp parser handles it cleanly
            head = re.sub(rb"\{\d+\}\s*$", b"", head)
            quoted = b'"' + lit.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'
            buf.extend(head)
            buf.extend(quoted)
        elif isinstance(item, bytes):
            buf.extend(item)
            if item.strip().endswith(b")"):
                lines.append(bytes(buf))
                buf.clear()
    if buf:
        lines.append(bytes(buf))
    return lines


def _parse_imap_sexp(data: bytes, pos: int = 0) -> Tuple[Any, int]:
    """Parse one IMAP S-expression token/list starting at `pos`."""
    n = len(data)
    while pos < n and data[pos] in b" \t\r\n":
        pos += 1
    if pos >= n:
        return None, pos
    ch = data[pos : pos + 1]
    if ch == b"(":
        pos += 1
        items: List[Any] = []
        while pos < n:
            while pos < n and data[pos] in b" \t\r\n":
                pos += 1
            if pos >= n:
                break
            if data[pos : pos + 1] == b")":
                pos += 1
                break
            val, pos = _parse_imap_sexp(data, pos)
            items.append(val)
        return items, pos
    if ch == b'"':
        pos += 1
        out = bytearray()
        while pos < n:
            b = data[pos]
            if b == ord("\\") and pos + 1 < n:
                out.append(data[pos + 1])
                pos += 2
            elif b == ord('"'):
                pos += 1
                break
            else:
                out.append(b)
                pos += 1
        return out.decode("utf-8", errors="replace"), pos
    # Atom / number / NIL
    start = pos
    while pos < n and data[pos] not in b" \t\r\n()":
        pos += 1
    atom = data[start:pos].decode("ascii", errors="replace")
    if atom.upper() == "NIL":
        return None, pos
    if atom.isdigit():
        return int(atom), pos
    return atom, pos


def _kv_list_to_dict(raw_list: Any) -> Dict[str, str]:
    res: Dict[str, str] = {}
    if not isinstance(raw_list, list):
        return res
    for i in range(0, len(raw_list) - 1, 2):
        k = str(raw_list[i] or "").strip().lower()
        v = str(raw_list[i + 1] or "")
        if k:
            res[k] = v
    return res


def _extract_bodystructure_parts(
    node: Any,
    prefix: str = "",
    text_parts: Optional[List[Tuple[str, str, Optional[str], str]]] = None,
    attachments: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Tuple[str, str, Optional[str], str]], List[Dict[str, Any]]]:
    """Walk parsed IMAP BODYSTRUCTURE tree -> (text_parts, lazy_attachments)."""
    if text_parts is None:
        text_parts = []
    if attachments is None:
        attachments = []
    if not isinstance(node, list) or not node:
        return text_parts, attachments

    if isinstance(node[0], list):
        # Multipart container: leading list elements are child MIME parts
        idx = 1
        for child in node:
            if isinstance(child, list):
                child_id = f"{prefix}.{idx}" if prefix else str(idx)
                _extract_bodystructure_parts(child, child_id, text_parts, attachments)
                idx += 1
            else:
                break
        return text_parts, attachments

    # Leaf MIME part: [type, subtype, params, content_id, desc, encoding, octets, ...]
    part_id = prefix or "1"
    mtype = str(node[0] or "application").lower()
    msub = str(node[1] or "octet-stream").lower() if len(node) > 1 else "octet-stream"
    ctype = f"{mtype}/{msub}"
    params = _kv_list_to_dict(node[2] if len(node) > 2 else None)
    cid = str(node[3] or "").strip().strip("<>") if len(node) > 3 else ""
    encoding = str(node[5] or "7bit").lower() if len(node) > 5 else "7bit"
    octets = int(node[6]) if len(node) > 6 and isinstance(node[6], int) else 0

    disp_type = ""
    disp_params: Dict[str, str] = {}
    for ext in node[7:]:
        if isinstance(ext, list) and ext and isinstance(ext[0], str):
            cand = ext[0].strip().lower()
            if cand in ("attachment", "inline"):
                disp_type = cand
                if len(ext) > 1 and isinstance(ext[1], list):
                    disp_params = _kv_list_to_dict(ext[1])
                break

    raw_fname = (
        disp_params.get("filename")
        or disp_params.get("filename*")
        or params.get("name")
        or params.get("name*")
        or ""
    )
    decoded_fname = _decode_rfc2231_or_mime_name(raw_fname) if raw_fname else ""
    is_att = (
        disp_type == "attachment"
        or bool(decoded_fname)
        or (bool(cid) and not ctype.startswith("text/"))
        or (mtype not in ("text", "multipart", "message"))
    )

    if is_att:
        fname = _safe_filename(
            decoded_fname
            or (f"inline_{cid}{mimetypes.guess_extension(ctype) or ''}" if cid else f"part_{part_id}{mimetypes.guess_extension(ctype) or '.bin'}")
        )
        est_size = int(octets * 0.75) if encoding == "base64" else octets
        attachments.append(
            {
                "filename": fname,
                "content_type": ctype,
                "size_bytes": max(0, est_size),
                "storage_path": f"imap://{part_id}|{encoding}",
                "content_id": cid,
            }
        )
    elif ctype in ("text/plain", "text/html") and octets <= 1_500_000:
        text_parts.append((part_id, ctype, params.get("charset"), encoding))

    return text_parts, attachments


def _parse_bodystructure_batch(fetched: Any) -> Dict[str, Tuple[Any, str]]:
    """Return {uid: (bodystructure_tree, flags_str)} from a batch UID FETCH BODYSTRUCTURE response."""
    result: Dict[str, Tuple[Any, str]] = {}
    for line in _flatten_imap_fetch_items(fetched):
        m_uid = re.search(rb"\bUID\s+(\d+)", line)
        m_bs = re.search(rb"\bBODYSTRUCTURE\s+", line, re.IGNORECASE)
        if not m_uid or not m_bs:
            continue
        uid = m_uid.group(1).decode("ascii")
        m_fl = re.search(rb"\bFLAGS\s+\(([^)]*)\)", line)
        flags_str = m_fl.group(1).decode("ascii", errors="ignore") if m_fl else ""
        try:
            tree, _ = _parse_imap_sexp(line, m_bs.end())
            if isinstance(tree, list):
                result[uid] = (tree, flags_str)
        except Exception:
            continue
    return result


def _parse_partial_sections_response(fetched: Any) -> Tuple[bytes, Dict[str, bytes], str]:
    """Parse UID FETCH (FLAGS BODY.PEEK[HEADER] BODY.PEEK[p1] ...) -> (header_bytes, {part_id: bytes}, flags)."""
    header_bytes = b""
    sections: Dict[str, bytes] = {}
    flags_parts: List[str] = []
    for item in fetched or []:
        if isinstance(item, tuple) and len(item) >= 2:
            meta = item[0] or b""
            payload = item[1] or b""
            m_fl = re.search(rb"\bFLAGS\s+\(([^)]*)\)", meta)
            if m_fl:
                flags_parts.append(m_fl.group(1).decode("ascii", errors="ignore"))
            m_sec = re.search(rb"BODY\[([^\]]+)\]", meta, re.IGNORECASE)
            if m_sec:
                sec_name = m_sec.group(1).decode("ascii", errors="ignore").strip().upper()
                if sec_name == "HEADER":
                    header_bytes = payload
                else:
                    sections[sec_name] = payload
        elif isinstance(item, bytes):
            m_fl = re.search(rb"\bFLAGS\s+\(([^)]*)\)", item)
            if m_fl:
                flags_parts.append(m_fl.group(1).decode("ascii", errors="ignore"))
    return header_bytes, sections, " ".join(flags_parts)


def _build_message_from_partial(
    header_bytes: bytes,
    part_payloads: Dict[str, bytes],
    text_parts: List[Tuple[str, str, Optional[str], str]],
    lazy_attachments: List[Dict[str, Any]],
    account_id: int,
    remote_uid: str,
    folder: str,
    remote_folder: str,
    is_read: bool,
    is_starred: bool,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    msg = email.message_from_bytes(header_bytes)
    from_name_raw, from_addr = parseaddr(msg.get("From", ""))
    sender_name = decode_mime_words(from_name_raw) or from_addr
    sender_email = (from_addr or "").strip()

    to_list = [decode_mime_words(v) for v in msg.get_all("To", [])]
    cc_list = [decode_mime_words(v) for v in msg.get_all("Cc", [])]
    subject = decode_mime_words(msg.get("Subject", "")) or "(无主题)"
    date_iso = _parse_date_iso(msg.get("Date"))
    message_id = (msg.get("Message-ID") or "").strip()
    in_reply_to = (msg.get("In-Reply-To") or "").strip()

    header_lines = []
    for k in ("From", "To", "Cc", "Date", "Subject", "Message-ID", "Reply-To", "Return-Path", "X-Mailer"):
        v = msg.get(k)
        if v:
            header_lines.append(f"{k}: {decode_mime_words(v)}")
    raw_headers = "\n".join(header_lines)

    body_text_parts: List[str] = []
    body_html_parts: List[str] = []
    for part_id, ctype, charset, encoding in text_parts:
        raw_part = part_payloads.get(part_id.upper())
        if not raw_part:
            continue
        decoded_bytes = _decode_transfer_bytes(raw_part, encoding)
        text = _decode_text_bytes(decoded_bytes, charset)
        if ctype == "text/html":
            body_html_parts.append(text)
        else:
            body_text_parts.append(text)

    body_html = "\n".join(body_html_parts).strip()
    body_text = "\n".join(body_text_parts).strip()
    if not body_text and body_html:
        body_text = _strip_html_to_text(body_html)
    snippet = _make_snippet(body_text or subject)

    msg_dict = {
        "account_id": account_id,
        "remote_uid": remote_uid,
        "message_id": message_id,
        "folder": folder,
        "remote_folder": remote_folder,
        "sender_name": sender_name,
        "sender_email": sender_email,
        "recipients": ", ".join(to_list),
        "cc": ", ".join(cc_list),
        "subject": subject,
        "snippet": snippet,
        "body_text": body_text,
        "body_html": body_html,
        "raw_headers": raw_headers,
        "date_iso": date_iso,
        "is_read": is_read,
        "is_starred": is_starred,
        "in_reply_to": in_reply_to,
    }
    return msg_dict, lazy_attachments


def _fetch_and_save_large_messages(
    conn: imaplib.IMAP4,
    large_metas: List[Tuple[str, int, str]],
    user_id: int,
    account_id: int,
    remote_folder: str,
    local_folder: str,
) -> Tuple[int, List[str]]:
    """Fast partial sync for >512 KB emails: fetch BODYSTRUCTURE + HEADER + text/html only (skip huge attachments)."""
    if not large_metas:
        return 0, []
    _set_imap_timeout(conn, FETCH_TIMEOUT)
    uids = [m[0] for m in large_metas]
    bs_map: Dict[str, Tuple[Any, str]] = {}
    try:
        typ, bs_fetched = conn.uid("FETCH", ",".join(uids), "(UID FLAGS BODYSTRUCTURE)")
        if typ == "OK" and bs_fetched:
            bs_map = _parse_bodystructure_batch(bs_fetched)
    except Exception:
        bs_map = {}

    parsed_items: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
    saved_uids: List[str] = []

    for uid, size_bytes, meta_flags in large_metas:
        bs_entry = bs_map.get(uid)
        if bs_entry:
            bs_tree, bs_flags = bs_entry
            text_parts, lazy_atts = _extract_bodystructure_parts(bs_tree)
            # Request only HEADER + up to 4 text/html body sections (typically <30 KB even for 155 MB emails!)
            req_sections = ["BODY.PEEK[HEADER]"] + [f"BODY.PEEK[{p[0]}]" for p in text_parts[:4]]
            fetch_spec = f"(FLAGS {' '.join(req_sections)})"
            try:
                typ, part_resp = conn.uid("FETCH", uid, fetch_spec)
                if typ == "OK" and part_resp:
                    header_bytes, part_payloads, resp_flags = _parse_partial_sections_response(part_resp)
                    if header_bytes:
                        flags_str = resp_flags or bs_flags or meta_flags
                        is_read = ("\\Seen" in flags_str) or (local_folder == "SENT")
                        is_starred = "\\Flagged" in flags_str
                        msg_dict, atts = _build_message_from_partial(
                            header_bytes=header_bytes,
                            part_payloads=part_payloads,
                            text_parts=text_parts[:4],
                            lazy_attachments=lazy_atts,
                            account_id=account_id,
                            remote_uid=uid,
                            folder=local_folder,
                            remote_folder=remote_folder,
                            is_read=is_read,
                            is_starred=is_starred,
                        )
                        parsed_items.append((msg_dict, atts))
                        saved_uids.append(uid)
                        continue
            except Exception:
                pass

        # Fallback if BODYSTRUCTURE failed: only download full body if reasonably small (<= 6 MB);
        # for gigantic emails (> 6 MB), fetch HEADER only so sync never stalls or OOMs.
        if size_bytes <= 6_000_000:
            single = _fetch_single_uid_fallback(conn, uid)
            if single:
                raw_bytes, fetched_flags = single
                flags_str = fetched_flags or meta_flags
                is_read = ("\\Seen" in flags_str) or (local_folder == "SENT")
                is_starred = "\\Flagged" in flags_str
                try:
                    msg_dict, atts = _parse_raw_email(
                        raw_bytes=raw_bytes,
                        account_id=account_id,
                        remote_uid=uid,
                        folder=local_folder,
                        remote_folder=remote_folder,
                        is_read=is_read,
                        is_starred=is_starred,
                    )
                    parsed_items.append((msg_dict, atts))
                    saved_uids.append(uid)
                except Exception:
                    pass
        else:
            try:
                typ, hdr_resp = conn.uid("FETCH", uid, "(FLAGS BODY.PEEK[HEADER])")
                if typ == "OK" and hdr_resp:
                    header_bytes, _, resp_flags = _parse_partial_sections_response(hdr_resp)
                    if header_bytes:
                        flags_str = resp_flags or meta_flags
                        is_read = ("\\Seen" in flags_str) or (local_folder == "SENT")
                        is_starred = "\\Flagged" in flags_str
                        msg_dict, atts = _build_message_from_partial(
                            header_bytes=header_bytes,
                            part_payloads={},
                            text_parts=[],
                            lazy_attachments=[],
                            account_id=account_id,
                            remote_uid=uid,
                            folder=local_folder,
                            remote_folder=remote_folder,
                            is_read=is_read,
                            is_starred=is_starred,
                        )
                        parsed_items.append((msg_dict, atts))
                        saved_uids.append(uid)
            except Exception:
                pass

    inserted = save_messages_batch(user_id, parsed_items) if parsed_items else 0
    return inserted, saved_uids


def fetch_lazy_attachment(user_id: int, att: Dict[str, Any]) -> Optional[bytes]:
    """On-demand download of a large attachment stored as `imap://<part_id>|<encoding>`."""
    storage_path = att.get("storage_path") or ""
    if not storage_path.startswith("imap://"):
        return None
    spec = storage_path[len("imap://") :]
    if "|" in spec:
        part_id, encoding = spec.split("|", 1)
    else:
        part_id, encoding = spec, "base64"
    part_id = part_id.strip()
    if not re.match(r"^[0-9]+(\.[0-9]+)*$", part_id):
        return None

    account_id = att.get("account_id")
    remote_folder = att.get("remote_folder") or "INBOX"
    remote_uid = str(att.get("remote_uid") or "").strip()
    if not account_id or not remote_uid:
        return None

    account = get_account(int(account_id), user_id=user_id, include_secret=True)
    if not account or account.get("is_demo"):
        return None

    conn = None
    try:
        conn = _open_imap(account["imap_host"], account["imap_port"], account["imap_security"])
        conn.login(account["email"], account["password"])
        _send_imap_id(conn)
        _set_imap_timeout(conn, 120)
        typ, _ = conn.select(_quote_imap_folder(remote_folder), readonly=True)
        if typ != "OK":
            return None
        typ, fetched = conn.uid("FETCH", remote_uid, f"(BODY.PEEK[{part_id}])")
        if typ != "OK" or not fetched:
            return None
        raw_part = None
        for item in fetched:
            if isinstance(item, tuple) and len(item) >= 2 and item[1] is not None:
                raw_part = item[1]
                break
        if raw_part is None:
            return None

        data = _decode_transfer_bytes(raw_part, encoding)
        # Cache reasonably sized attachments locally so repeat views/downloads are instant
        if len(data) <= MAX_LAZY_CACHE_BYTES:
            try:
                ensure_directories()
                acc_dir = ATTACHMENTS_DIR / f"acc_{account_id}"
                acc_dir.mkdir(parents=True, exist_ok=True)
                fname = _safe_filename(att.get("filename") or "attachment.bin")
                disk_name = f"{secrets.token_hex(6)}_{fname}"
                (acc_dir / disk_name).write_bytes(data)
                update_attachment_storage(int(att["id"]), f"acc_{account_id}/{disk_name}", len(data))
            except Exception:
                pass
        return data
    except Exception:
        return None
    finally:
        if conn:
            try:
                conn.logout()
            except Exception:
                pass


def sync_account(user_id: int, account_id: int, limit: int = DEFAULT_SYNC_LIMIT) -> Dict[str, Any]:
    account = get_account(account_id, user_id=user_id, include_secret=True)
    if not account:
        return {"ok": False, "error": "账号不存在或无权访问", "fetched": 0}

    if account["is_demo"]:
        update_account_sync_state(account_id, "ok", "演示账号无需联网同步", fetched_count=0, log_entry=True)
        return {"ok": True, "fetched": 0, "message": "演示账号状态已是最新"}

    update_account_sync_state(account_id, "syncing")
    ensure_directories()
    conn = None
    fetched_new = 0
    try:
        conn = _open_imap(account["imap_host"], account["imap_port"], account["imap_security"])
        conn.login(account["email"], account["password"])
        _send_imap_id(conn)

        folders_to_sync: List[Tuple[str, str, int, bool]] = [("INBOX", "INBOX", limit, False)]
        sent_remote, sent_from_cache = _get_cached_sent_folder(conn, account)
        if sent_remote:
            folders_to_sync.append((sent_remote, "SENT", min(15, limit), sent_from_cache))

        # Preload existing UIDs via lock-free read-only SQLite connection
        from .database import get_readonly_conn

        with get_readonly_conn() as db:
            existing_rows = db.execute(
                "SELECT remote_folder, remote_uid FROM messages WHERE account_id = ? AND remote_uid != ''",
                (account_id,),
            ).fetchall()
        existing_set: Set[Tuple[str, str]] = {(r["remote_folder"], r["remote_uid"]) for r in existing_rows}

        for remote_folder, local_folder, folder_limit, from_cache in folders_to_sync:
            select_name = _quote_imap_folder(remote_folder)
            typ, sel_data = conn.select(select_name, readonly=True)
            if typ != "OK" and from_cache:
                # Cached SENT folder name changed; re-detect once
                _invalidate_sent_folder_cache(account)
                fresh_sent = _detect_sent_folder(conn)
                if not fresh_sent or fresh_sent == remote_folder:
                    continue
                remote_folder = fresh_sent
                with _SENT_CACHE_LOCK:
                    _SENT_FOLDER_CACHE[(account["id"], account["imap_host"], account["email"])] = fresh_sent
                typ, sel_data = conn.select(_quote_imap_folder(remote_folder), readonly=True)
            if typ != "OK":
                continue

            recent_metas = _list_recent_folder_metas(conn, sel_data, folder_limit)
            missing_metas = [m for m in recent_metas if (remote_folder, m[0]) not in existing_set]
            if not missing_metas:
                continue

            # Split >512 KB attachment-heavy emails into fast BODYSTRUCTURE partial sync (header + text only)
            normal_metas = [m for m in missing_metas if m[1] <= LARGE_MESSAGE_THRESHOLD]
            large_metas = [m for m in missing_metas if m[1] > LARGE_MESSAGE_THRESHOLD]

            # 1) Normal emails: fast size-aware batch fetch (with 2-connection parallel split for large syncs)
            if normal_metas:
                batches = _build_adaptive_batches(normal_metas)
                if batches:
                    # Always pull and persist the very first batch (newest 6-10 emails) immediately
                    ins0, uids0 = _fetch_and_save_batches(
                        conn, [batches[0]], user_id, account_id, remote_folder, local_folder
                    )
                    fetched_new += ins0
                    for u in uids0:
                        existing_set.add((remote_folder, u))

                    rem_batches = batches[1:]
                    if rem_batches:
                        rem_count = sum(len(b) for b in rem_batches)
                        if len(rem_batches) >= 2 and rem_count >= PARALLEL_SPLIT_MIN_REMAINING:
                            primary_batches = rem_batches[0::2]
                            secondary_batches = rem_batches[1::2]
                            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                                f1 = pool.submit(
                                    _fetch_and_save_batches,
                                    conn,
                                    primary_batches,
                                    user_id,
                                    account_id,
                                    remote_folder,
                                    local_folder,
                                )
                                f2 = pool.submit(
                                    _run_secondary_imap_worker,
                                    account,
                                    remote_folder,
                                    local_folder,
                                    secondary_batches,
                                    user_id,
                                )
                                ins1, uids1 = f1.result()
                                ok2, ins2, uids2 = f2.result()

                            fetched_new += ins1 + ins2
                            for u in uids1 + uids2:
                                existing_set.add((remote_folder, u))

                            if not ok2:
                                ins_fb, uids_fb = _fetch_and_save_batches(
                                    conn, secondary_batches, user_id, account_id, remote_folder, local_folder
                                )
                                fetched_new += ins_fb
                                for u in uids_fb:
                                    existing_set.add((remote_folder, u))
                        else:
                            ins_rem, uids_rem = _fetch_and_save_batches(
                                conn, rem_batches, user_id, account_id, remote_folder, local_folder
                            )
                            fetched_new += ins_rem
                            for u in uids_rem:
                                existing_set.add((remote_folder, u))

            # 2) Large emails (>512 KB): fetch BODYSTRUCTURE + HEADER + text/html only; attachments load lazily
            if large_metas:
                ins_lg, uids_lg = _fetch_and_save_large_messages(
                    conn, large_metas, user_id, account_id, remote_folder, local_folder
                )
                fetched_new += ins_lg
                for u in uids_lg:
                    existing_set.add((remote_folder, u))

        update_account_sync_state(
            account_id,
            "ok",
            f"同步成功，新增 {fetched_new} 封邮件",
            fetched_count=fetched_new,
            log_entry=True,
        )
        return {"ok": True, "fetched": fetched_new, "message": f"同步完成，新增 {fetched_new} 封邮件"}
    except Exception as exc:
        err = _friendly_error(exc, "IMAP 同步", account["imap_host"], account["imap_port"])
        update_account_sync_state(account_id, "error", err, fetched_count=fetched_new, log_entry=True)
        return {"ok": False, "fetched": fetched_new, "error": err}
    finally:
        if conn:
            try:
                conn.logout()
            except Exception:
                pass


def sync_remote_flag(account_id: int, remote_folder: str, remote_uid: str, flag: str, enable: bool) -> None:
    """Best-effort sync of \\Seen or \\Flagged back to the IMAP server."""
    if not remote_uid or not remote_folder:
        return
    account = get_account(account_id, include_secret=True)
    if not account or account["is_demo"]:
        return
    conn = None
    try:
        conn = _open_imap(account["imap_host"], account["imap_port"], account["imap_security"])
        conn.login(account["email"], account["password"])
        _send_imap_id(conn)
        select_name = f'"{remote_folder}"' if " " in remote_folder else remote_folder
        typ, _ = conn.select(select_name, readonly=False)
        if typ == "OK":
            op = "+FLAGS.SILENT" if enable else "-FLAGS.SILENT"
            conn.uid("STORE", remote_uid, op, f"({flag})")
    except Exception:
        pass
    finally:
        if conn:
            try:
                conn.logout()
            except Exception:
                pass


def _split_addresses(raw: str) -> List[str]:
    if not raw:
        return []
    parts = re.split(r"[,;，；\n]+", raw)
    return [p.strip() for p in parts if p.strip() and "@" in p]


def send_email(user_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Send an email via SMTP (or simulate for demo accounts) and save it in SENT."""
    account_id = int(payload.get("account_id") or 0)
    account = get_account(account_id, user_id=user_id, include_secret=True)
    if not account:
        return {"ok": False, "error": "请选择属于当前用户的有效发件邮箱账号"}

    to_raw = sanitize_header_value(payload.get("to") or "")
    cc_raw = sanitize_header_value(payload.get("cc") or "")
    bcc_raw = sanitize_header_value(payload.get("bcc") or "")
    subject = sanitize_header_value(payload.get("subject") or "") or "(无主题)"
    body_html = payload.get("body_html") or ""
    body_text = payload.get("body_text") or _strip_html_to_text(body_html)
    in_reply_to = sanitize_header_value(payload.get("in_reply_to") or "")
    raw_attachments = payload.get("attachments") or []

    to_addrs = _split_addresses(to_raw)
    cc_addrs = _split_addresses(cc_raw)
    bcc_addrs = _split_addresses(bcc_raw)
    all_rcpts = to_addrs + cc_addrs + bcc_addrs

    if not to_addrs:
        return {"ok": False, "error": "请至少填写一位有效的收件人邮箱地址"}

    msg = EmailMessage()
    safe_display = sanitize_header_value(account["display_name"])
    try:
        msg["From"] = Address(display_name=safe_display, addr_spec=account["email"])
    except Exception:
        msg["From"] = formataddr((safe_display, account["email"]))
    msg["To"] = ", ".join(to_addrs)
    if cc_addrs:
        msg["Cc"] = ", ".join(cc_addrs)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg_id_header = make_msgid(domain=account["email"].split("@")[-1])
    msg["Message-ID"] = msg_id_header
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to

    msg.set_content(body_text or "")
    has_rich_html = bool(
        body_html
        and re.search(
            r"<(?:b|strong|i|em|u|a|ul|ol|li|h[1-6]|table|img|blockquote|span|font|hr|p|div|br)\b",
            body_html,
            re.IGNORECASE,
        )
    )
    if has_rich_html:
        html_doc = (
            body_html
            if re.search(r"(?i)<html\b|<!doctype", body_html)
            else f'<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>{body_html}</body></html>'
        )
        msg.add_alternative(html_doc, subtype="html")

    # Decode & persist attachments
    ensure_directories()
    acc_dir = ATTACHMENTS_DIR / f"acc_{account_id}"
    saved_attachments: List[Dict[str, Any]] = []
    for item in raw_attachments:
        fname = _safe_filename(item.get("filename") or "attachment.bin")
        b64_data = item.get("content_base64") or ""
        if "," in b64_data and b64_data.startswith("data:"):
            b64_data = b64_data.split(",", 1)[1]
        try:
            raw_bytes = base64.b64decode(b64_data)
        except Exception:
            continue
        ctype = item.get("content_type") or mimetypes.guess_type(fname)[0] or "application/octet-stream"
        maintype, subtype = ctype.split("/", 1) if "/" in ctype else ("application", "octet-stream")
        msg.add_attachment(raw_bytes, maintype=maintype, subtype=subtype, filename=fname)

        acc_dir.mkdir(parents=True, exist_ok=True)
        disk_name = f"sent_{secrets.token_hex(6)}_{fname}"
        (acc_dir / disk_name).write_bytes(raw_bytes)
        saved_attachments.append(
            {
                "filename": fname,
                "content_type": ctype,
                "size_bytes": len(raw_bytes),
                "storage_path": f"acc_{account_id}/{disk_name}",
                "content_id": "",
                "content_blob": raw_bytes if (USE_POSTGRES and len(raw_bytes) <= 1024 * 1024) else None,
            }
        )

    # Real SMTP delivery for non-demo accounts
    if not account["is_demo"]:
        server = None
        try:
            server = _open_smtp(account["smtp_host"], account["smtp_port"], account["smtp_security"])
            server.login(account["email"], account["password"])
            refused = server.send_message(msg, from_addr=account["email"], to_addrs=all_rcpts)
            if refused:
                details = "; ".join(f"{addr}: {info}" for addr, info in refused.items())
                return {"ok": False, "error": f"部分或全部收件人被 SMTP 服务器拒收：{details}"}
        except Exception as exc:
            return {
                "ok": False,
                "error": _friendly_error(exc, "SMTP 发送", account["smtp_host"], account["smtp_port"]),
            }
        finally:
            if server:
                try:
                    server.quit()
                except Exception:
                    pass

    # Save copy in local SENT folder
    now = utc_now_iso()
    saved_id, _ = save_message_with_attachments(
        user_id,
        {
            "account_id": account_id,
            "remote_uid": "",
            "message_id": msg_id_header,
            "folder": "SENT",
            "remote_folder": "SENT",
            "sender_name": account["display_name"],
            "sender_email": account["email"],
            "recipients": ", ".join(to_addrs),
            "cc": ", ".join(cc_addrs),
            "subject": subject,
            "snippet": _make_snippet(body_text or subject),
            "body_text": body_text,
            "body_html": body_html,
            "raw_headers": f"From: {account['email']}\nTo: {', '.join(to_addrs)}\nSubject: {subject}",
            "date_iso": now,
            "is_read": True,
            "is_starred": False,
            "in_reply_to": in_reply_to,
        },
        attachments=saved_attachments,
    )

    mode_note = "（演示模式：已保存至已发送）" if account["is_demo"] else "邮件已通过真实 SMTP 服务器发送成功！"
    return {"ok": True, "message_id": saved_id, "message": mode_note, "is_demo": account["is_demo"]}


# ---------------- Safe HTML Email Sanitizer (DOM-based allowlist) ----------------

def prepare_safe_html(
    raw_html: str,
    attachments: List[Dict[str, Any]],
    block_remote_images: bool = True,
) -> Tuple[str, bool]:
    """Sanitize email HTML with strict DOM allowlist & resolve cid: attachments."""
    return sanitize_email_html_dom(raw_html, attachments, block_remote_images=block_remote_images)
