"""Rich multi-provider demo dataset so users can experience OmniMail immediately."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List

from .config import ATTACHMENTS_DIR, ensure_directories
from .database import (
    create_account,
    create_rule,
    delete_all_demo_accounts,
    get_conn,
    list_rules,
    save_draft,
    save_message_with_attachments,
    set_setting,
)


def _ago(hours: float = 0, minutes: float = 0) -> str:
    dt = datetime.now(timezone.utc) - timedelta(hours=hours, minutes=minutes)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_demo_attachment(filename: str, content: bytes) -> str:
    ensure_directories()
    demo_dir = ATTACHMENTS_DIR / "demo"
    demo_dir.mkdir(parents=True, exist_ok=True)
    target = demo_dir / filename
    target.write_bytes(content)
    return f"demo/{filename}"


def seed_demo_data(user_id: int, force_reset: bool = False) -> Dict[str, int]:
    """Seed realistic accounts across QQ, 163, Gmail, Outlook, iCloud and Aliyun for a specific user."""
    if force_reset:
        delete_all_demo_accounts(user_id)
        with get_conn() as conn:
            conn.execute("DELETE FROM drafts WHERE user_id = ? AND account_id IS NULL", (user_id,))

    with get_conn() as conn:
        existing_demo = conn.execute(
            "SELECT COUNT(*) c FROM accounts WHERE user_id = ? AND is_demo = 1", (user_id,)
        ).fetchone()["c"]
        if existing_demo > 0 and not force_reset:
            return {"accounts": existing_demo, "messages": 0}

    demo_accounts_spec = [
        {
            "provider_id": "qq",
            "email": "lin.chen@qq.com",
            "display_name": "林晨 (QQ个人)",
            "is_demo": True,
        },
        {
            "provider_id": "163",
            "email": "linchen_dev@163.com",
            "display_name": "林晨 (网易工作)",
            "is_demo": True,
        },
        {
            "provider_id": "gmail",
            "email": "linchen.studio@gmail.com",
            "display_name": "Lin Chen (Gmail)",
            "is_demo": True,
        },
        {
            "provider_id": "outlook",
            "email": "linchen.global@outlook.com",
            "display_name": "Lin Chen (Outlook)",
            "is_demo": True,
        },
        {
            "provider_id": "icloud",
            "email": "linchen@icloud.com",
            "display_name": "林晨 (iCloud)",
            "is_demo": True,
        },
        {
            "provider_id": "aliyun",
            "email": "finance@linchen-lab.aliyun.com",
            "display_name": "阿里账单专用",
            "is_demo": True,
        },
    ]

    acc_map: Dict[str, int] = {}
    for spec in demo_accounts_spec:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT id FROM accounts WHERE user_id = ? AND email = ?", (user_id, spec["email"])
            ).fetchone()
        if row:
            acc_map[spec["provider_id"]] = row["id"]
        else:
            created = create_account(user_id, spec)
            acc_map[spec["provider_id"]] = created["id"]

    # Create sample attachment files on disk
    svg_chart = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="640" height="320" viewBox="0 0 640 320">'
        '<rect width="640" height="320" rx="16" fill="#0F172A"/>'
        '<text x="36" y="48" fill="#F8FAFC" font-family="sans-serif" font-size="20" font-weight="bold">Q4 产品增长核心指标概览</text>'
        '<text x="36" y="74" fill="#94A3B8" font-family="sans-serif" font-size="13">OmniMail 演示图表附件 · 活跃用户与转化趋势</text>'
        '<rect x="48" y="210" width="64" height="72" rx="6" fill="#3B82F6"/>'
        '<rect x="148" y="170" width="64" height="112" rx="6" fill="#3B82F6"/>'
        '<rect x="248" y="140" width="64" height="142" rx="6" fill="#2563EB"/>'
        '<rect x="348" y="112" width="64" height="170" rx="6" fill="#1D4ED8"/>'
        '<rect x="448" y="92" width="64" height="190" rx="6" fill="#10B981"/>'
        '<text x="64" y="302" fill="#CBD5E1" font-family="sans-serif" font-size="12">8月</text>'
        '<text x="164" y="302" fill="#CBD5E1" font-family="sans-serif" font-size="12">9月</text>'
        '<text x="260" y="302" fill="#CBD5E1" font-family="sans-serif" font-size="12">10月</text>'
        '<text x="360" y="302" fill="#CBD5E1" font-family="sans-serif" font-size="12">11月</text>'
        '<text x="460" y="302" fill="#6EE7B7" font-family="sans-serif" font-size="12">12月</text>'
        "</svg>"
    ).encode("utf-8")

    invoice_txt = (
        "========================================\n"
        "          增值税电子普通发票明细\n"
        "========================================\n"
        "发票号码: 2631200000894125\n"
        "开票日期: 2026-12-01\n"
        "销售方: 阿里云计算有限公司\n"
        "购买方: 林晨工作室\n"
        "服务项目: 轻量应用服务器 ECS (2核2G · 香港节点 · 12个月)\n"
        "合计金额: ¥ 288.00\n"
        "税率/税额: 6% / ¥ 16.30\n"
        "备注: OmniMail 演示附件，可直接下载或用于财务归档。\n"
    ).encode("utf-8")

    brief_md = (
        "# 2026 Q4 统一消息工作台评审纪要\n\n"
        "## 核心结论\n"
        "1. 完成 QQ / 163 / Gmail / Outlook / iCloud 统一收件箱接入。\n"
        "2. 验证码一键提取与复制功能将登录验证耗时降低 70%。\n"
        "3. 下周重点推进规则自动化与移动端适配优化。\n"
    ).encode("utf-8")

    chart_path = _write_demo_attachment("Q4-增长指标概览.svg", svg_chart)
    invoice_path = _write_demo_attachment("阿里云电子发票-202612.txt", invoice_txt)
    brief_path = _write_demo_attachment("Q4产品评审纪要.md", brief_md)

    demo_messages: List[Dict] = [
        {
            "account_id": acc_map["qq"],
            "folder": "INBOX",
            "sender_name": "腾讯云安全中心",
            "sender_email": "no-reply@cloud.tencent.com",
            "recipients": "lin.chen@qq.com",
            "subject": "【腾讯云】登录验证码：482916（5分钟内有效）",
            "snippet": "您正在进行控制台安全登录操作，本次一次性验证码为 482916，请勿泄露给他人。",
            "body_text": (
                "尊敬的用户：\n\n"
                "您正在登录腾讯云控制台，本次登录验证码为：482916，有效期 5 分钟。\n"
                "如果并非您本人操作，请立即前往账号安全中心修改密码并检查登录设备。\n\n"
                "腾讯云安全团队"
            ),
            "body_html": (
                '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;max-width:560px;margin:0 auto;padding:24px;border:1px solid #e5e7eb;border-radius:12px;background:#ffffff;">'
                '<div style="font-size:14px;color:#2563eb;font-weight:600;margin-bottom:8px;">腾讯云安全中心</div>'
                '<h2 style="margin:0 0 12px;font-size:20px;color:#111827;">控制台安全登录验证</h2>'
                '<p style="color:#4b5563;line-height:1.6;">您正在尝试登录腾讯云账号，请使用下方 6 位验证码完成验证（5 分钟内有效）：</p>'
                '<div style="margin:20px 0;padding:18px;text-align:center;background:#f5f3ff;border:1px dashed #8b5cf6;border-radius:10px;font-size:32px;font-weight:700;letter-spacing:8px;color:#6d28d9;">482916</div>'
                '<p style="font-size:12px;color:#9ca3af;">如非本人操作，请忽略此邮件并及时修改密码。</p>'
                "</div>"
            ),
            "date_iso": _ago(minutes=6),
            "is_read": False,
            "is_starred": False,
        },
        {
            "account_id": acc_map["gmail"],
            "folder": "INBOX",
            "sender_name": "GitHub",
            "sender_email": "notifications@github.com",
            "recipients": "linchen.studio@gmail.com",
            "cc": "team-review@linchen.dev",
            "subject": "[omnimail/web-client] Pull Request #142: Support multi-account unified search & OTP extraction",
            "snippet": "alex-wu requested your code review on PR #142: Added unified SQLite indexing and real-time provider filters.",
            "body_text": (
                "alex-wu requested your review on omnimail/web-client#142.\n\n"
                "Summary of changes:\n"
                "- Unified IMAP sync worker supporting QQ, 163 (with RFC 2971 IMAP ID), Gmail, Outlook, iCloud\n"
                "- Automatic OTP verification code extractor with one-click copy\n"
                "- Sandboxed HTML email renderer blocking remote tracking pixels by default\n\n"
                "Review the Pull Request when you have a moment!"
            ),
            "body_html": (
                '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;color:#1f2937;line-height:1.65;">'
                '<p><strong>alex-wu</strong> requested your code review on <span style="color:#2563eb;font-weight:600;">omnimail/web-client#142</span>.</p>'
                '<div style="background:#f8fafc;border-left:4px solid #2563eb;padding:14px 16px;border-radius:6px;margin:16px 0;">'
                '<div style="font-weight:600;margin-bottom:6px;">主要改动清单</div>'
                '<ul style="margin:0;padding-left:18px;">'
                '<li>支持国内（QQ / 163 / 126 / 阿里 / 新浪 / 企业邮）与国际主流邮箱统一同步</li>'
                '<li>智能提取验证码、账单、安全提醒与工作协作邮件</li>'
                '<li>内置沙箱 HTML 安全渲染与附件预览下载</li>'
                '</ul></div>'
                '<p style="color:#6b7280;font-size:13px;">— You are receiving this because your review was requested.</p>'
                "</div>"
            ),
            "date_iso": _ago(minutes=28),
            "is_read": False,
            "is_starred": True,
            "attachments": [
                {
                    "filename": "Q4产品评审纪要.md",
                    "content_type": "text/markdown",
                    "size_bytes": len(brief_md),
                    "storage_path": brief_path,
                }
            ],
        },
        {
            "account_id": acc_map["aliyun"],
            "folder": "INBOX",
            "sender_name": "阿里云财务中心",
            "sender_email": "billing@notice.aliyun.com",
            "recipients": "finance@linchen-lab.aliyun.com",
            "subject": "【电子发票】阿里云 2026年12月 轻量应用服务器账单与发票已开具（¥288.00）",
            "snippet": "尊敬的客户，您申请的增值税电子普通发票已开具完成，发票金额 ¥288.00，请查收附件明细。",
            "body_text": (
                "尊敬的阿里云用户：\n\n"
                "您的 2026 年 12 月云服务消费账单已结清，电子发票已生成，详情如下：\n"
                "- 订单编号：20261201993812\n"
                "- 产品名称：轻量应用服务器（香港节点 2核2G）\n"
                "- 实付金额：¥ 288.00\n"
                "- 发票状态：已开具（见附件）\n"
            ),
            "body_html": (
                '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;max-width:600px;color:#1f2937;">'
                '<div style="background:#fff7ed;border:1px solid #fed7aa;border-radius:10px;padding:18px 20px;margin-bottom:16px;">'
                '<div style="color:#ea580c;font-weight:700;font-size:15px;">阿里云财务通知 · 电子发票已开具</div>'
                '<div style="font-size:28px;font-weight:700;color:#111827;margin-top:6px;">¥ 288.00</div>'
                '<div style="font-size:13px;color:#6b7280;margin-top:4px;">轻量应用服务器 ECS（香港节点 · 12个月）</div>'
                '</div>'
                '<table style="width:100%;border-collapse:collapse;font-size:14px;">'
                '<tr><td style="padding:8px 0;color:#6b7280;border-bottom:1px solid #f3f4f6;">订单编号</td><td style="padding:8px 0;text-align:right;border-bottom:1px solid #f3f4f6;">20261201993812</td></tr>'
                '<tr><td style="padding:8px 0;color:#6b7280;border-bottom:1px solid #f3f4f6;">发票类型</td><td style="padding:8px 0;text-align:right;border-bottom:1px solid #f3f4f6;">增值税电子普通发票</td></tr>'
                '<tr><td style="padding:8px 0;color:#6b7280;">开票日期</td><td style="padding:8px 0;text-align:right;">2026-12-01</td></tr>'
                '</table></div>'
            ),
            "date_iso": _ago(hours=1, minutes=15),
            "is_read": False,
            "is_starred": False,
            "attachments": [
                {
                    "filename": "阿里云电子发票-202612.txt",
                    "content_type": "text/plain",
                    "size_bytes": len(invoice_txt),
                    "storage_path": invoice_path,
                }
            ],
        },
        {
            "account_id": acc_map["163"],
            "folder": "INBOX",
            "sender_name": "周明远 · 产品总监",
            "sender_email": "zhou.mingyuan@partner-tech.cn",
            "recipients": "linchen_dev@163.com",
            "cc": "design@partner-tech.cn",
            "subject": "周四下午 15:00 Q4 增长复盘会议邀请（附最新数据图表）",
            "snippet": "林晨你好，本周四下午三点我们同步一下 Q4 增长数据和多端发布排期，附件是最新的月度趋势图。",
            "body_text": (
                "林晨你好：\n\n"
                "本周四（12月3日）下午 15:00 - 16:00 我们将举行 Q4 增长复盘与下一阶段规划评审会。\n"
                "会议议题：\n"
                "1. 8-12月核心指标达成复盘（见附件趋势图）\n"
                "2. 全邮汇 Web 工作台正式上线准备清单\n"
                "3. 2027 Q1 重点自动化需求排期\n\n"
                "如时间有冲突请直接回复本邮件，谢谢！\n"
                "明远"
            ),
            "body_html": (
                '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;line-height:1.7;color:#1f2937;">'
                '<p>林晨你好：</p>'
                '<p>本周四（12月3日）下午 <strong>15:00 - 16:00</strong> 我们将举行 Q4 增长复盘与下一阶段规划评审会。</p>'
                '<ol style="background:#f9fafb;padding:16px 16px 16px 34px;border-radius:8px;border:1px solid #e5e7eb;">'
                '<li>8-12月核心指标达成复盘（已附 SVG 趋势图）</li>'
                '<li>全邮汇 Web 工作台上线准备与部署检查清单</li>'
                '<li>2027 Q1 重点自动化规则与客户端集成排期</li>'
                '</ol>'
                '<p>请提前查收附件，如时间有冲突欢迎直接回复确认！</p>'
                '<p style="color:#6b7280;">— 周明远 · 产品中心</p>'
                "</div>"
            ),
            "date_iso": _ago(hours=2, minutes=40),
            "is_read": False,
            "is_starred": True,
            "attachments": [
                {
                    "filename": "Q4-增长指标概览.svg",
                    "content_type": "image/svg+xml",
                    "size_bytes": len(svg_chart),
                    "storage_path": chart_path,
                }
            ],
        },
        {
            "account_id": acc_map["icloud"],
            "folder": "INBOX",
            "sender_name": "Apple",
            "sender_email": "appleid@id.apple.com",
            "recipients": "linchen@icloud.com",
            "subject": "安全提醒：您的 Apple 账户刚刚在新设备上登录",
            "snippet": "您的 Apple ID (linchen@icloud.com) 已在 Windows 11 上的 Chrome 浏览器中用于登录 iCloud。",
            "body_text": (
                "您好，林晨：\n\n"
                "您的 Apple 账户 (linchen@icloud.com) 刚刚在以下设备上进行了新设备登录：\n"
                "- 时间：2026年12月1日 20:15 (GMT+8)\n"
                "- 位置：中国 上海\n"
                "- 客户端：iCloud Web / IMAP\n\n"
                "如果这是您本人操作，无需采取任何措施；否则请立即前往 account.apple.com 重置密码。"
            ),
            "body_html": (
                '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;max-width:560px;color:#111827;line-height:1.65;">'
                '<div style="padding:14px 18px;background:#fef2f2;border:1px solid #fecaca;border-radius:10px;color:#991b1b;font-weight:600;margin-bottom:16px;">'
                '安全提醒：检测到新设备登录您的 Apple 账户'
                '</div>'
                '<p>您的 Apple ID (<strong>linchen@icloud.com</strong>) 刚刚完成了一次新会话登录：</p>'
                '<ul style="color:#374151;"><li>时间：2026年12月1日 20:15 (GMT+8)</li><li>地点：中国 上海</li><li>访问方式：IMAP 安全客户端</li></ul>'
                '<p style="font-size:13px;color:#6b7280;">若非您本人操作，请尽快前往 Apple 账户安全页修改密码并撤销 App 专用密码。</p>'
                "</div>"
            ),
            "date_iso": _ago(hours=3, minutes=50),
            "is_read": False,
            "is_starred": False,
        },
        {
            "account_id": acc_map["outlook"],
            "folder": "INBOX",
            "sender_name": "OpenAI / AI Developer Weekly",
            "sender_email": "digest@aiweekly.dev",
            "recipients": "linchen.global@outlook.com",
            "subject": "AI Engineering Weekly Digest #108: Local-first tools & Email Agents",
            "snippet": "This week's top picks: building privacy-first unified inboxes, local SQLite search patterns, and zero-dependency web servers.",
            "body_text": (
                "AI Engineering Weekly Digest #108\n\n"
                "Top Highlights:\n"
                "1. Local-first personal productivity apps are making a huge comeback.\n"
                "2. Why sandboxed HTML rendering matters for modern webmail clients.\n"
                "3. Practical IMAP/SMTP tricks across global and Chinese mail providers.\n\n"
                "Click unsubscribe at the bottom if you no longer wish to receive this newsletter."
            ),
            "body_html": (
                '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;max-width:600px;color:#1f2937;line-height:1.7;">'
                '<div style="background:linear-gradient(135deg,#0f172a,#1e3a8a);color:#ffffff;padding:24px;border-radius:12px;margin-bottom:18px;">'
                '<div style="font-size:12px;text-transform:uppercase;letter-spacing:1.2px;opacity:0.8;">WEEKLY DIGEST · ISSUE #108</div>'
                '<h2 style="margin:6px 0 0;font-size:22px;">Local-first Tools &amp; Unified Mail Workflows</h2>'
                '</div>'
                '<p>精选本周开发者生态最值得关注的 3 篇工程实践：</p>'
                '<ul>'
                '<li><strong>本地优先架构回归</strong>：为什么越来越多开发者倾向使用 SQLite + 自托管服务掌握数据主权。</li>'
                '<li><strong>Webmail 安全渲染实践</strong>：如何在保留邮件精美排版的同时隔绝恶意脚本与追踪像素。</li>'
                '<li><strong>跨厂商邮箱互联避坑指南</strong>：从 163 的 IMAP ID 握手到 Gmail 应用专用密码。</li>'
                '</ul>'
                '<p style="font-size:12px;color:#9ca3af;margin-top:20px;">不想再收到此类周刊？随时可点击 Unsubscribe 退订。</p>'
                "</div>"
            ),
            "date_iso": _ago(hours=6),
            "is_read": True,
            "is_starred": False,
        },
        {
            "account_id": acc_map["gmail"],
            "folder": "INBOX",
            "sender_name": "Stripe Billing",
            "sender_email": "receipts@stripe.com",
            "recipients": "linchen.studio@gmail.com",
            "subject": "Your receipt from Figma Pro (#2910-8841) - $15.00",
            "snippet": "Amount paid: $15.00 USD. Payment received on Dec 1, 2026 for Figma Professional Monthly Plan.",
            "body_text": (
                "Receipt from Figma, Inc.\n"
                "Receipt number: #2910-8841\n"
                "Amount paid: $15.00 USD\n"
                "Date paid: December 1, 2026\n"
                "Plan: Figma Professional Seat (Monthly)\n"
                "Thank you for your payment!"
            ),
            "body_html": (
                '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;max-width:520px;border:1px solid #e5e7eb;border-radius:12px;padding:22px;">'
                '<div style="font-size:13px;color:#6b7280;">Receipt from Figma, Inc.</div>'
                '<div style="font-size:30px;font-weight:700;color:#111827;margin:6px 0 14px;">$15.00 <span style="font-size:14px;font-weight:500;color:#10b981;">Paid</span></div>'
                '<p style="font-size:14px;color:#374151;">Receipt #2910-8841 · Figma Professional Seat (Monthly Subscription)</p>'
                '<p style="font-size:13px;color:#6b7280;">Payment received via Visa ending in 4242.</p>'
                "</div>"
            ),
            "date_iso": _ago(hours=9, minutes=20),
            "is_read": True,
            "is_starred": False,
        },
        {
            "account_id": acc_map["163"],
            "folder": "INBOX",
            "sender_name": "网易账号安全",
            "sender_email": "security@service.netease.com",
            "recipients": "linchen_dev@163.com",
            "subject": "您的网易邮箱验证码为 739205，请妥善保管",
            "snippet": "您正在绑定第三方安全邮箱客户端，动态校验码 739205，10分钟内有效。",
            "body_text": "尊敬的网易用户：您正在授权第三方客户端接入，动态验证码为 739205，10分钟内有效，请勿告知他人。",
            "body_html": "",
            "date_iso": _ago(hours=14),
            "is_read": True,
            "is_starred": False,
        },
        {
            "account_id": acc_map["qq"],
            "folder": "INBOX",
            "sender_name": "OmniMail 欢迎助手",
            "sender_email": "welcome@omnimail.local",
            "recipients": "lin.chen@qq.com",
            "subject": "欢迎使用全邮汇 OmniMail！三步接入您的全部真实邮箱",
            "snippet": "当前您正在体验演示模式。点击左侧「+ 添加邮箱」即可通过 IMAP/SMTP 接入 QQ、163、Gmail、Outlook、iCloud 等全部真实邮箱。",
            "body_text": (
                "欢迎来到全邮汇（OmniMail）！\n\n"
                "现在看到的 6 个账号为内置演示数据，您可以随心体验统一收件箱、验证码一键复制、智能分类规则、附件预览与写信功能。\n\n"
                "如何接入您的真实邮箱：\n"
                "1. 点击左侧边栏「+ 添加邮箱」选择服务商（支持 12 种主流预设 + 自定义服务器）。\n"
                "2. 参考弹窗内置的「授权码获取指引」填写邮箱与授权码。\n"
                "3. 点击「测试连接」验证通过后保存，即可同步真实收件箱并收发邮件！\n\n"
                "不需要演示数据时，可在左下角「系统设置」中一键清除演示数据。"
            ),
            "body_html": (
                '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;line-height:1.75;color:#1f2937;">'
                '<h2 style="margin-top:0;color:#111827;">欢迎来到全邮汇 OmniMail</h2>'
                '<p>当前展示的是涵盖 <strong>QQ、网易 163、Gmail、Outlook、iCloud、阿里邮箱</strong> 的多邮箱聚合演示数据，您可以先体验完整交互。</p>'
                '<div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:10px;padding:16px 18px;margin:16px 0;">'
                '<div style="font-weight:700;color:#1d4ed8;margin-bottom:8px;">三步接入您的真实邮箱</div>'
                '<ol style="margin:0;padding-left:20px;">'
                '<li>点击左侧栏 <strong>「+ 添加邮箱」</strong>，输入邮箱地址后系统会自动识别服务商与 IMAP/SMTP 参数。</li>'
                '<li>按照右侧内置的 <strong>「授权码获取指南」</strong> 填入授权码或应用专用密码。</li>'
                '<li>点击 <strong>「测试连接」</strong> 并保存，即可实时同步邮件、使用多账号自由切换发信。</li>'
                '</ol></div>'
                '<p style="font-size:13px;color:#6b7280;">提示：接入真实邮箱后，可在左下角「系统设置」中一键清空演示账号，保持工作区纯净。</p>'
                "</div>"
            ),
            "date_iso": _ago(hours=20),
            "is_read": False,
            "is_starred": True,
        },
        {
            "account_id": acc_map["163"],
            "folder": "SENT",
            "sender_name": "林晨 (网易工作)",
            "sender_email": "linchen_dev@163.com",
            "recipients": "zhou.mingyuan@partner-tech.cn",
            "subject": "Re: 周四下午 15:00 Q4 增长复盘会议邀请",
            "snippet": "收到，周四下午 15:00 准时参加，数据图表已经提前过目，会上重点对齐部署方案。",
            "body_text": "明远好：\n\n收到，周四下午 15:00 准时参会，附件图表已阅，我们会上重点同步上线和部署方案。\n\n林晨",
            "body_html": "<p>明远好：</p><p>收到，周四下午 15:00 准时参会，附件图表已阅，我们会上重点同步上线和部署方案。</p><p>林晨</p>",
            "date_iso": _ago(hours=2, minutes=10),
            "is_read": True,
            "is_starred": False,
        },
    ]

    inserted_msgs = 0
    for item in demo_messages:
        atts = item.pop("attachments", None)
        _, is_new = save_message_with_attachments(user_id, item, attachments=atts)
        if is_new:
            inserted_msgs += 1

    # Seed one helpful draft for this user
    with get_conn() as conn:
        draft_cnt = conn.execute("SELECT COUNT(*) c FROM drafts WHERE user_id = ?", (user_id,)).fetchone()["c"]
    if draft_cnt == 0:
        save_draft(
            user_id,
            {
                "account_id": acc_map["gmail"],
                "to_addr": "team@partner-tech.cn",
                "cc_addr": "",
                "subject": "【草稿】全邮汇多邮箱整合方案说明",
                "body_text": "各位好，以下是我们新的多邮箱聚合工作台接入清单与上线排期，请查收：",
                "body_html": "<p>各位好，以下是我们新的多邮箱聚合工作台接入清单与上线排期，请查收：</p>",
            },
        )

    # Seed one sample custom rule if empty for this user
    if not list_rules(user_id):
        create_rule(
            user_id,
            {
                "name": "重要合作伙伴自动标星",
                "match_field": "sender",
                "match_operator": "contains",
                "match_value": "partner-tech.cn",
                "target_category": "work",
                "action_star": True,
                "action_mark_read": False,
                "enabled": True,
            },
        )

    return {"accounts": len(acc_map), "messages": inserted_msgs}
