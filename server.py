"""OmniMail (全邮汇) Multi-User Hardened HTTP & REST API Server (Python stdlib only)."""
import concurrent.futures
import gzip
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import traceback
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

from backend.classifier import CATEGORIES
from backend.config import ATTACHMENTS_DIR, HOST, MAX_UPLOAD_BYTES, PORT, STATIC_DIR, USE_POSTGRES, ensure_directories
from backend.crypto import derive_session_signing_key
from backend.database import (
    admin_delete_user,
    admin_set_user_active,
    authenticate_user,
    bulk_update_messages,
    bump_user_session_version,
    change_user_password,
    count_users,
    create_account,
    create_rule,
    delete_account,
    delete_all_demo_accounts,
    delete_draft,
    delete_message_permanently,
    delete_rule,
    get_account,
    get_attachment,
    get_fast_counts,
    get_message_detail,
    get_setting,
    get_summary_stats,
    get_user_by_id,
    get_user_setting,
    get_user_settings,
    init_db,
    list_accounts,
    list_all_users,
    list_drafts,
    list_messages,
    list_rules,
    prewarm_db_pool,
    reclassify_all_messages,
    register_user,
    save_draft,
    set_setting,
    set_user_setting,
    update_account,
    update_message_flags,
    update_rule,
)
from backend.demo_data import seed_demo_data
from backend.mail_client import (
    fetch_lazy_attachment,
    prepare_safe_html,
    send_email,
    sync_account,
    sync_remote_flag,
    test_connection,
)
from backend.providers import PROVIDERS, detect_provider_by_email, get_provider
from backend.security import (
    RATE_LIMITER,
    list_security_events,
    record_security_event,
    validate_mail_endpoint,
)

SESSION_COOKIE = "omnimail_session"
_SESSION_TTL = 7 * 24 * 3600  # 7 days
_APP_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "frame-src 'self' blob:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)


def _is_public_bind() -> bool:
    return HOST not in ("127.0.0.1", "localhost", "::1")


def _is_registration_allowed() -> bool:
    if count_users() == 0:
        return True
    env_val = os.environ.get("MAILHUB_ALLOW_REGISTRATION", "").strip().lower()
    if env_val in ("0", "false", "no"):
        return False
    if env_val in ("1", "true", "yes"):
        return True
    return get_setting("allow_registration", "true") == "true"


