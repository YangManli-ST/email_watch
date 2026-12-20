"""M5 LLM 分类器 + M6 判定编排。

M5：用 urllib 批量调用 OpenAI 兼容接口（阿里云百炼），要求结构化 JSON 输出，
    返回后做三重校验（JSON 可解析、字段齐全、标签合法）；批次失败降级为逐封重试，
    仍失败则标记待复核，不写入错误标签；同一内容按哈希缓存不重复调用。
M6：白名单 → 黑名单 → 规则 → 历史先验 → 大模型 → 置信度阈值，产出最终判定；
    不写库，由 M13 在事务内统一提交。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import urllib.request
from dataclasses import replace
from typing import Any, Callable, Protocol, runtime_checkable

from .models import LABELS, UNKNOWN_LABEL, ConfigSnapshot, Mail, Verdict
from .rules import RuleEngine

_LOG = logging.getLogger("mailwatch.classifier")

#: 历史先验命中时的置信度（非硬规则，低于规则命中的 1.0）。
PRIOR_CONFIDENCE = 0.8

#: 判定来源枚举（落地到 emails.source）。
SOURCE_RULE = "rule"
SOURCE_LLM = "llm"
SOURCE_MANUAL = "manual"

_PHONE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_ID_CARD = re.compile(r"(?<![0-9A-Za-z])(\d{6})\d{8}(\d{3}[\dXx])(?![0-9A-Za-z])")
_BANK_CARD = re.compile(r"(?<!\d)(\d{4})\d{8,11}(\d{4})(?!\d)")

_SYSTEM_PROMPT = (
    "你是邮件分类器。必须依据发件人、标题、正文实际内容以及附件、邮件认证信息判断邮件性质，不臆测；"
    "不得仅凭标题或正文中出现“重要”“紧急”“重要信息”“通知”“发票”“合同”等字样定性。"
    "四类定义："
    "spam（垃圾）——未经许可的群发推销或供货合作（尤其来自陌生个人免费邮箱、无既有业务关系）、"
    "诈骗/钓鱼/博彩/刷单/代开发票/虚假中奖、可疑招聘、含可执行或脚本附件或带密码压缩包、"
    "来源陌生的“发票/合同/账单”附件、发件身份与内容明显不符；"
    "promo（推广）——合法商业营销、电商促销、品牌活动、订阅内容推送、产品推广，通常可退订；"
    "notice（通知）——系统/机构/个人的常规告知、回执、提醒、确认、问候、测试信息、无实质事项的简短留言，"
    "无需本人立即处理且漏看一般无损失；"
    "important（重要）——包含具体且需本人关注或行动的事项（面试/录用/入职/合同签署/账单支付/"
    "账号安全与验证码/审批/截止日期等），漏看会造成实际损失。"
    "判断要点："
    "1) 必须通读全文再定性：正文仅有“重要信息：xxx”、测试、问候等空泛内容，没有具体事项、时间或行动要求的，"
    "即使出现“重要”字样也判 notice，不得判 important；"
    "2) 私人邮件按实际内容判断：有具体待办事项且漏看有损失→important；普通闲聊/无实质信息→notice；推销或诈骗→spam；"
    "3) 附件：.exe/.bat/.cmd/.js/.vbs/.scr/.ps1/.msi/.jar/.lnk/.hta 等可执行或脚本文件判 spam；"
    "带密码压缩包、自称发票/合同/账单的陌生压缩包倾向 spam；正常文档/图片按内容判断；"
    "4) 邮件认证与发件身份：输入的“邮件认证”中 SPF/DKIM/DMARC 为 fail/softfail，或为 none 且内容涉及账户验证、"
    "付款、发票、附件时高度可疑；发件域名与自称机构不符、使用个人免费邮箱群发商务合作或招聘也倾向 spam；"
    "5) 行为特征：称呼笼统（如“您好”“贵公司”）明显群发、同一内容大量发送、同发件人曾判垃圾，均倾向 spam。"
    "只输出 JSON，不要输出任何解释或多余文字。"
)

#: transport(url, payload, api_key, timeout) -> 解码后的响应 dict；默认走 urllib。
Transport = Callable[[str, dict[str, Any], str, int], dict[str, Any]]


def mask_sensitive(text: str) -> str:
    """对手机号、身份证号、银行卡号做掩码后再送入 LLM。"""
    if not text:
        return ""
    text = _ID_CARD.sub(r"\1********\2", text)
    text = _PHONE.sub(r"\1****\2", text)
    text = _BANK_CARD.sub(r"\1***********\2", text)
    return text


def _content_hash(mail: Mail) -> str:
    basis = "\x1f".join((mail.sender or "", mail.subject or "", mail.body_snippet or ""))
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _attachment_summary(mail: Mail) -> str:
    names = [str(name).strip() for name in mail.attachments if str(name).strip()]
    if not names:
        return ""
    shown = "、".join(name[:80] for name in names[:5])
    if len(names) > 5:
        shown += f" 等 {len(names)} 个"
    return shown


def _mail_block(index: int, mail: Mail, body_max_chars: int) -> str:
    lines = [f"[{index}] 发件人: {mail.sender}", f"标题: {mail.subject}"]
    attachments = _attachment_summary(mail)
    if attachments:
        lines.append(f"附件: {attachments}")
    if mail.encrypted_archive:
        lines.append("附件加密: 带密码压缩包")
    if mail.auth_result:
        lines.append(f"邮件认证: {mail.auth_result}")
    snippet = mask_sensitive((mail.body_snippet or "")[:body_max_chars])
    lines.append(f"摘要: {snippet}")
    return "\n".join(lines)


def _build_messages(mails: list[Mail], body_max_chars: int) -> list[dict[str, str]]:
    blocks = [
        _mail_block(index, mail, body_max_chars)
        for index, mail in enumerate(mails, start=1)
    ]
    user = (
        f"请对以下 {len(mails)} 封邮件进行分类，严格输出 JSON，结构为 "
        '{"results":[{"id":"1","label":"spam|promo|notice|important",'
        '"confidence":0.0,"reason":"不超过30字"}]}。'
        "id 使用邮件序号，confidence 取 0 到 1，只输出 JSON。\n\n" + "\n\n".join(blocks)
    )
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def _http_post(url: str, payload: dict[str, Any], api_key: str, timeout: int) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class LLMClient:
    """M5：批量分类客户端，负责请求构造、校验、缓存、降级与调用统计。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout: int = 30,
        batch_size: int = 5,
        body_max_chars: int = 1500,
        retry_times: int = 1,
        backoff_base: float = 0.5,
        enable_thinking: bool | None = None,
        transport: Transport | None = None,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key
        self.model = model
        self.enable_thinking = enable_thinking
        self.timeout = timeout
        self.batch_size = max(1, int(batch_size))
        self.body_max_chars = max(1, int(body_max_chars))
        self.retry_times = max(0, int(retry_times))
        self.backoff_base = backoff_base
        self._transport = transport or _http_post
        self._cache: dict[str, Verdict] = {}

        # 调用统计，供 M13 写入运行记录与日志
        self.calls = 0
        self.tokens = 0
        self.cache_hits = 0

    @classmethod
    def from_config(
        cls,
        config: dict[str, Any],
        api_key: str,
        *,
        transport: Transport | None = None,
    ) -> "LLMClient":
        llm = config.get("llm", {})
        classify = config.get("classify", {})
        return cls(
            base_url=str(llm.get("base_url", "")),
            api_key=api_key,
            model=str(llm.get("model", "")),
            timeout=int(classify.get("timeout_seconds", 30)),
            batch_size=int(classify.get("batch_size", 5)),
            body_max_chars=int(classify.get("body_max_chars", 1500)),
            enable_thinking=llm.get("enable_thinking"),
            transport=transport,
        )

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    def classify(self, mails: list[Mail]) -> list[Verdict]:
        """按顺序返回与输入等长的判定；命中缓存的不再发请求。"""
        if not mails:
            return []

        results: list[Verdict | None] = [None] * len(mails)
        pending: list[int] = []
        for index, mail in enumerate(mails):
            cached = self._cache.get(_content_hash(mail))
            if cached is not None:
                self.cache_hits += 1
                results[index] = replace(cached, mail=mail)
            else:
                pending.append(index)

        for start in range(0, len(pending), self.batch_size):
            chunk = pending[start : start + self.batch_size]
            chunk_mails = [mails[i] for i in chunk]
            verdicts = self._classify_chunk(chunk_mails)
            for i, verdict, mail in zip(chunk, verdicts, chunk_mails):
                results[i] = verdict
                if verdict.label != UNKNOWN_LABEL:
                    self._cache[_content_hash(mail)] = replace(verdict, mail=None)

        return [v for v in results if v is not None]

    def _classify_chunk(self, mails: list[Mail]) -> list[Verdict]:
        try:
            payload = self._request(mails)
            return _validate_results(payload, mails)
        except Exception as exc:  # noqa: BLE001 - 批次失败降级逐封重试
            _LOG.warning("批次分类失败，降级逐封重试：%s: %s", type(exc).__name__, exc)
        return [self._classify_single(mail) for mail in mails]

    def _classify_single(self, mail: Mail) -> Verdict:
        try:
            payload = self._request([mail])
            return _validate_results(payload, [mail])[0]
        except Exception as exc:  # noqa: BLE001 - 失败标记待复核，不写错误标签
            _LOG.warning("逐封重试仍失败，转待复核：%s: %s", type(exc).__name__, exc)
            return Verdict(
                label=UNKNOWN_LABEL,
                confidence=0.0,
                source=SOURCE_LLM,
                reason=f"LLM 分类失败：{type(exc).__name__}",
                needs_review=True,
                mail=mail,
            )

    def _request(self, mails: list[Mail]) -> dict[str, Any]:
        if not self.base_url or not self.model:
            raise ValueError("LLM base_url 或 model 未配置")
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": _build_messages(mails, self.body_max_chars),
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
        }
        if self.enable_thinking is not None:
            payload["enable_thinking"] = self.enable_thinking
        last_exc: Exception | None = None
        for attempt in range(self.retry_times + 1):
            started = time.perf_counter()
            self.calls += 1
            try:
                response = self._transport(self.endpoint, payload, self.api_key, self.timeout)
                elapsed = time.perf_counter() - started
                usage = response.get("usage") if isinstance(response, dict) else None
                if isinstance(usage, dict):
                    self.tokens += int(usage.get("total_tokens") or 0)
                _LOG.info(
                    "LLM 调用完成",
                    extra={"fields": {"mails": len(mails), "elapsed_ms": int(elapsed * 1000), "tokens": self.tokens}},
                )
                choices = response.get("choices") if isinstance(response, dict) else None
                if not choices:
                    raise ValueError("响应缺少 choices")
                content = choices[0].get("message", {}).get("content")
                if not isinstance(content, str):
                    raise ValueError("响应缺少 message.content")
                return json.loads(content)
            except Exception as exc:  # noqa: BLE001 - 网络/解析异常统一重试
                last_exc = exc
                if attempt < self.retry_times:
                    time.sleep(self.backoff_base * (2**attempt))
        assert last_exc is not None
        raise last_exc


