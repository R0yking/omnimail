# OmniMail · 全邮汇多邮箱统一整合工作台

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero%20(Stdlib%20Only)-137333.svg)](#快速启动)

**OmniMail（全邮汇）** 是一款**零第三方 Python 依赖、支持多用户注册与严格租户数据隔离**的开源聚合邮箱 Web 工作台。通过国际标准 **IMAP / SMTP** 协议，将国内外主流邮箱统一整合到类似 Gmail 的清爽全宽界面中一站式收发、搜索与智能归类。

---

## 核心特性

### 1. 多用户注册 / 登录与严格租户隔离
- **开箱即用多用户系统**：首个注册账号自动成为系统管理员；支持自由注册开关（管理员可随时开启/关闭，或启用/禁用/删除用户）。
- **全链路防 IDOR 数据隔离**：每个注册用户的邮箱账号、邮件、附件、草稿、自定义规则及界面偏好完全独立隔离，互不可见、不可越权访问。
- **全端会话吊销**：支持密码修改后自动下线其他设备及一键「强制注销其他所有设备会话」。

### 2. 12 家国内外主流邮箱预设 + 自动识别
- **国内主流**：QQ 邮箱（含 Foxmail）、网易 163、网易 126 / Yeah、阿里邮箱、新浪邮箱、腾讯企业邮、网易企业邮（内置 **RFC 2971 IMAP ID** 握手，解决网易 `Unsafe Login` 拦截，支持 mUTF-7 中文文件夹解码）。
- **国际主流**：Gmail、Outlook / Hotmail、Apple iCloud、Yahoo Mail。
- **自定义 IMAP / SMTP**：兼容飞书邮箱、钉钉邮箱、Zoho、Fastmail、自建 Postfix/Dovecot 等。
- 输入邮箱地址自动识别服务商并填充服务器端口，右侧同步展示分步**授权码获取指引**，支持实时测试 IMAP + SMTP 连通性。

### 3. Gmail 风格全宽界面 & 极速流畅体验
- **以邮件为主的全宽视图**：顶部全局搜索栏、单邮箱一键专属切换条、横向智能分类标签页、单行高密度列表（支持悬停快捷已读/删除与批量操作），点击邮件全宽展开阅读正文。
- **单邮箱专注查看**：点击任意一个邮箱后，列表、左侧文件夹计数、分类统计、搜索与发件账号均完全切换为仅属于该邮箱。
- **亚毫秒级流畅体验**：线程本地 SQLite WAL 无锁读连接、Gzip + ETag 传输、前端 SWR 缓存、鼠标悬停与上下封预加载、局部乐观更新、`content-visibility` 虚拟化滚动。

### 4. 智能分类 & 验证码一键提取
- 自动归类**验证码、账单发票、安全通知、工作协作、订阅资讯**；
- 自动提取 4–8 位验证码并在列表与正文顶部提供**一键复制验证码**胶囊；
- 支持用户自定义优先规则（包含 / 等于 / 安全正则 -> 自动归类、标星、已读）。

### 5. 7 层纵深安全防护
- **邮箱授权码加密存储**（PBKDF2-HMAC-SHA256 + Encrypt-then-MAC）；
- **HTML 邮件 DOM 白名单清洗 + 无脚本沙箱 `iframe` + 内嵌 CSP**，默认拦截远程追踪图片；
- **附件独立沙箱 CSP 隔离**，彻底防止 SVG/HTML 附件存储型 XSS；
- **CSRF 同源校验 + 防 DNS Rebinding + Anti-SSRF 内网拦截 + 登录防暴力破解限流**；
- 详见 [SECURITY.md](SECURITY.md)。

---

## 快速启动

### 方式一：本地 Python 一键启动（零依赖）

```bash
git clone https://github.com/R0yking/omnimail.git
cd omnimail
python3 server.py
```

打开浏览器访问 `http://127.0.0.1:8765`，注册首个账号（自动成为管理员）即可开始使用。Windows 用户可直接双击 `start.bat`。

### 方式二：公网服务器一键满防上线（含自动 HTTPS）

内置 Caddy v2 自动申请与续期免费 Let's Encrypt HTTPS 证书：

```bash
bash deploy.sh
```

完整部署与容器平台（Zeabur / Railway / Render）环境变量说明请参阅 [DEPLOY.md](DEPLOY.md)。

---

## 环境变量说明

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MAILHUB_HOST` | `127.0.0.1` | 监听地址（容器或公网部署设为 `0.0.0.0`） |
| `MAILHUB_PORT` | `8765` | 监听端口 |
| `MAILHUB_SECRET_KEY` | 自动生成 | 32–48 位强随机密钥，用于加密邮箱授权码与签发会话 |
| `MAILHUB_ALLOW_REGISTRATION` | `true` | 是否允许新用户自由注册（也可由管理员在网页设置中切换） |
| `MAILHUB_ALLOWED_HOSTS` | 本地地址 | 公网域名白名单（防 Host 头注入 / DNS Rebinding） |
| `MAILHUB_TRUST_PROXY` | `false` | 经由 Nginx/Caddy 反向代理时设为 `true` |
| `MAILHUB_COOKIE_SECURE` | `false` | HTTPS 部署时设为 `true`，强制 Cookie 仅走加密通道 |
| `MAILHUB_DATA_DIR` | `./data` | SQLite 数据库与附件存储目录 |

---

## 项目结构

```text
omnimail/
├── server.py                 # 多用户 REST API 与安全加固 HTTP 服务
├── backend/
│   ├── config.py             # 配置与 .env 加载
│   ├── crypto.py             # PBKDF2 + Encrypt-then-MAC 凭证加密与会话签名
│   ├── database.py           # 多用户 SQLite WAL 持久层与租户防 IDOR 隔离
│   ├── security.py           # DOM HTML 清洗器、Anti-SSRF、限流器、防 ReDoS
│   ├── mail_client.py        # 真实 IMAP/SMTP 收发、网易 IMAP ID、mUTF-7 解码
│   ├── providers.py          # 12 家国内外主流邮箱预设与授权码指引
│   ├── classifier.py         # 智能分类、验证码提取与自定义规则引擎
│   └── demo_data.py          # 按用户隔离的多邮箱演示数据
├── static/                   # 纯原生零构建 Gmail 风格前端 SPA
├── Dockerfile                # 非 root 生产镜像（含健康检查）
├── docker-compose.prod.yml   # OmniMail + Caddy 自动 HTTPS 生产编排
├── Caddyfile                 # Caddy 自动 SSL 反向代理配置
├── deploy.sh                 # Linux 服务器一键上线脚本
└── pack-for-upload.ps1       # Windows 防隐私泄露打包脚本
```

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
