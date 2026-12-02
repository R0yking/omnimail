"""Security hardening primitives for OmniMail:
- DOM-based HTML email sanitizer (replaces fragile regex-only filtering)
- SSRF protection for custom IMAP/SMTP hosts
- Sliding-window IP rate limiter & login brute-force lockout
- Safe regex validator (anti-ReDoS)
- SMTP header injection sanitizer
- In-memory security audit ring buffer
"""
import collections
import html
import ipaddress
import os
import re
import socket
import threading
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Deque, Dict, List, Optional, Tuple
from urllib.parse import urlparse

# ---------------- Security Audit Log (in-memory ring buffer) ----------------

_AUDIT_LOCK = threading.Lock()
_AUDIT_EVENTS: Deque[Dict] = collections.deque(maxlen=60)


def record_security_event(event_type: str, severity: str, detail: str, client_ip: str = "") -> None:
    with _AUDIT_LOCK:
        _AUDIT_EVENTS.appendleft(
            {
                "type": event_type,
                "severity": severity,  # info | warn | high
                "detail": detail[:240],
                "ip": client_ip,
                "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )


def list_security_events(limit: int = 20) -> List[Dict]:
    with _AUDIT_LOCK:
        return list(_AUDIT_EVENTS)[:limit]


# ---------------- Rate Limiter & Brute-Force Lockout ----------------

class RateLimiter:
    """Thread-safe sliding-window rate limiter with temporary lockout support."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = {}
        self._lockouts: Dict[str, float] = {}

    def check_lockout(self, key: str) -> int:
        now = time.monotonic()
        with self._lock:
            until = self._lockouts.get(key, 0.0)
            if until > now:
                return int(until - now) + 1
            if key in self._lockouts:
                del self._lockouts[key]
            return 0

    def record_failure(self, key: str, max_failures: int = 5, window_sec: int = 600, lock_sec: int = 900) -> int:
        now = time.monotonic()
        with self._lock:
            q = self._buckets.setdefault(key, collections.deque())
            while q and now - q[0] > window_sec:
                q.popleft()
            q.append(now)
            if len(q) >= max_failures:
                self._lockouts[key] = now + lock_sec
                q.clear()
                return lock_sec
            return 0

    def clear_failures(self, key: str) -> None:
        with self._lock:
            self._buckets.pop(key, None)
            self._lockouts.pop(key, None)

    def allow(self, key: str, max_requests: int, window_sec: int) -> Tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            q = self._buckets.setdefault(key, collections.deque())
            while q and now - q[0] > window_sec:
                q.popleft()
            if len(q) >= max_requests:
                retry_after = max(1, int(window_sec - (now - q[0])) + 1)
                return False, retry_after
            q.append(now)
            return True, 0


RATE_LIMITER = RateLimiter()


# ---------------- SSRF Protection for Mail Servers ----------------

ALLOWED_MAIL_PORTS = {25, 143, 465, 587, 993, 995, 1143, 1025, 2525}
_HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9.-]{1,253}$")


_FORBIDDEN_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),  # Link-local & cloud metadata
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),     # Multicast
    ipaddress.ip_network("240.0.0.0/4"),     # Reserved
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),        # IPv6 Unique Local
    ipaddress.ip_network("fe80::/10"),       # IPv6 Link-Local
    ipaddress.ip_network("ff00::/8"),        # IPv6 Multicast
)
_FAKE_IP_TUN_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_forbidden_ip(ip_str: str, allow_fake_ip_tun: bool = False) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if allow_fake_ip_tun and isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_TUN_NET:
        return False
    return any(ip in net for net in _FORBIDDEN_NETS)


def validate_mail_endpoint(host: str, port: int, role: str = "邮件服务器") -> None:
    """Block SSRF attempts targeting localhost, LAN, or cloud metadata IPs."""
    host = (host or "").strip()
    if not host or not _HOSTNAME_RE.match(host) or host.startswith("-") or ".." in host:
        raise ValueError(f"{role}域名格式无效：{host}")

    try:
        port_int = int(port)
    except (TypeError, ValueError):
        raise ValueError(f"{role}端口无效")

    if not (1 <= port_int <= 65535):
        raise ValueError(f"{role}端口超出有效范围 (1-65535)")

    allow_private = os.environ.get("MAILHUB_ALLOW_PRIVATE_MAIL_HOSTS", "").lower() in ("1", "true", "yes")
    if allow_private:
        return

    if port_int not in ALLOWED_MAIL_PORTS:
        raise ValueError(
            f"出于安全防护（防 SSRF），{role}仅允许标准邮件端口（{sorted(ALLOWED_MAIL_PORTS)}）。"
            "如需连接自定义内网端口，请设置环境变量 MAILHUB_ALLOW_PRIVATE_MAIL_HOSTS=true。"
        )

    low_host = host.lower().rstrip(".")
    if low_host in ("localhost", "ip6-localhost", "metadata.google.internal") or low_host.endswith(".local") or low_host.endswith(".internal"):
        record_security_event("ssrf_blocked", "high", f"已拦截对内网主机 {host}:{port_int} 的 {role}连接")
        raise ValueError(f"安全防护已拦截对本地/内网主机（{host}）的连接请求")

    # Direct IP check (disallow raw private/loopback/Fake-IP literals)
    try:
        ipaddress.ip_address(low_host)
        if _is_forbidden_ip(low_host, allow_fake_ip_tun=False) or ipaddress.ip_address(low_host) in _FAKE_IP_TUN_NET:
            record_security_event("ssrf_blocked", "high", f"已拦截对私有/保留 IP {low_host}:{port_int} 的 {role}连接")
            raise ValueError(f"安全防护已拦截对私有或保留 IP（{low_host}）的连接请求")
        return
    except ValueError as exc:
        if "安全防护已拦截" in str(exc):
            raise

    # Resolve DNS and verify all resolved IPs are public (compatible with local TUN Fake-IP proxies)
    try:
        infos = socket.getaddrinfo(host, port_int, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return

    for family, _socktype, _proto, _canonname, sockaddr in infos:
        ip_str = sockaddr[0]
        if _is_forbidden_ip(ip_str, allow_fake_ip_tun=True):
            record_security_event("ssrf_blocked", "high", f"域名 {host} 解析至内网地址 {ip_str}，已拦截")
            raise ValueError(f"安全防护已拦截：{host} 解析到内网/保留地址（{ip_str}）")


# ---------------- SMTP Header Injection Protection ----------------

_CRLF_RE = re.compile(r"[\r\n\x00]+")


def sanitize_header_value(val: str) -> str:
    return _CRLF_RE.sub(" ", (val or "")).strip()


# ---------------- Anti-ReDoS Regex Validation ----------------

_NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*[+*][^)]*\)[+*?]|\(\?|\{\d{3,}")


def validate_safe_regex(pattern: str) -> None:
    if len(pattern) > 120:
        raise ValueError("正则表达式长度不能超过 120 个字符")
    if _NESTED_QUANTIFIER_RE.search(pattern):
        raise ValueError("正则表达式包含高风险回溯语法（防 ReDoS），请简化规则或改用「包含关键词」")
    try:
        re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"正则表达式语法有误：{exc}")


# ---------------- Password Strength Policy ----------------

def validate_access_password(password: str) -> Optional[str]:
    if len(password) < 8:
        return "为保障公网安全，访问密码长度请至少 8 位"
    if len(password) > 128:
        return "访问密码长度不能超过 128 位"
    has_letter = bool(re.search(r"[A-Za-z]", password))
    has_digit = bool(re.search(r"\d", password))
    if not (has_letter and has_digit):
        return "访问密码需同时包含英文字母和数字"
    return None


# ---------------- DOM-Based HTML Email Sanitizer ----------------

# Tags whose entire subtree (opening tag + contents + closing tag) must be dropped
_DROP_SUBTREE_TAGS = {
    "script", "iframe", "frame", "frameset", "object", "embed", "applet",
    "noscript", "svg", "math", "template", "form", "textarea", "select",
    "option", "button", "input", "audio", "video", "canvas", "title", "head",
}
# Void / standalone dangerous tags to drop
_DROP_SELF_TAGS = {"base", "link", "meta", "source", "track", "param", "area", "map"}

# Safe allowlist of HTML tags commonly used in legitimate emails
_ALLOWED_TAGS = {
    "html", "body", "div", "span", "p", "br", "hr", "a", "img",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "strong", "b", "em", "i", "u", "s", "strike", "del", "ins", "small", "sub", "sup", "mark", "code", "pre", "blockquote", "q", "cite",
    "ul", "ol", "li", "dl", "dt", "dd",
    "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption", "colgroup", "col",
    "center", "font", "header", "footer", "section", "article", "main", "nav", "aside", "figure", "figcaption",
    "style",
}

_VOID_TAGS = {"br", "hr", "img", "col"}

_ALLOWED_ATTRS = {
    "class", "id", "title", "alt", "dir", "lang", "role",
    "width", "height", "align", "valign", "bgcolor", "color", "face", "size",
    "border", "cellpadding", "cellspacing", "colspan", "rowspan", "scope",
    "href", "src", "style", "background",
}

_SAFE_DATA_IMG_RE = re.compile(r"^data:image/(?:png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=\s]+$", re.IGNORECASE)
_CSS_DANGEROUS_RE = re.compile(
    r"(?i)(?:expression\s*\(|javascript\s*:|vbscript\s*:|-moz-binding|behavior\s*:|@import\b|@charset\b)"
)
_CSS_REMOTE_URL_RE = re.compile(r'(?i)url\(\s*["\']?(?:https?:|//)[^)]+\)')
_CSS_JS_URL_RE = re.compile(r'(?i)url\(\s*["\']?\s*(?:javascript|vbscript|data:text/html)[^)]*\)')


def _clean_css(css_text: str, block_remote: bool) -> Tuple[str, bool]:
    if not css_text:
        return "", False
    cleaned = _CSS_DANGEROUS_RE.sub("/*blocked*/", css_text)
    cleaned = _CSS_JS_URL_RE.sub("none", cleaned)
    has_remote = bool(_CSS_REMOTE_URL_RE.search(cleaned))
    if has_remote and block_remote:
        cleaned = _CSS_REMOTE_URL_RE.sub("none", cleaned)
    return cleaned, has_remote


def _validate_url(raw_url: str, is_image: bool = False) -> Tuple[str, bool]:
    """Return (sanitized_url, is_remote_http_url). Empty string means blocked."""
    decoded = html.unescape(raw_url or "").strip()
    # Strip ASCII control chars & whitespace inside scheme (e.g., java\tscript:)
    compact = re.sub(r"[\x00-\x20]+", "", decoded)
    if not compact:
        return "", False
    if compact.startswith("#") or compact.startswith("/api/attachments/"):
        return decoded, False
    if compact.startswith("//"):
        return f"https:{compact}", True

    parsed = urlparse(compact)
    scheme = (parsed.scheme or "").lower()
    if scheme in ("http", "https"):
        return decoded, True
    if not is_image and scheme in ("mailto", "tel"):
        return decoded, False
    if is_image and scheme == "data":
        if _SAFE_DATA_IMG_RE.match(compact):
            return decoded, False
        return "", False
    return "", False


class _SafeEmailHTMLParser(HTMLParser):
    def __init__(self, cid_map: Dict[str, str], block_remote_images: bool) -> None:
        super().__init__(convert_charrefs=False)
        self.cid_map = cid_map
        self.block_remote_images = block_remote_images
        self.has_remote_images = False
        self._out: List[str] = []
        self._drop_depth = 0
        self._in_style = False
        self._style_buf: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _DROP_SUBTREE_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth > 0 or t in _DROP_SELF_TAGS or t not in _ALLOWED_TAGS:
            return
        if t == "style":
            self._in_style = True
            self._style_buf = []
            return
        if t in ("html", "body"):
            return

        safe_attrs: List[Tuple[str, str]] = []
        has_target = False
        for k, v in attrs:
            if not k:
                continue
            attr = k.lower().strip()
            if attr.startswith("on") or attr not in _ALLOWED_ATTRS:
                continue
            val = v or ""

            if attr == "style":
                cleaned_css, rem = _clean_css(val, self.block_remote_images)
                if rem:
                    self.has_remote_images = True
                if cleaned_css:
                    safe_attrs.append(("style", cleaned_css))
                continue

            if attr == "href" and t == "a":
                safe_url, _ = _validate_url(val, is_image=False)
                if safe_url:
                    safe_attrs.append(("href", safe_url))
                continue

            if attr == "src" and t == "img":
                # Resolve cid: inline images first
                raw_val = val.strip()
                if raw_val.lower().startswith("cid:"):
                    cid_key = raw_val[4:].strip().strip("<>")
                    resolved = self.cid_map.get(cid_key, "")
                    if resolved:
                        safe_attrs.append(("src", resolved))
                    continue
                safe_url, is_remote = _validate_url(raw_val, is_image=True)
                if not safe_url:
                    continue
                if is_remote:
                    self.has_remote_images = True
                    if self.block_remote_images:
                        safe_attrs.append(("data-blocked-src", safe_url))
                        safe_attrs.append(("alt", "[远程图片已拦截]"))
                        continue
                safe_attrs.append(("src", safe_url))
                continue

            if attr == "background":
                safe_url, is_remote = _validate_url(val, is_image=True)
                if is_remote:
                    self.has_remote_images = True
                    if self.block_remote_images:
                        continue
                if safe_url:
                    safe_attrs.append(("background", safe_url))
                continue

            safe_attrs.append((attr, val))

        if t == "a":
            safe_attrs.append(("target", "_blank"))
            safe_attrs.append(("rel", "noopener noreferrer nofollow"))

        attr_str = "".join(f' {k}="{html.escape(v, quote=True)}"' for k, v in safe_attrs)
        self._out.append(f"<{t}{attr_str}>")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _DROP_SUBTREE_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
            return
        if self._drop_depth > 0:
            return
        if t == "style" and self._in_style:
            self._in_style = False
            cleaned_css, rem = _clean_css("".join(self._style_buf), self.block_remote_images)
            if rem:
                self.has_remote_images = True
            if cleaned_css.strip():
                self._out.append(f"<style>{cleaned_css}</style>")
            self._style_buf = []
            return
        if t in ("html", "body") or t in _VOID_TAGS or t not in _ALLOWED_TAGS:
            return
        self._out.append(f"</{t}>")

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _DROP_SUBTREE_TAGS or t in _DROP_SELF_TAGS:
            return
        self.handle_starttag(tag, attrs)

    def handle_data(self, data: str) -> None:
        if self._drop_depth > 0:
            return
        if self._in_style:
            self._style_buf.append(data)
        else:
            self._out.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if self._drop_depth > 0:
            return
        if self._in_style:
            self._style_buf.append(f"&{name};")
        else:
            self._out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._drop_depth > 0:
            return
        if self._in_style:
            self._style_buf.append(f"&#{name};")
        else:
            self._out.append(f"&#{name};")

    def get_html(self) -> str:
        return "".join(self._out)


def sanitize_email_html_dom(
    raw_html: str,
    attachments: List[Dict],
    block_remote_images: bool = True,
) -> Tuple[str, bool]:
    """DOM-based allowlist HTML email sanitizer with remote tracking pixel blocking."""
    if not raw_html:
        return "", False

    cid_map = {
        a["content_id"]: f"/api/attachments/{a['id']}"
        for a in (attachments or [])
        if a.get("content_id")
    }
    parser = _SafeEmailHTMLParser(cid_map=cid_map, block_remote_images=block_remote_images)
    parser.feed(raw_html)
    parser.close()
    return parser.get_html(), parser.has_remote_images