def _make_user_session_token(user: Dict[str, Any]) -> str:
    uid = str(user["id"])
    ver = str(user["session_version"])
    exp = str(int(time.time()) + _SESSION_TTL)
    nonce = secrets.token_hex(12)
    payload = f"{uid}.{ver}.{exp}.{nonce}"
    sig = hmac.new(derive_session_signing_key(), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_user_session_token(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 5:
        return None
    uid_s, ver_s, exp_s, nonce, sig = parts
    try:
        uid = int(uid_s)
        if int(exp_s) < int(time.time()):
            return None
    except ValueError:
        return None
    expected = hmac.new(
        derive_session_signing_key(),
        f"{uid_s}.{ver_s}.{exp_s}.{nonce}".encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    user = get_user_by_id(uid)
    if not user or not user["is_active"]:
        return None
    if str(user["session_version"]) != ver_s:
        return None
    return user


class HardenedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class MailHubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OmniMail"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        try:
            self.request.settimeout(30.0)
        except OSError:
            pass

    def log_message(self, format: str, *args: Any) -> None:
        path_only = urlparse(self.path).path
        status = args[1] if len(args) > 1 else ""
        sys.stdout.write(f"[{time.strftime('%H:%M:%S')}] {self.command} {path_only} -> {status}\n")
        sys.stdout.flush()

    def _client_ip(self) -> str:
        trust_proxy = os.environ.get("MAILHUB_TRUST_PROXY", "").lower() in ("1", "true", "yes")
        if trust_proxy:
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                return xff
        return self.client_address[0] if self.client_address else "unknown"

    def _is_https_request(self) -> bool:
        if os.environ.get("MAILHUB_COOKIE_SECURE", "").lower() in ("1", "true", "yes"):
            return True
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower().strip()
        return proto == "https"

    def _build_session_cookie(self, token: str, max_age: int) -> str:
        parts = [
            f"{SESSION_COOKIE}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={max_age}",
        ]
        if self._is_https_request():
            parts.append("Secure")
        return "; ".join(parts)

    def _send_security_headers(self, csp: Optional[str] = _APP_CSP, frame_options: str = "DENY") -> None:
        if csp:
            self.send_header("Content-Security-Policy", csp)
        if frame_options:
            self.send_header("X-Frame-Options", frame_options)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if self._is_https_request():
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    def _check_host_allowed(self) -> bool:
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        if not host_hdr:
            return False
        hostname = host_hdr.split(":", 1)[0] if not host_hdr.startswith("[") else host_hdr.split("]", 1)[0] + "]"
        allowed_env = os.environ.get("MAILHUB_ALLOWED_HOSTS", "").strip()
        if allowed_env:
            allowed = {h.strip().lower() for h in allowed_env.split(",") if h.strip()}
            allowed.update({"127.0.0.1", "localhost", "[::1]"})
            if hostname not in allowed:
                record_security_event("host_blocked", "high", f"拦截非法 Host 请求头：{host_hdr}", self._client_ip())
                self._send_json({"ok": False, "error": "非法访问主机头"}, status=403)
                return False
            return True

        if HOST in ("127.0.0.1", "localhost", "::1"):
            if hostname not in ("127.0.0.1", "localhost", "[::1]"):
                record_security_event("dns_rebinding_blocked", "high", f"已拦截疑似 DNS Rebinding 请求 Host={host_hdr}", self._client_ip())
                self._send_json({"ok": False, "error": "仅允许从本地地址访问（防 DNS Rebinding 保护）"}, status=403)
                return False
        return True

    def _check_csrf(self) -> bool:
        if not self._check_host_allowed():
            return False

        if self.headers.get("X-Requested-With") != "OmniMail":
            record_security_event("csrf_blocked", "high", f"缺少合法 CSRF 请求头：{self.command} {urlparse(self.path).path}", self._client_ip())
            self._send_json({"ok": False, "error": "安全校验失败（缺少同源请求标识）"}, status=403)
            return False

        expected_host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip()
        referer = (self.headers.get("Referer") or "").strip()

        if origin:
            origin_host = (urlparse(origin).netloc or "").lower()
            if origin_host != expected_host:
                record_security_event("csrf_origin_mismatch", "high", f"拦截跨站 Origin={origin} (期望 {expected_host})", self._client_ip())
                self._send_json({"ok": False, "error": "安全校验失败：禁止跨站请求"}, status=403)
                return False
        elif referer:
            ref_host = (urlparse(referer).netloc or "").lower()
            if ref_host != expected_host:
                record_security_event("csrf_referer_mismatch", "high", f"拦截跨站 Referer={ref_host}", self._client_ip())
                self._send_json({"ok": False, "error": "安全校验失败：来源域名不匹配"}, status=403)
                return False

        return True

    def _accepts_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _send_json(self, data: Any, status: int = 200, extra_headers: Optional[Dict[str, str]] = None) -> None:
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        use_gzip = len(raw) >= 1024 and self._accepts_gzip()
        payload = gzip.compress(raw, compresslevel=4) if use_gzip else raw
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if status >= 400:
            self.close_connection = True
            self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def _send_internal_error(self, exc: Exception) -> None:
        sys.stderr.write(f"[ERROR] {self.command} {urlparse(self.path).path}: {exc}\n")
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()
        self._send_json({"ok": False, "error": "服务器内部处理异常，请稍后重试"}, status=500)

    def _read_json_body(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ValueError("无效的 Content-Length")
        if length < 0:
            raise ValueError("无效的请求体长度")
        if length == 0:
            return {}
        if length > MAX_UPLOAD_BYTES:
            raise ValueError(f"请求体过大（超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB 限制）")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("请求体必须为 JSON 对象")
        return parsed

    def _current_user(self) -> Optional[Dict[str, Any]]:
        cookie_hdr = self.headers.get("Cookie", "")
        if not cookie_hdr:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_hdr)
        except Exception:
            return None
        morsel = cookie.get(SESSION_COOKIE)
        if not morsel:
            return None
        return _verify_user_session_token(morsel.value)

    def _require_user(self) -> Optional[Dict[str, Any]]:
        user = self._current_user()
        if user:
            return user
        self._send_json(
            {
                "ok": False,
                "error": "请先登录或注册账号",
                "auth_required": True,
                "has_users": count_users() > 0,
                "allow_registration": _is_registration_allowed(),
            },
            status=401,
        )
        return None

    def _require_admin(self) -> Optional[Dict[str, Any]]:
        user = self._require_user()
        if not user:
            return None
        if user["role"] != "admin":
            self._send_json({"ok": False, "error": "仅系统管理员可执行此操作"}, status=403)
            return None
        return user

    def _serve_static(self, rel_path: str) -> None:
        clean = unquote(rel_path).lstrip("/")
        if not clean or clean == "/":
            clean = "index.html"
        target = (STATIC_DIR / clean).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
            return
        st = target.stat()
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self._send_security_headers()
            self.end_headers()
            return

        ctype, _ = mimetypes.guess_type(str(target))
        if not ctype:
            ctype = "application/octet-stream"
        is_text = ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml")
        if is_text:
            ctype += "; charset=utf-8"
        data = target.read_bytes()
        use_gzip = is_text and len(data) >= 1024 and self._accepts_gzip()
        payload = gzip.compress(data, compresslevel=4) if use_gzip else data
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(payload)

    def _build_security_status(self, user: Dict[str, Any]) -> Dict[str, Any]:
        has_env_secret = bool(os.environ.get("MAILHUB_SECRET_KEY", "").strip())
        allow_private = os.environ.get("MAILHUB_ALLOW_PRIVATE_MAIL_HOSTS", "").lower() in ("1", "true", "yes")
        block_remote = get_user_setting(user["id"], "block_remote_images", "true") == "true"

        checks = [
            {
                "id": "multi_user_isolation",
                "title": "多用户认证与严格租户数据隔离",
                "ok": True,
                "detail": f"当前登录：@{user['username']}（{'管理员' if user['role'] == 'admin' else '普通用户'}）；账号/邮件/草稿/规则/附件全链路防 IDOR 隔离，互不可见",
            },
            {
                "id": "credential_encryption",
                "title": "邮箱授权码本地加密存储",
                "ok": True,
                "detail": "已启用 PBKDF2-HMAC-SHA256 + Encrypt-then-MAC 落盘加密" + ("（独立环境变量主密钥）" if has_env_secret else "（本地自动主密钥）"),
            },
            {
                "id": "html_xss_isolation",
                "title": "HTML 邮件 DOM 白名单清洗 + 无脚本沙箱",
                "ok": True,
                "detail": "服务端 HTMLParser 严格剔除脚本/事件/危险协议 + 前端无脚本 sandbox iframe + 内嵌 CSP 双重防护",
            },
            {
                "id": "csrf_origin",
                "title": "CSRF 同源校验 + 防 DNS Rebinding",
                "ok": True,
                "detail": "所有写接口强制校验 X-Requested-With、Origin/Referer 同源与 Host 白名单，Cookie 采用 HttpOnly + SameSite=Strict",
            },
            {
                "id": "ssrf_guard",
                "title": "SSRF 内网地址探测拦截",
                "ok": not allow_private,
                "detail": "已拦截回环、私有内网与云元数据地址（如 169.254.169.254）及非邮件端口" if not allow_private else "已通过环境变量放行私有内网邮局地址",
            },
            {
                "id": "rate_limit",
                "title": "防暴力破解限流 & 附件脚本隔离",
                "ok": True,
                "detail": "登录连续失败 5 次自动锁定 IP 15 分钟；SVG/HTML 等附件下发严格 sandbox CSP 防止同源执行",
            },
            {
                "id": "remote_images",
                "title": "远程追踪像素默认拦截",
                "ok": block_remote,
                "detail": "已默认拦截邮件外部追踪图片" if block_remote else "当前允许自动加载外部图片，建议开启拦截以保护隐私",
            },
        ]

        return {
            "score": sum(1 for c in checks if c["ok"]),
            "total": len(checks),
            "is_https": self._is_https_request(),
            "is_local_bind": not _is_public_bind(),
            "checks": checks,
            "audit_events": list_security_events(15) if user["role"] == "admin" else [],
        }

    # ---------------- HTTP Method Dispatch ----------------

    def do_OPTIONS(self) -> None:
        self.close_connection = True
        self.send_response(403)
        self.send_header("Connection", "close")
        self.send_header("Content-Length", "0")
        self._send_security_headers()
        self.end_headers()

    def do_GET(self) -> None:
        if not self._check_host_allowed():
            return

        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        if path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "service": "omnimail",
                    "mode": "multi-user",
                    "db": "postgresql" if USE_POSTGRES else "sqlite",
                }
            )
            return

        if path == "/api/auth/status":
            user = self._current_user()
            self._send_json(
                {
                    "ok": True,
                    "authenticated": bool(user),
                    "user": user,
                    "has_users": True if user else (count_users() > 0),
                    "allow_registration": _is_registration_allowed(),
                    "public_bind": _is_public_bind(),
                }
            )
            return

        user = self._require_user()
        if not user:
            return
        uid = user["id"]

        try:
            if path == "/api/bootstrap":
                account_id = int(qs["account_id"][0]) if qs.get("account_id", [""])[0] else None
                if USE_POSTGRES:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                        f_reg = pool.submit(_is_registration_allowed)
                        f_acc = pool.submit(list_accounts, uid)
                        f_cnt = pool.submit(get_fast_counts, uid, account_id)
                        f_rul = pool.submit(list_rules, uid)
                        f_set = pool.submit(get_user_settings, uid)
                        allow_reg = f_reg.result()
                        accounts = f_acc.result()
                        counts = f_cnt.result()
                        rules = f_rul.result()
                        settings = f_set.result()
                else:
                    allow_reg = _is_registration_allowed()
                    accounts = list_accounts(uid)
                    counts = get_fast_counts(uid, account_id=account_id)
                    rules = list_rules(uid)
                    settings = get_user_settings(uid)

                self._send_json(
                    {
                        "ok": True,
                        "user": user,
                        "allow_registration": allow_reg,
                        "providers": PROVIDERS,
                        "categories": CATEGORIES,
                        "accounts": accounts,
                        "stats": counts,
                        "rules": rules,
                        "settings": settings,
                    }
                )
                return

            if path == "/api/security/status":
                self._send_json({"ok": True, "security": self._build_security_status(user)})
                return

            if path == "/api/admin/users":
                if not self._require_admin():
                    return
                self._send_json(
                    {
                        "ok": True,
                        "users": list_all_users(),
                        "allow_registration": _is_registration_allowed(),
                    }
                )
                return

            if path == "/api/providers":
                self._send_json({"ok": True, "providers": PROVIDERS})
                return

            if path == "/api/providers/detect":
                email_addr = (qs.get("email", [""])[0]).strip()
                detected = detect_provider_by_email(email_addr)
                self._send_json({"ok": True, "provider": detected})
                return

            if path == "/api/accounts":
                self._send_json({"ok": True, "accounts": list_accounts(uid)})
                return

            if path == "/api/messages":
                folder = (qs.get("folder", ["INBOX"])[0]).upper()
                account_id = int(qs["account_id"][0]) if qs.get("account_id", [""])[0] else None
                category = qs.get("category", [""])[0] or None
                unread = qs.get("unread", [""])[0].lower() in ("1", "true")
                starred = qs.get("starred", [""])[0].lower() in ("1", "true")
                has_att = qs.get("has_attachments", [""])[0].lower() in ("1", "true")
                q = qs.get("q", [""])[0]
                limit = min(200, max(1, int(qs.get("limit", ["80"])[0])))
                offset = max(0, int(qs.get("offset", ["0"])[0]))
                res = list_messages(
                    user_id=uid,
                    folder=folder,
                    account_id=account_id,
                    category=category,
                    unread_only=unread,
                    starred_only=starred,
                    has_attachments=has_att,
                    search=q,
                    limit=limit,
                    offset=offset,
                )
                self._send_json({"ok": True, **res})
                return

            m = re.match(r"^/api/messages/(\d+)$", path)
            if m:
                msg_id = int(m.group(1))
                detail = get_message_detail(uid, msg_id)
                if not detail:
                    self._send_json({"ok": False, "error": "邮件不存在或无权访问"}, status=404)
                    return
                block_pref = get_user_setting(uid, "block_remote_images", "true") == "true"
                allow_remote = qs.get("allow_remote_images", [""])[0].lower() in ("1", "true")
                safe_html, has_remote = prepare_safe_html(
                    detail["body_html"],
                    detail["attachments"],
                    block_remote_images=(block_pref and not allow_remote),
                )
                detail["safe_html"] = safe_html
                detail["has_remote_images"] = has_remote
                detail["remote_images_blocked"] = bool(has_remote and block_pref and not allow_remote)
                self._send_json({"ok": True, "message": detail})
                return

            m = re.match(r"^/api/attachments/(\d+)$", path)
            if m:
                att_id = int(m.group(1))
                att = get_attachment(uid, att_id)
                if not att:
                    self.send_error(HTTPStatus.NOT_FOUND, "Attachment not found")
                    return
                storage_path = att["storage_path"] or ""
                if storage_path.startswith("imap://"):
                    data = fetch_lazy_attachment(uid, att)
                    if data is None:
                        self.send_error(HTTPStatus.NOT_FOUND, "Unable to fetch attachment from mail server")
                        return
                else:
                    full = (ATTACHMENTS_DIR / storage_path).resolve()
                    if str(full).startswith(str(ATTACHMENTS_DIR.resolve())) and full.is_file():
                        data = full.read_bytes()
                    elif att.get("content_blob"):
                        data = bytes(att["content_blob"])
                    else:
                        self.send_error(HTTPStatus.NOT_FOUND, "File missing")
                        return
                ctype = (att["content_type"] or "application/octet-stream").lower()
                download = qs.get("download", [""])[0].lower() in ("1", "true")

                safe_raster_or_text = ctype in (
                    "image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp",
                    "image/svg+xml", "text/plain", "text/markdown", "application/pdf",
                )
                disposition = "attachment" if (download or not safe_raster_or_text) else "inline"
                if ctype == "application/pdf":
                    att_csp = "default-src 'none'; object-src 'self'; frame-ancestors 'self'"
                    att_frame = "SAMEORIGIN"
                else:
                    att_csp = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; sandbox"
                    att_frame = "DENY"

                fname_encoded = quote(att["filename"])
                self.send_response(200)
                if ctype.startswith("text/"):
                    self.send_header("Content-Type", f"{ctype}; charset=utf-8")
                else:
                    self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", f"{disposition}; filename*=UTF-8''{fname_encoded}")
                self.send_header("Cache-Control", "private, max-age=300")
                self._send_security_headers(csp=att_csp, frame_options=att_frame)
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/drafts":
                account_id = int(qs["account_id"][0]) if qs.get("account_id", [""])[0] else None
                self._send_json({"ok": True, "drafts": list_drafts(uid, account_id=account_id)})
                return

            if path == "/api/rules":
                self._send_json({"ok": True, "rules": list_rules(uid)})
                return

            if path == "/api/counts":
                account_id = int(qs["account_id"][0]) if qs.get("account_id", [""])[0] else None
                self._send_json({"ok": True, **get_fast_counts(uid, account_id=account_id)})
                return

            if path == "/api/stats":
                account_id = int(qs["account_id"][0]) if qs.get("account_id", [""])[0] else None
                self._send_json({"ok": True, "stats": get_summary_stats(uid, account_id=account_id), "accounts": list_accounts(uid)})
                return

            if path == "/api/settings":
                self._send_json(
                    {
                        "ok": True,
                        "settings": get_user_settings(uid),
                        "user": user,
                        "allow_registration": _is_registration_allowed(),
                    }
                )
                return

            self._send_json({"ok": False, "error": "接口不存在"}, status=404)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            self._send_internal_error(exc)

    def do_POST(self) -> None:
        if not self._check_csrf():
            return

        parsed = urlparse(self.path)
        path = parsed.path
        ip = self._client_ip()

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"ok": False, "error": f"请求解析失败：{exc}"}, status=400)
            return

        # -------- Unauthenticated Auth Routes --------

        if path == "/api/auth/register":
            if not _is_registration_allowed():
                self._send_json({"ok": False, "error": "管理员已关闭新用户注册，请联系管理员"}, status=403)
                return
            allowed, retry = RATE_LIMITER.allow(f"register:{ip}", max_requests=10, window_sec=3600)
            if not allowed:
                self._send_json(
                    {"ok": False, "error": f"注册过于频繁，请约 {max(1, retry // 60)} 分钟后再试"},
                    status=429,
                    extra_headers={"Retry-After": str(retry)},
                )
                return
            try:
                user = register_user(
                    username=str(body.get("username") or ""),
                    password=str(body.get("password") or ""),
                    display_name=str(body.get("display_name") or ""),
                    email=str(body.get("email") or ""),
                )
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return

            if body.get("load_demo", False):
                try:
                    seed_demo_data(user["id"], force_reset=False)
                except Exception:
                    pass

            record_security_event("user_registered", "info", f"新用户注册成功：@{user['username']} ({user['role']})", ip)
            token = _make_user_session_token(user)
            cookie_val = self._build_session_cookie(token, _SESSION_TTL)
            self._send_json(
                {"ok": True, "user": user, "message": f"注册成功，欢迎 {user['display_name']}！"},
                status=201,
                extra_headers={"Set-Cookie": cookie_val},
            )
            return

        if path == "/api/auth/login":
            lock_key = f"login:{ip}"
            locked_for = RATE_LIMITER.check_lockout(lock_key)
            if locked_for > 0:
                mins = max(1, (locked_for + 59) // 60)
                self._send_json(
                    {"ok": False, "error": f"登录失败次数过多，为防暴力破解已临时锁定，请约 {mins} 分钟后再试"},
                    status=429,
                    extra_headers={"Retry-After": str(locked_for)},
                )
                return

            username = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            user = authenticate_user(username, password)
            if not user:
                lock_sec = RATE_LIMITER.record_failure(lock_key, max_failures=5, window_sec=600, lock_sec=900)
                if lock_sec > 0:
                    record_security_event("login_locked", "high", f"账号 {username or '(空)'} 连续 5 次登录失败，已锁定 IP 15 分钟", ip)
                    self._send_json(
                        {"ok": False, "error": "连续 5 次登录失败，已自动锁定 15 分钟以防暴力破解"},
                        status=429,
                        extra_headers={"Retry-After": str(lock_sec)},
                    )
                else:
                    record_security_event("login_failed", "warn", f"账号 {username or '(空)'} 用户名或密码错误", ip)
                    self._send_json({"ok": False, "error": "用户名或密码不正确（或账号已被禁用）"}, status=401)
                return

            RATE_LIMITER.clear_failures(lock_key)
            record_security_event("login_success", "info", f"用户 @{user['username']} 登录成功", ip)
            token = _make_user_session_token(user)
            cookie_val = self._build_session_cookie(token, _SESSION_TTL)
            self._send_json({"ok": True, "user": user, "message": "登录成功"}, extra_headers={"Set-Cookie": cookie_val})
            return

        if path == "/api/auth/logout":
            cookie_val = self._build_session_cookie("", 0)
            self._send_json({"ok": True}, extra_headers={"Set-Cookie": cookie_val})
            return

        # -------- Authenticated Tenant Routes --------
        user = self._require_user()
        if not user:
            return
        uid = user["id"]

        try:
            if path == "/api/auth/revoke-all":
                new_ver = bump_user_session_version(uid)
                user["session_version"] = new_ver
                record_security_event("sessions_revoked", "info", f"用户 @{user['username']} 注销了所有其他设备会话", ip)
                cookie_val = self._build_session_cookie(_make_user_session_token(user), _SESSION_TTL)
                self._send_json(
                    {"ok": True, "message": "已使您在其他所有设备上的会话立即失效"},
                    extra_headers={"Set-Cookie": cookie_val},
                )
                return

            if path == "/api/auth/password":
                cur_pwd = str(body.get("current_password") or "")
                new_pwd = str(body.get("password") or "").strip()
                try:
                    updated_user = change_user_password(uid, cur_pwd, new_pwd)
                except PermissionError as exc:
                    record_security_event("password_change_denied", "warn", f"用户 @{user['username']} 修改密码原密码错误", ip)
                    self._send_json({"ok": False, "error": str(exc)}, status=403)
                    return
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return

                record_security_event("password_updated", "info", f"用户 @{user['username']} 修改了登录密码", ip)
                cookie_val = self._build_session_cookie(_make_user_session_token(updated_user), _SESSION_TTL)
                self._send_json(
                    {"ok": True, "user": updated_user, "message": "登录密码已修改，其他设备旧会话已自动下线"},
                    extra_headers={"Set-Cookie": cookie_val},
                )
                return

            if path == "/api/accounts/test":
                allowed, retry = RATE_LIMITER.allow(f"test:{ip}", max_requests=15, window_sec=60)
                if not allowed:
                    self._send_json(
                        {"ok": False, "error": f"连接测试过于频繁，请 {retry} 秒后再试"},
                        status=429,
                        extra_headers={"Retry-After": str(retry)},
                    )
                    return
                result = test_connection(body)
                self._send_json(result)
                return

            if path == "/api/accounts":
                if not body.get("is_demo"):
                    prov = get_provider(body.get("provider_id", "custom"))
                    imap_h = (body.get("imap_host") or prov["imap_host"]).strip()
                    imap_p = int(body.get("imap_port") or prov["imap_port"] or 993)
                    smtp_h = (body.get("smtp_host") or prov["smtp_host"]).strip()
                    smtp_p = int(body.get("smtp_port") or prov["smtp_port"] or 465)
                    try:
                        validate_mail_endpoint(imap_h, imap_p, role="IMAP 服务器")
                        validate_mail_endpoint(smtp_h, smtp_p, role="SMTP 服务器")
                    except ValueError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, status=400)
                        return

                try:
                    acc = create_account(uid, body)
                except Exception as exc:
                    low_err = str(exc).lower()
                    msg = (
                        "您已添加过该邮箱地址，请勿重复添加"
                        if ("unique" in low_err or "duplicate key" in low_err)
                        else str(exc)
                    )
                    self._send_json({"ok": False, "error": msg}, status=400)
                    return
                sync_result = None
                if body.get("sync_now", True) and not acc["is_demo"]:
                    limit = int(get_user_setting(uid, "sync_limit", "40") or 40)
                    sync_result = sync_account(uid, acc["id"], limit=limit)
                self._send_json({"ok": True, "account": get_account(acc["id"], user_id=uid), "sync": sync_result}, status=201)
                return

            m = re.match(r"^/api/accounts/(\d+)/sync$", path)
            if m:
                account_id = int(m.group(1))
                if not get_account(account_id, user_id=uid):
                    self._send_json({"ok": False, "error": "邮箱不存在或无权同步"}, status=404)
                    return
                limit = min(200, max(1, int(body.get("limit") or get_user_setting(uid, "sync_limit", "40") or 40)))
                res = sync_account(uid, account_id, limit=limit)
                self._send_json({**res, "account": get_account(account_id, user_id=uid)})
                return

            if path == "/api/accounts/sync-all":
                accounts = [a for a in list_accounts(uid) if a["is_enabled"] and not a["is_demo"]]
                limit = min(200, max(1, int(body.get("limit") or get_user_setting(uid, "sync_limit", "40") or 40)))
                if not accounts:
                    self._send_json(
                        {
                            "ok": True,
                            "results": [],
                            "total_fetched": 0,
                            "message": "当前暂无需要联网同步的真实邮箱",
                        }
                    )
                    return
                results = []
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(accounts))) as pool:
                    fut_map = {pool.submit(sync_account, uid, a["id"], limit): a for a in accounts}
                    for fut in concurrent.futures.as_completed(fut_map):
                        acc = fut_map[fut]
                        try:
                            r = fut.result()
                        except Exception as exc:
                            r = {"ok": False, "error": str(exc), "fetched": 0}
                        results.append({"account_id": acc["id"], "email": acc["email"], **r})
                total_fetched = sum(r.get("fetched", 0) for r in results)
                self._send_json({"ok": True, "results": results, "total_fetched": total_fetched})
                return

            if path == "/api/messages/bulk":
                ids = [int(i) for i in (body.get("ids") or [])[:500]]
                action = body.get("action") or ""
                count = bulk_update_messages(uid, ids, action)
                self._send_json({"ok": True, "updated": count})
                return

            if path == "/api/messages/send":
                allowed, retry = RATE_LIMITER.allow(f"send:{uid}:{ip}", max_requests=30, window_sec=60)
                if not allowed:
                    self._send_json(
                        {"ok": False, "error": f"发送频率过高，请 {retry} 秒后再试"},
                        status=429,
                        extra_headers={"Retry-After": str(retry)},
                    )
                    return
                res = send_email(uid, body)
                if res.get("ok") and body.get("draft_id"):
                    try:
                        delete_draft(uid, int(body["draft_id"]))
                    except Exception:
                        pass
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/drafts":
                draft = save_draft(uid, body)
                self._send_json({"ok": True, "draft": draft})
                return

            if path == "/api/rules":
                try:
                    rule = create_rule(uid, body)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
                reclassified = reclassify_all_messages(uid) if body.get("apply_now", True) else 0
                self._send_json({"ok": True, "rule": rule, "reclassified": reclassified}, status=201)
                return

            if path == "/api/rules/reclassify":
                count = reclassify_all_messages(uid)
                self._send_json({"ok": True, "updated": count, "message": f"已按最新规则重新归类 {count} 封邮件"})
                return

            if path == "/api/demo/reset":
                res = seed_demo_data(uid, force_reset=True)
                self._send_json({"ok": True, **res, "message": "已为当前账号载入 6 家主流邮箱演示数据"})
                return

            if path == "/api/demo/clear":
                removed = delete_all_demo_accounts(uid)
                self._send_json({"ok": True, "removed": removed, "message": f"已清除当前账号下的 {removed} 个演示邮箱"})
                return

            self._send_json({"ok": False, "error": "接口不存在"}, status=404)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            self._send_internal_error(exc)

    def do_PUT(self) -> None:
        if not self._check_csrf():
            return
        user = self._require_user()
        if not user:
            return
        uid = user["id"]

        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"ok": False, "error": f"请求解析失败：{exc}"}, status=400)
            return

        try:
            if path == "/api/admin/settings":
                if not self._require_admin():
                    return
                if "allow_registration" in body:
                    val = "true" if body["allow_registration"] in (True, "true", "1") else "false"
                    set_setting("allow_registration", val)
                    record_security_event(
                        "admin_setting",
                        "info",
                        f"管理员 @{user['username']} {'开启' if val == 'true' else '关闭'}了新用户自由注册",
                        self._client_ip(),
                    )
                self._send_json({"ok": True, "allow_registration": _is_registration_allowed()})
                return

            m = re.match(r"^/api/accounts/(\d+)$", path)
            if m:
                aid = int(m.group(1))
                existing = get_account(aid, user_id=uid)
                if not existing:
                    self._send_json({"ok": False, "error": "账号不存在或无权修改"}, status=404)
                    return
                if not existing["is_demo"]:
                    imap_h = (body.get("imap_host") or existing["imap_host"]).strip()
                    imap_p = int(body.get("imap_port") or existing["imap_port"])
                    smtp_h = (body.get("smtp_host") or existing["smtp_host"]).strip()
                    smtp_p = int(body.get("smtp_port") or existing["smtp_port"])
                    validate_mail_endpoint(imap_h, imap_p, role="IMAP 服务器")
                    validate_mail_endpoint(smtp_h, smtp_p, role="SMTP 服务器")
                acc = update_account(uid, aid, body)
                self._send_json({"ok": True, "account": acc})
                return

            m = re.match(r"^/api/rules/(\d+)$", path)
            if m:
                rule = update_rule(uid, int(m.group(1)), body)
                if not rule:
                    self._send_json({"ok": False, "error": "规则不存在或无权修改"}, status=404)
                    return
                if body.get("apply_now"):
                    reclassify_all_messages(uid)
                self._send_json({"ok": True, "rule": rule})
                return

            if path == "/api/settings":
                if "theme" in body:
                    theme = "dark" if body["theme"] == "dark" else "light"
                    set_user_setting(uid, "theme", theme)
                if "block_remote_images" in body:
                    val = "true" if body["block_remote_images"] in (True, "true", "1") else "false"
                    set_user_setting(uid, "block_remote_images", val)
                if "sync_limit" in body:
                    lim = min(200, max(5, int(body["sync_limit"])))
                    set_user_setting(uid, "sync_limit", str(lim))
                self._send_json({"ok": True, "settings": get_user_settings(uid)})
                return

            self._send_json({"ok": False, "error": "接口不存在"}, status=404)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            self._send_internal_error(exc)

    def do_PATCH(self) -> None:
        if not self._check_csrf():
            return
        user = self._require_user()
        if not user:
            return
        uid = user["id"]

        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"ok": False, "error": f"请求解析失败：{exc}"}, status=400)
            return

        try:
            m = re.match(r"^/api/admin/users/(\d+)$", path)
            if m:
                if not self._require_admin():
                    return
                target_id = int(m.group(1))
                updated = admin_set_user_active(target_id, bool(body.get("is_active", True)))
                if not updated:
                    self._send_json({"ok": False, "error": "用户不存在"}, status=404)
                    return
                self._send_json({"ok": True, "user": updated})
                return

            m = re.match(r"^/api/messages/(\d+)$", path)
            if m:
                msg_id = int(m.group(1))
                updated = update_message_flags(
                    uid,
                    msg_id,
                    is_read=body.get("is_read"),
                    is_starred=body.get("is_starred"),
                    folder=body.get("folder"),
                    category=body.get("category"),
                )
                if not updated:
                    self._send_json({"ok": False, "error": "邮件不存在或无权操作"}, status=404)
                    return

                if not updated["account_is_demo"] and updated.get("remote_uid"):
                    if "is_read" in body:
                        threading.Thread(
                            target=sync_remote_flag,
                            args=(updated["account_id"], updated["remote_folder"], updated["remote_uid"], "\\Seen", bool(body["is_read"])),
                            daemon=True,
                        ).start()
                    if "is_starred" in body:
                        threading.Thread(
                            target=sync_remote_flag,
                            args=(updated["account_id"], updated["remote_folder"], updated["remote_uid"], "\\Flagged", bool(body["is_starred"])),
                            daemon=True,
                        ).start()

                self._send_json({"ok": True, "message": updated})
                return

            self._send_json({"ok": False, "error": "接口不存在"}, status=404)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            self._send_internal_error(exc)

    def do_DELETE(self) -> None:
        if not self._check_csrf():
            return
        user = self._require_user()
        if not user:
            return
        uid = user["id"]

        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            m = re.match(r"^/api/admin/users/(\d+)$", path)
            if m:
                if not self._require_admin():
                    return
                ok = admin_delete_user(int(m.group(1)))
                self._send_json({"ok": ok}, status=200 if ok else 404)
                return

            m = re.match(r"^/api/accounts/(\d+)$", path)
            if m:
                ok = delete_account(uid, int(m.group(1)))
                self._send_json({"ok": ok}, status=200 if ok else 404)
                return

            m = re.match(r"^/api/messages/(\d+)$", path)
            if m:
                msg_id = int(m.group(1))
                permanent = qs.get("permanent", [""])[0].lower() in ("1", "true")
                detail = get_message_detail(uid, msg_id)
                if not detail:
                    self._send_json({"ok": False, "error": "邮件不存在或无权删除"}, status=404)
                    return
                if permanent or detail["folder"] == "TRASH":
                    delete_message_permanently(uid, msg_id)
                    self._send_json({"ok": True, "deleted": True})
                else:
                    update_message_flags(uid, msg_id, folder="TRASH")
                    self._send_json({"ok": True, "trashed": True})
                return

            m = re.match(r"^/api/drafts/(\d+)$", path)
            if m:
                ok = delete_draft(uid, int(m.group(1)))
                self._send_json({"ok": ok}, status=200 if ok else 404)
                return

            m = re.match(r"^/api/rules/(\d+)$", path)
            if m:
                ok = delete_rule(uid, int(m.group(1)))
                self._send_json({"ok": ok}, status=200 if ok else 404)
                return

            self._send_json({"ok": False, "error": "接口不存在"}, status=404)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            self._send_internal_error(exc)


def bootstrap_application() -> None:
    ensure_directories()
    init_db()
    prewarm_db_pool()


def run_server(host: str = HOST, port: int = PORT) -> None:
    bootstrap_application()
    server = HardenedThreadingHTTPServer((host, port), MailHubHandler)
    ucnt = count_users()
    print("=" * 68)
    print("  OmniMail · 全邮汇多邮箱聚合工作台（多用户开源满防版）已启动")
    print(f"  访问地址: http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port} (bind={host})")
    print(f"  多用户模式: 已注册 {ucnt} 位用户 | 自由注册: {'开放' if _is_registration_allowed() else '已关闭'}")
    print(f"  存储引擎: {'PostgreSQL (云端持久化)' if USE_POSTGRES else 'SQLite (本地文件)'}")
    print("  安全防护: 多用户租户隔离 + CSP + CSRF + Anti-SSRF + 防暴破 + 沙箱邮件")
    print("=" * 68)
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭 OmniMail 服务...")
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
