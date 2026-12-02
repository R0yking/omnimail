# Contributing to OmniMail

Thank you for your interest in contributing to **OmniMail (全邮汇)**!

## Design Principles

- **Zero third-party Python dependencies**: Keep the core backend running strictly on the Python 3.9+ standard library so anyone can self-host in seconds.
- **Security first**: Every new API route must verify the authenticated `user["id"]` to preserve strict multi-tenant data isolation, enforce CSRF headers on mutating endpoints, and never expose raw internal tracebacks.
- **Responsive & fast UX**: Favor lightweight endpoints, client-side SWR caching, and minimal DOM repaints.

## Local Development

```bash
python server.py
```

Open `http://127.0.0.1:8765` and register your initial administrator account.

## Before Submitting a Pull Request

1. Never commit `data/`, `.env`, `dist/`, or any real credentials/emails.
2. Verify multi-user data isolation (`user_id` scoping) for any database or API changes.
3. Keep code clean, readable, and well-tested across light & dark themes.
