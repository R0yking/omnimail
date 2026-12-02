#!/usr/bin/env bash
set -euo pipefail

echo "================================================================"
echo "  OmniMail 全邮汇 · 公网满防一键上线脚本（含自动 HTTPS）"
echo "================================================================"

if ! command -v docker >/dev/null 2>&1; then
  echo "[错误] 未检测到 Docker，请先安装 Docker：https://docs.docker.com/engine/install/"
  exit 1
fi

if docker compose version >/dev/null 2>&1; then
  COMPOSE_CMD="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE_CMD="docker-compose"
else
  echo "[错误] 未检测到 docker compose 插件，请先安装 Docker Compose。"
  exit 1
fi

gen_random() {
  local len="${1:-32}"
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 48 | tr -dc 'A-Za-z0-9' | head -c "$len"
  else
    python3 -c "import secrets, string; a=string.ascii_letters+string.digits; print(''.join(secrets.choice(a) for _ in range($len)))"
  fi
}

if [ ! -f .env ]; then
  echo ""
  echo ">>> 首次部署配置（将自动写入权限为 600 的 .env 文件）"
  read -r -p "1. 请输入已解析到本服务器的域名（如 mail.example.com；若暂无域名仅用 IP 测试请直接回车）: " INPUT_DOMAIN
  read -r -s -p "2. 请设置网页访问密码（≥8位含字母和数字；留空则自动生成高强度随机密码）: " INPUT_PWD
  echo ""

  if [ -z "$INPUT_PWD" ]; then
    INPUT_PWD="Omni$(gen_random 10)"
    echo "   已自动生成强访问密码，请妥善记录：$INPUT_PWD"
  fi

  SECRET_KEY="$(gen_random 48)"

  if [ -n "$INPUT_DOMAIN" ]; then
    cat > .env <<EOF
MAILHUB_DOMAIN=${INPUT_DOMAIN}
MAILHUB_ALLOWED_HOSTS=${INPUT_DOMAIN}
MAILHUB_SECRET_KEY=${SECRET_KEY}
MAILHUB_ACCESS_PASSWORD=${INPUT_PWD}
MAILHUB_REQUIRE_AUTH=true
MAILHUB_TRUST_PROXY=true
MAILHUB_COOKIE_SECURE=true
MAILHUB_SYNC_LIMIT=40
MAILHUB_MAX_UPLOAD_MB=25
EOF
    chmod 600 .env
    echo ""
    echo ">>> 正在启动 OmniMail + Caddy 自动 HTTPS 满防生产栈..."
    $COMPOSE_CMD -f docker-compose.prod.yml up -d --build
    echo ""
    echo "================================================================"
    echo "  部署成功！请访问：https://${INPUT_DOMAIN}"
    echo "  最后一道防护（访问密码锁）已自动开启！"
    echo "================================================================"
  else
    cat > .env <<EOF
MAILHUB_SECRET_KEY=${SECRET_KEY}
MAILHUB_ACCESS_PASSWORD=${INPUT_PWD}
MAILHUB_REQUIRE_AUTH=true
MAILHUB_TRUST_PROXY=false
MAILHUB_COOKIE_SECURE=false
MAILHUB_SYNC_LIMIT=40
MAILHUB_MAX_UPLOAD_MB=25
EOF
    chmod 600 .env
    echo ""
    echo ">>> 正在以 IP 模式启动（已强制开启最后一道防护密码锁）..."
    $COMPOSE_CMD -f docker-compose.yml up -d --build
    echo ""
    echo "================================================================"
    echo "  部署成功！请访问：http://<您的服务器IP>:8765"
    echo "  建议绑定域名后重新运行以启用自动 HTTPS 加密传输。"
    echo "================================================================"
  fi
else
  echo ">>> 检测到已有 .env，直接拉起服务..."
  if grep -q "^MAILHUB_DOMAIN=" .env; then
    $COMPOSE_CMD -f docker-compose.prod.yml up -d --build
  else
    $COMPOSE_CMD -f docker-compose.yml up -d --build
  fi
  echo ">>> 服务已更新并启动完成。"
fi
