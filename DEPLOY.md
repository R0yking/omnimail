# OmniMail 全邮汇 · 公网满防上传与自动 HTTPS 部署指南

本项目已内置 **7 层纵深安全防护** 与 **公网自动熔断护栏（Fail-Closed）**——在任何公网环境（`0.0.0.0`）启动时，如果尚未配置访问密码，系统会自动锁死全部接口并生成一次性初始化令牌，绝不裸奔暴露邮箱数据。

---

## 一、三步完成公网满防上线（推荐：含自动 HTTPS）

### 第 1 步：在 Windows 一键生成干净的上传包

在 `c:\gemini\mail-hub` 运行（默认自动剔除您本机的 `data/` 隐私数据与 `.env`）：

```powershell
.\pack-for-upload.ps1
```

会生成 `dist\omnimail-upload-bundle.zip`。（若希望把本机已接好的邮箱和加密缓存一并迁移到自己的私人服务器，可加 `-IncludeData` 参数。）

### 第 2 步：上传压缩包到云服务器（Linux VPS）

通过 `scp`、FinalShell、宝塔或 SFTP 将 `omnimail-upload-bundle.zip` 上传至服务器（如 `/opt/`），并将您的域名（例如 `mail.yourdomain.com`）A 记录解析到服务器公网 IP，确保安全组放行 `80` 和 `443` 端口。

### 第 3 步：一键启动自动 HTTPS + 访问密码锁

```bash
unzip omnimail-upload-bundle.zip -d omnimail
cd omnimail
bash deploy.sh
```

脚本会引导您输入域名和管理员访问密码（留空则自动生成高强度随机密码及 48 位加密主密钥），并自动拉起：
- **`omnimail` 容器**（非 root 用户运行，仅在 Docker 内网监听，禁止公网绕过 HTTPS 直连 8765）
- **`caddy` 容器**（自动向 Let's Encrypt 申请并永久自动续期免费 HTTPS 证书，开启 HSTS 与 `Secure; SameSite=Strict` Cookie）

---

## 二、部署到容器 PaaS 平台（Zeabur / Railway / Render）

直接上传仓库/代码并选择 `Dockerfile` 构建即可。建议配置以下环境变量：

| 环境变量 | 是否必填 | 说明 |
| --- | --- | --- |
| `MAILHUB_ACCESS_PASSWORD` | **强烈建议** | 网页访问密码（≥8 位含字母与数字）；即使留空也会触发公网一次性令牌初始化锁 |
| `MAILHUB_SECRET_KEY` | **强烈建议** | 32–48 位随机字符串，用于加密存储所有邮箱授权码 |
| `MAILHUB_ALLOWED_HOSTS` | 推荐 | 绑定域名（如 `mail.yourdomain.com`），防 Host 头注入 |
| `MAILHUB_TRUST_PROXY` | 推荐 | 设为 `true`，正确识别反代后的真实客户端 IP 用于防暴破限流 |
| `MAILHUB_COOKIE_SECURE` | 推荐 | 设为 `true`，强制会话 Cookie 仅在 HTTPS 通道传输 |
| `MAILHUB_DATA_DIR` | 可选 | 持久化卷挂载路径，默认 `/app/data` |

> **如果部署时忘记设置 `MAILHUB_ACCESS_PASSWORD`**：系统会自动拒绝任何未认证访问，并在服务器日志（`docker logs omnimail`）中打印一次性初始化令牌，打开网页输入令牌即可在线完成管理员密码初始化。

---

## 三、备份与迁移

只需定期备份服务器上的 `data/` 目录（含 `mailhub.db`、`.secret_key`、`attachments/`）以及 `.env` 文件，即可完整迁移恢复全部邮箱与缓存。
