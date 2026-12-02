"""Real IMAP & SMTP engine with NetEase IMAP ID support, MIME parsing, and safe HTML sanitization."""
import base64
import email
import html
import imaplib
import mimetypes
import re
import secrets
import smtplib
import socket
import ssl
from datetime import datetime, timezone
from email.header import Header, decode_header
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import ATTACHMENTS_DIR, DEFAULT_SYNC_LIMIT, ensure_directories
from .database import (
    get_account,
    save_message_with_attachments,
    update_account_sync_state,
    utc_now_iso,
)
from .providers import get_provider
from .security import sanitize_email_html_dom, sanitize_header_value, validate_mail_endpoint

# Enable RFC 2971 IMAP ID command (critical for NetEase 163 / 126 / Yeah / 网易企业邮)
if "ID" not in imaplib.Commands:
    imaplib.Commands["ID"] = ("AUTH", "NONAUTH", "SELECTED")

CONNECT_TIMEOUT = 15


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
    if "ssl" in low or "wrong version number" in low:
        return f"{stage} SSL/TLS 握手失败（{host}:{port}）：请核对端口与加密模式是否匹配（SSL 通常为 993/465，STARTTLS 为 143/587）。"
    return f"{stage} 失败（{host}:{port}）：{text}"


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
    """Verify both IMAP and SMTP credentials & connectivity before saving."""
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

    imap_ok = False
    smtp_ok = False
    imap_msg = ""
    smtp_msg = ""
    inbox_count = 0

    # 1. Test IMAP
    conn = None
    try:
        conn = _open_imap(imap_host, imap_port, imap_security)
        conn.login(email_addr, password)
        _send_imap_id(conn)
        typ, data = conn.select("INBOX", readonly=True)
        if typ != "OK":
            raise RuntimeError(f"无法打开 INBOX：{data}")
        try:
            inbox_count = int(data[0].decode()) if data and data[0] else 0
        except Exception:
            inbox_count = 0
        imap_ok = True
        imap_msg = f"IMAP 收信正常（收件箱共 {inbox_count} 封）"
    except Exception as exc:
        imap_msg = _friendly_error(exc, "IMAP 收信", imap_host, imap_port)
    finally:
        if conn:
            try:
                conn.logout()
            except Exception:
                pass

    # 2. Test SMTP
    server = None
    try:
        server = _open_smtp(smtp_host, smtp_port, smtp_security)
        server.login(email_addr, password)
        smtp_ok = True
        smtp_msg = "SMTP 发信认证通过"
    except Exception as exc:
        smtp_msg = _friendly_error(exc, "SMTP 发信", smtp_host, smtp_port)
    finally:
        if server:
            try:
                server.quit()
            except Exception:
                pass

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


def sync_account(user_id: int, account_id: int, limit: int = DEFAULT_SYNC_LIMIT) -> Dict[str, Any]:
    account = get_account(account_id, user_id=user_id, include_secret=True)
    if not account:
        return {"ok": False, "error": "账号不存在或无权访问", "fetched": 0}

    if account["is_demo"]:
        update_account_sync_state(account_id, "ok", "演示账号无需联网同步", fetched_count=0, log_entry=True)
        return {"ok": True, "fetched": 0, "message": "演示账号状态已是最新"}

    update_account_sync_state(account_id, "syncing")
    conn = None
    fetched_new = 0
    try:
        conn = _open_imap(account["imap_host"], account["imap_port"], account["imap_security"])
        conn.login(account["email"], account["password"])
        _send_imap_id(conn)

        folders_to_sync: List[Tuple[str, str, int]] = [("INBOX", "INBOX", limit)]
        sent_remote = _detect_sent_folder(conn)
        if sent_remote:
            folders_to_sync.append((sent_remote, "SENT", min(15, limit)))

        # Preload existing UIDs per remote folder to avoid re-downloading bodies
        from .database import get_conn

        with get_conn() as db:
            existing_rows = db.execute(
                "SELECT remote_folder, remote_uid FROM messages WHERE account_id = ? AND remote_uid != ''",
                (account_id,),
            ).fetchall()
        existing_set = {(r["remote_folder"], r["remote_uid"]) for r in existing_rows}

        for remote_folder, local_folder, folder_limit in folders_to_sync:
            select_name = f'"{remote_folder}"' if " " in remote_folder else remote_folder
            typ, _ = conn.select(select_name, readonly=True)
            if typ != "OK":
                continue

            typ, uid_data = conn.uid("SEARCH", None, "ALL")
            if typ != "OK" or not uid_data or not uid_data[0]:
                continue

            all_uids = uid_data[0].decode("ascii", errors="ignore").split()
            recent_uids = all_uids[-folder_limit:] if len(all_uids) > folder_limit else all_uids
            recent_uids.reverse()  # newest first

            for uid in recent_uids:
                if (remote_folder, uid) in existing_set:
                    continue
                typ, fetched = conn.uid("FETCH", uid, "(FLAGS BODY.PEEK[])")
                if typ != "OK" or not fetched:
                    continue

                raw_bytes = None
                flags_bytes = b""
                for item in fetched:
                    if isinstance(item, tuple) and len(item) >= 2:
                        flags_bytes += item[0] or b""
                        raw_bytes = item[1]
                if not raw_bytes:
                    continue

                flags_str = flags_bytes.decode("ascii", errors="ignore")
                is_read = ("\\Seen" in flags_str) or (local_folder == "SENT")
                is_starred = "\\Flagged" in flags_str

                msg_dict, atts = _parse_raw_email(
                    raw_bytes=raw_bytes,
                    account_id=account_id,
                    remote_uid=uid,
                    folder=local_folder,
                    remote_folder=remote_folder,
                    is_read=is_read,
                    is_starred=is_starred,
                )
                _, inserted = save_message_with_attachments(user_id, msg_dict, attachments=atts)
                if inserted:
                    fetched_new += 1
                    existing_set.add((remote_folder, uid))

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
    msg["From"] = formataddr((str(Header(safe_display, "utf-8")), account["email"]))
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
    if body_html:
        msg.add_alternative(body_html, subtype="html")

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
            }
        )

    # Real SMTP delivery for non-demo accounts
    if not account["is_demo"]:
        server = None
        try:
            server = _open_smtp(account["smtp_host"], account["smtp_port"], account["smtp_security"])
            server.login(account["email"], account["password"])
            server.send_message(msg, from_addr=account["email"], to_addrs=all_rcpts)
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