def _validate_results(payload: Any, mails: list[Mail]) -> list[Verdict]:
    """校验结构化输出：JSON 可解析、字段齐全、标签合法。"""
    if isinstance(payload, list):
        # 部分模型在 json_object 模式下仍返回顶层数组，等价按 results 处理
        items = payload
    elif isinstance(payload, dict):
        items = payload.get("results")
    else:
        raise ValueError("LLM 输出不是 JSON 对象或数组")
    if not isinstance(items, list):
        raise ValueError("LLM 输出缺少 results 列表")
    if len(items) != len(mails):
        raise ValueError(f"结果数量不符：期望 {len(mails)}，实际 {len(items)}")

    normalized: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("results 元素不是对象")
        normalized.append(item)

    has_ids = all(str(item.get("id", "")).strip() for item in normalized)
    if has_ids:
        by_id: dict[str, dict[str, Any]] = {}
        for item in normalized:
            by_id[str(item["id"]).strip()] = item
        positioned: list[dict[str, Any] | None] = [
            by_id.get(str(position)) for position in range(1, len(mails) + 1)
        ]
    else:
        positioned = list(normalized)
    if any(item is None for item in positioned):
        raise ValueError("结果编号与邮件序号不匹配")

    verdicts: list[Verdict] = []
    for mail, item in zip(mails, positioned):
        assert item is not None
        label = str(item.get("label", "")).strip().lower()
        if label not in LABELS:
            raise ValueError(f"标签取值非法：{label!r}")
        confidence = item.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise ValueError(f"置信度非法：{confidence!r}")
        confidence = float(confidence)
        if not 0.0 <= confidence <= 1.0:
            raise ValueError(f"置信度超出 0-1：{confidence}")
        reason = str(item.get("reason", "")).strip()[:60]
        verdicts.append(
            Verdict(
                label=label,
                confidence=confidence,
                source=SOURCE_LLM,
                reason=reason,
                mail=mail,
            )
        )
    return verdicts


