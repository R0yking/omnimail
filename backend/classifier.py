"""Smart email classification, OTP code extraction, and custom user rule engine."""
import re
from typing import Dict, List, Optional, Tuple

CATEGORIES: List[Dict] = [
    {"id": "otp", "name": "验证码", "color": "#7C3AED", "bg": "#F3E8FF"},
    {"id": "bill", "name": "账单发票", "color": "#D97706", "bg": "#FEF3C7"},
    {"id": "security", "name": "安全通知", "color": "#DC2626", "bg": "#FEE2E2"},
    {"id": "work", "name": "工作协作", "color": "#2563EB", "bg": "#DBEAFE"},
    {"id": "newsletter", "name": "订阅资讯", "color": "#059669", "bg": "#D1FAE5"},
    {"id": "general", "name": "普通邮件", "color": "#4B5563", "bg": "#F3F4F6"},
]

CATEGORY_MAP = {c["id"]: c for c in CATEGORIES}

# Patterns that strongly indicate a verification code email
OTP_KEYWORD_RE = re.compile(
    r"(验证码|动态码|校验码|安全码|一次性密码|登录码|确认码|"
    r"verification\s*code|security\s*code|one[\-\s]?time\s*(?:pass)?code|"
    r"passcode|auth(?:entication)?\s*code|login\s*code|\bOTP\b|\b2FA\b)",
    re.IGNORECASE,
)

# Extract the code near an OTP keyword first, then fallback to standalone 4-8 digit tokens
OTP_CONTEXT_RE = re.compile(
    r"(?:验证码|动态码|校验码|安全码|确认码|code|OTP|passcode|PIN)[^A-Za-z0-9]{0,24}([0-9]{4,8}|[A-Z0-9]{6})\b",
    re.IGNORECASE,
)
OTP_BEFORE_RE = re.compile(
    r"\b([0-9]{4,8})\b[^A-Za-z0-9]{0,18}(?:是您的|为您的|is your|as your).{0,16}(?:验证码|动态码|code|OTP)",
    re.IGNORECASE,
)
# Fallback: standalone 4-8 digit tokens not preceded by RFC / # / PR / port / version markers
OTP_FALLBACK_DIGIT_RE = re.compile(r"(?<!RFC\s)(?<!#)(?<!\d)(\d{6}|\d{4}|\d{8})(?!\d)", re.IGNORECASE)
OTP_NON_CODE_EMAIL_RE = re.compile(r"\b(pull\s+request|merge\s+request|commit|issue\s*#\d+)\b", re.IGNORECASE)

BILL_RE = re.compile(
    r"(电子发票|增值税|发票|账单|月结单|对账单|收据|付款成功|扣款通知|续费成功|订单确认|消费明细|报销|"
    r"\binvoice\b|\breceipt\b|\bbilling\b|\bpayment\s+received\b|\bstatement\b|\border\s+confirm)",
    re.IGNORECASE,
)

SECURITY_RE = re.compile(
    r"(异地登录|新设备登录|安全提醒|安全警报|风险提示|密码重置|修改密码|登录异常|授权变更|停用提醒|"
    r"security\s+alert|new\s+sign[\-\s]?in|password\s+reset|unusual\s+activity|login\s+alert|two[\-\s]?factor)",
    re.IGNORECASE,
)

WORK_RE = re.compile(
    r"(会议邀请|日程提醒|周报|月报|需求评审|审批|项目进度|合同|汇报|入职|面试|排期|发布说明|"
    r"pull\s+request|merge\s+request|assigned\s+to\s+you|mentioned\s+you|code\s+review|"
    r"\bjira\b|\bgithub\b|\bgitlab\b|\bfigma\b|\blinear\b|\bnotion\b|meeting\s+invitation)",
    re.IGNORECASE,
)

NEWSLETTER_RE = re.compile(
    r"(退订|取消订阅|每周精选|周刊|特惠|限时优惠|促销|折扣|新品发布|会员专享|早报|晚报|"
    r"\bunsubscribe\b|\bnewsletter\b|\bweekly\s+digest\b|\bpromo(?:tion)?\b|view\s+in\s+browser)",
    re.IGNORECASE,
)


def extract_otp_code(subject: str, text: str) -> str:
    combined = f"{subject}\n{text}"
    if not OTP_KEYWORD_RE.search(combined):
        return ""
    if OTP_NON_CODE_EMAIL_RE.search(subject):
        return ""

    for pattern in (OTP_CONTEXT_RE, OTP_BEFORE_RE):
        match = pattern.search(combined)
        if match:
            candidate = match.group(1).strip()
            # Filter out years like 2025/2026
            if candidate not in {"2024", "2025", "2026", "2027", "2028"}:
                return candidate

    # Fallback: only check subject directly if a clean standalone digit code is present
    for match in OTP_FALLBACK_DIGIT_RE.finditer(subject):
        candidate = match.group(1)
        if candidate not in {"2024", "2025", "2026", "2027", "2028"}:
            return candidate
    return ""


def _rule_matches(rule: Dict, sender: str, subject: str, body: str) -> bool:
    if not rule.get("enabled", 1):
        return False
    field = rule.get("match_field", "any")
    op = rule.get("match_operator", "contains")
    pattern = (rule.get("match_value") or "").strip()
    if not pattern:
        return False

    if field == "sender":
        target = sender
    elif field == "subject":
        target = subject
    elif field == "body":
        target = body
    else:
        target = f"{sender}\n{subject}\n{body}"

    if op == "equals":
        return target.strip().lower() == pattern.lower()
    if op == "regex":
        try:
            return bool(re.search(pattern, target, re.IGNORECASE))
        except re.error:
            return False
    # default: contains
    return pattern.lower() in target.lower()


def classify_message(
    sender: str,
    subject: str,
    body_text: str,
    custom_rules: Optional[List[Dict]] = None,
) -> Tuple[str, str, Dict]:
    """Return (category_id, otp_code, rule_effects).

    rule_effects can contain {"auto_star": bool, "auto_read": bool, "matched_rule": str}.
    """
    sender = sender or ""
    subject = subject or ""
    body_text = body_text or ""
    combined = f"{subject}\n{body_text[:2500]}"

    otp_code = extract_otp_code(subject, body_text)
    effects: Dict = {"auto_star": False, "auto_read": False, "matched_rule": ""}

    # 1. Custom rules take top priority
    if custom_rules:
        for rule in custom_rules:
            if _rule_matches(rule, sender, subject, body_text):
                cat = rule.get("target_category") or "general"
                if cat not in CATEGORY_MAP:
                    cat = "general"
                effects["auto_star"] = bool(rule.get("action_star"))
                effects["auto_read"] = bool(rule.get("action_mark_read"))
                effects["matched_rule"] = rule.get("name", "")
                return cat, otp_code, effects

    # 2. Built-in smart heuristics
    if otp_code or (OTP_KEYWORD_RE.search(subject) and not OTP_NON_CODE_EMAIL_RE.search(subject)):
        return "otp", otp_code, effects

    if BILL_RE.search(combined):
        return "bill", otp_code, effects

    if SECURITY_RE.search(combined):
        return "security", otp_code, effects

    if WORK_RE.search(f"{sender}\n{combined}"):
        return "work", otp_code, effects

    if NEWSLETTER_RE.search(combined):
        return "newsletter", otp_code, effects

    return "general", otp_code, effects
