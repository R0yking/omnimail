# Security Policy

## Built-In Security Architecture

OmniMail is designed as a self-hosted, multi-user webmail aggregator with defense-in-depth protections out of the box:

1. **Multi-User Authentication & Tenant Isolation**:
   - PBKDF2-HMAC-SHA256 (120,000 iterations) password hashing with strong password policy enforcement (≥8 characters including letters & digits).
   - Strict `user_id` ownership verification across all mailboxes, messages, attachments, drafts, custom rules, and per-user settings to prevent IDOR / cross-tenant data leakage.
   - `session_version` revocation supporting instant logout across all other devices.
2. **Encrypted Email Credentials at Rest**:
   - All IMAP/SMTP passwords and authorization codes are encrypted with PBKDF2-derived stream cipher + HMAC-SHA256 (Encrypt-then-MAC) before storage in SQLite.
3. **XSS & Tracking Pixel Defense**:
   - Server-side `HTMLParser` allowlist DOM sanitizer removes `<script>`, `<svg>`, `<iframe>`, `<form>`, event handlers, `@import`, and dangerous URL schemes (`javascript:`, `vbscript:`, `data:text/html`).
   - Client-side rendering uses a script-disabled `sandbox` `<iframe>` combined with an embedded strict `<meta Content-Security-Policy>`.
   - Remote images / tracking pixels are blocked by default.
4. **Attachment Content Isolation**:
   - `/api/attachments/<id>` serves strict `Content-Security-Policy: default-src 'none'; ... sandbox` headers so even SVG/HTML attachments cannot execute scripts on the application origin.
5. **CSRF, Host & Anti-SSRF Protections**:
   - All state-changing API endpoints require `X-Requested-With: OmniMail` plus same-origin `Origin`/`Referer` and `Host` whitelist validation, with `HttpOnly; SameSite=Strict` cookies (`Secure` + `HSTS` over HTTPS).
   - Custom IMAP/SMTP hosts are validated against loopback, RFC1918 private networks, cloud metadata IPs (`169.254.169.254`), and non-mail ports before dialing.
6. **Brute-Force & Abuse Rate Limiting**:
   - Sliding-window IP rate limiter locks out login attempts for 15 minutes after 5 failed attempts; registration, connection test, and SMTP send endpoints are rate-limited.

## Reporting a Vulnerability

If you discover a security vulnerability, please avoid disclosing it in a public issue before a fix is ready. Open a GitHub Security Advisory (private vulnerability report) on the repository with reproduction steps and impact details.