def classify(
    mails: list[Mail],
    *,
    config: dict[str, Any],
    api_key: str,
    transport: Transport | None = None,
) -> list[Verdict]:
    """M5 接口草案 classify(mails)：按配置构造客户端并批量分类。"""
    client = LLMClient.from_config(config, api_key, transport=transport)
    return client.classify(mails)


@runtime_checkable
class Classifier(Protocol):
    """分类器接口：新增供应商只需实现 classify() 并暴露 calls/tokens 计数。"""

    calls: int
    tokens: int

    def classify(self, mails: list[Mail]) -> list[Verdict]: ...


#: provider 名 -> 由配置快照构造分类器（无凭证时返回 None，由调用方转待复核）。
ClassifierFactory = Callable[[ConfigSnapshot], Classifier | None]

_REGISTRY: dict[str, ClassifierFactory] = {}


def register_classifier(name: str, factory: ClassifierFactory) -> None:
    """注册分类器实现；同名覆盖，便于测试或替换供应商。"""
    key = name.strip().lower()
    if not key:
        raise ValueError("分类器名称不能为空")
    _REGISTRY[key] = factory


def available_classifiers() -> tuple[str, ...]:
    """已注册的分类器 provider 名称。"""
    return tuple(sorted(_REGISTRY))


def _build_openai_compatible(snapshot: ConfigSnapshot) -> Classifier | None:
    api_key = snapshot.secrets.get("llm_api_key", "")
    if not api_key:
        return None
    return LLMClient.from_config(snapshot.config, api_key)


