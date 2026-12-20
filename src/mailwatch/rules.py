"""M4 规则引擎：按优先级匹配黑白名单、关键词、主题正则与特征规则。

首个命中即返回 RuleHit；不调用 LLM、不做最终定性、不写库。
规则集来自 rules.yaml，改文件后下一次 load 即生效（热加载）。
"""

from __future__ import annotations

import re
from typing import Any

from .models import Mail, RuleHit

# 优先级编号，与需求文档表 7 一致
PRIORITY_WHITELIST = 1
PRIORITY_BLACKLIST = 2
PRIORITY_SPAM_KEYWORD = 3
PRIORITY_IMPORTANT_PATTERN = 4
PRIORITY_FEATURE = 5
PRIORITY_PROMO = 6

#: 可执行/脚本类附件扩展名：命中即判垃圾（rules.yaml 可覆盖扩展）。
DEFAULT_DANGEROUS_EXTENSIONS = (
    ".exe",
    ".bat",
    ".cmd",
    ".com",
    ".pif",
    ".scr",
    ".js",
    ".jse",
    ".vbs",
    ".vbe",
    ".wsf",
    ".wsh",
    ".ps1",
    ".msi",
    ".msp",
    ".jar",
    ".lnk",
    ".hta",
    ".iso",
    ".img",
)
#: 正文/主题中给出解压口令时，加密压缩包不按硬规则判垃圾，交由模型结合内容判断。
_ARCHIVE_PASSWORD_RE = re.compile(r"密码|口令|解压码|password|passcode", re.IGNORECASE)


def _file_extension(name: str) -> str:
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    if "." not in base:
        return ""
    ext = "." + base.rsplit(".", 1)[-1]
    return ext if 1 < len(ext) <= 12 else ""


def _normalize_extensions(entries: tuple[str, ...]) -> tuple[str, ...]:
    result: list[str] = []
    for item in entries:
        ext = _file_extension(item) if "." in item else "." + item.strip().lower().lstrip(".")
        if ext and ext not in result:
            result.append(ext)
    return tuple(result)


def _entries(rules: dict[str, Any], key: str) -> tuple[str, ...]:
    raw = rules.get(key) or []
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _match_address_or_domain(sender: str, domain: str, entries: tuple[str, ...]) -> str | None:
    """条目含 @ 按完整地址匹配，否则按域名（含子域名）匹配。"""
    for entry in entries:
        value = entry.lower().lstrip("@")
        if "@" in value:
            if sender == value:
                return entry
        elif domain == value or domain.endswith("." + value):
            return entry
    return None


class RuleEngine:
    """规则集的无状态匹配器；每次运行时由最新规则构造。"""

    def __init__(self, rules: dict[str, Any]):
        self.rules = rules or {}
        self.whitelist = _entries(self.rules, "whitelist_domains")
        self.blacklist = _entries(self.rules, "blacklist_domains")
        self.spam_keywords = _entries(self.rules, "spam_keywords")
        self.important_patterns = _entries(self.rules, "important_patterns")
        self.promo_markers = _entries(self.rules, "promo_markers")
        self.dangerous_extensions = (
            _normalize_extensions(_entries(self.rules, "dangerous_attachment_extensions"))
            or DEFAULT_DANGEROUS_EXTENSIONS
        )

    def match(self, mail: Mail) -> RuleHit | None:
        sender = (mail.sender or "").lower()
        domain = (mail.sender_domain or "").lower()
        subject = mail.subject or ""
        subject_lower = subject.lower()
        body = mail.body_snippet or ""

        # 1 发件人白名单 → 重要
        hit = _match_address_or_domain(sender, domain, self.whitelist)
        if hit:
            return RuleHit(
                rule_id="whitelist",
                label="important",
                reason=f"发件人匹配白名单：{hit}",
                priority=PRIORITY_WHITELIST,
            )

        # 2 发件人黑名单 → 垃圾
        hit = _match_address_or_domain(sender, domain, self.blacklist)
        if hit:
            return RuleHit(
                rule_id="blacklist",
                label="spam",
                reason=f"发件人匹配黑名单：{hit}",
                priority=PRIORITY_BLACKLIST,
            )

        # 3.1 危险附件（可执行/脚本）→ 垃圾：优先于“重要”主题模式，避免带病毒附件的“通知”被判重要
        for name in mail.attachments:
            ext = _file_extension(name)
            if ext and ext in self.dangerous_extensions:
                return RuleHit(
                    rule_id="feature_dangerous_attachment",
                    label="spam",
                    reason=f"附件为可执行/脚本文件：{name}",
                    priority=PRIORITY_SPAM_KEYWORD,
                )

        # 3.2 带密码压缩包且正文未说明口令 → 垃圾
        if mail.encrypted_archive and not _ARCHIVE_PASSWORD_RE.search(f"{subject}\n{body}"):
            return RuleHit(
                rule_id="feature_encrypted_archive",
                label="spam",
                reason="附件为带密码压缩包且正文未说明口令",
                priority=PRIORITY_SPAM_KEYWORD,
            )

        # 3.3 主题命中垃圾关键词 → 垃圾
        for keyword in self.spam_keywords:
            if keyword.lower() in subject_lower:
                return RuleHit(
                    rule_id="spam_keyword",
                    label="spam",
                    reason=f"主题命中垃圾关键词：{keyword}",
                    priority=PRIORITY_SPAM_KEYWORD,
                )

        # 4 主题命中重要模式（正则）→ 重要
        for pattern in self.important_patterns:
            try:
                if re.search(pattern, subject, re.IGNORECASE):
                    return RuleHit(
                        rule_id="important_pattern",
                        label="important",
                        reason=f"主题命中重要模式：{pattern}",
                        priority=PRIORITY_IMPORTANT_PATTERN,
                    )
            except re.error:
                continue  # 非法正则跳过，不影响其余规则

        # 5 特征规则 → 垃圾
        if not subject.strip() and not (mail.sender_name or "").strip():
            return RuleHit(
                rule_id="feature_no_subject",
                label="spam",
                reason="无主题且无发件人显示名",
                priority=PRIORITY_FEATURE,
            )
        if mail.has_attachment and not body.strip():
            return RuleHit(
                rule_id="feature_image_only",
                label="spam",
                reason="纯图片/附件正文且无文本摘要",
                priority=PRIORITY_FEATURE,
            )
        if body.count("\ufffd") >= 3:
            return RuleHit(
                rule_id="feature_bad_encoding",
                label="spam",
                reason="正文存在无法解码的异常编码字符",
                priority=PRIORITY_FEATURE,
            )

        # 6 推广特征 → 推广
        haystack = f"{subject}\n{body}".lower()
        for marker in self.promo_markers:
            if marker.lower() in haystack:
                return RuleHit(
                    rule_id="promo_marker",
                    label="promo",
                    reason=f"命中推广特征：{marker}",
                    priority=PRIORITY_PROMO,
                )

        return None


def match(mail: Mail, rules: dict[str, Any]) -> RuleHit | None:
    """接口草案 M4.match：按优先级匹配，全部未命中返回 None。"""
    return RuleEngine(rules).match(mail)