def create_classifier(snapshot: ConfigSnapshot) -> Classifier | None:
    """按 config.yaml.llm.provider 构造分类器；未注册的 provider 报错。"""
    provider = str(snapshot.config.get("llm", {}).get("provider", "qwen")).strip().lower()
    factory = _REGISTRY.get(provider)
    if factory is None:
        raise ValueError(
            f"未知的分类器 provider：{provider}（已注册：{'、'.join(available_classifiers()) or '无'}）"
        )
    return factory(snapshot)


# 内置 provider：通义千问（百炼）与任何 OpenAI 兼容端点共用同一实现
register_classifier("qwen", _build_openai_compatible)
register_classifier("openai", _build_openai_compatible)


def _lookup_prior(mail: Mail, priors: dict[str, str]) -> str | None:
    sender = (mail.sender or "").lower()
    domain = (mail.sender_domain or "").lower()
    if sender and sender in priors:
        return priors[sender]
    if domain and domain in priors:
        return priors[domain]
    return None


def judge(
    mails: list[Mail],
    priors: dict[str, str] | None = None,
    rules: dict[str, Any] | None = None,
    *,
    llm: LLMClient | None = None,
) -> list[Verdict]:
    """M6：单封判定的唯一入口。

    顺序固定：白名单/黑名单/规则（M4 内短路）→ 历史先验 → 大模型 → 置信度阈值。
    阈值不达标的转待复核（保留候选标签与理由，不直接定性）。
    """
    if rules is None:
        raise ValueError("judge() 需要 rules 参数（规则集来自 rules.yaml）")

    engine = RuleEngine(rules)
    threshold = float(rules.get("confidence_threshold", 0.7))
    prior_map = {str(k).lower(): str(v) for k, v in (priors or {}).items() if str(v)}
    verdicts: list[Verdict | None] = [None] * len(mails)
    awaiting_llm: list[int] = []

    for index, mail in enumerate(mails):
        hit = engine.match(mail)
        if hit is not None:
            verdicts[index] = Verdict(
                label=hit.label,
                confidence=1.0,
                source=SOURCE_RULE,
                reason=f"[{hit.rule_id}] {hit.reason}",
                mail=mail,
            )
            continue

        prior = _lookup_prior(mail, prior_map)
        if prior is not None:
            verdicts[index] = Verdict(
                label=prior,
                confidence=PRIOR_CONFIDENCE,
                source=SOURCE_RULE,
                reason=f"[prior] 同发件人历史判定先验：{prior}",
                mail=mail,
            )
            continue

        awaiting_llm.append(index)

    if awaiting_llm:
        llm_mails = [mails[i] for i in awaiting_llm]
        if llm is None:
            llm_verdicts = [
                Verdict(
                    label=UNKNOWN_LABEL,
                    confidence=0.0,
                    source=SOURCE_LLM,
                    reason="LLM 客户端未配置或未启用",
                    needs_review=True,
                    mail=mail,
                )
                for mail in llm_mails
            ]
        else:
            llm_verdicts = llm.classify(llm_mails)

        for i, verdict in zip(awaiting_llm, llm_verdicts):
            mail = mails[i]
            if (
                verdict.label == UNKNOWN_LABEL
                or verdict.needs_review
                or verdict.confidence < threshold
            ):
                verdicts[i] = Verdict(
                    label=verdict.label,
                    confidence=verdict.confidence,
                    source=SOURCE_LLM,
                    reason=verdict.reason or "置信度低于阈值",
                    needs_review=True,
                    mail=mail,
                )
            else:
                verdicts[i] = replace(verdict, mail=mail)

    return [v for v in verdicts if v is not None]
