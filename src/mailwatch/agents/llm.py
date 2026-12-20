"""智能体通用 LLM 客户端：OpenAI 兼容接口（复用百炼配置），要求 JSON 输出。

与分类器共用 config.yaml 的 llm 段与 LLM_API_KEY；独立封装便于智能体设置
更长的超时时间，并在遇到鉴权/额度等致命错误时快速失败，避免批量任务空转。
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from ..config import ConfigSnapshot

_LOG = logging.getLogger("mailwatch.agents.llm")

#: transport(url, payload, api_key, timeout) -> 响应 dict；默认走 urllib。
Transport = Callable[[str, dict[str, Any], str, int], dict[str, Any]]

#: 这些 HTTP 状态说明继续重试无意义：鉴权失败、额度耗尽、请求非法、被限流。
_FATAL_STATUS = frozenset({400, 401, 402, 403, 404, 429})


class AgentLLMError(RuntimeError):
    """智能体模型调用失败；fatal=True 表示重试无意义（如 Key 无效、额度耗尽）。"""

    def __init__(self, message: str, *, fatal: bool = False):
        super().__init__(message)
        self.fatal = fatal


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


def _strip_code_fence(text: str) -> str:
    """去掉模型偶尔包裹的 Markdown 代码块围栏。"""
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def loads_json_content(content: str) -> Any:
    """解析模型返回的 JSON 文本；兼容代码块围栏与前后多余文字。"""
    text = _strip_code_fence(content or "")
    if not text:
        raise AgentLLMError("模型返回内容为空")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = text.find(opener), text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    raise AgentLLMError("模型输出不是合法 JSON")


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read(300)
        detail = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    except Exception:  # noqa: BLE001 - 读取错误响应失败不影响主流程
        detail = ""
    detail = " ".join(detail.split())
    return f"HTTP {exc.code}" + (f"：{detail[:160]}" if detail else "")


class AgentLLM:
    """智能体模型调用器：统计调用次数与 token，失败按配置重试。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout: int = 60,
        retry_times: int = 1,
        backoff_base: float = 0.5,
        enable_thinking: bool | None = None,
        transport: Transport | None = None,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = max(1, int(timeout))
        self.retry_times = max(0, int(retry_times))
        self.backoff_base = backoff_base
        self.enable_thinking = enable_thinking
        self._transport = transport or _http_post
        self.calls = 0
        self.tokens = 0

    @classmethod
    def from_snapshot(
        cls,
        snapshot: ConfigSnapshot,
        *,
        transport: Transport | None = None,
    ) -> "AgentLLM | None":
        """按配置构造客户端；未配置 LLM_API_KEY 时返回 None。"""
        api_key = snapshot.secrets.get("llm_api_key", "")
        if not api_key:
            return None
        llm = snapshot.config.get("llm", {})
        agents = snapshot.config.get("agents") or {}
        return cls(
            base_url=str(llm.get("base_url", "")),
            api_key=api_key,
            model=str(llm.get("model", "")),
            timeout=int(agents.get("timeout_seconds", 60)),
            retry_times=int(agents.get("retry_times", 1)),
            backoff_base=float(agents.get("backoff_base", 0.5)),
            enable_thinking=llm.get("enable_thinking"),
            transport=transport,
        )

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    def chat_json(self, messages: list[dict[str, str]]) -> Any:
        """发起一次要求 JSON 输出的对话，返回解析后的 JSON 对象/数组。"""
        if not self.base_url or not self.model:
            raise AgentLLMError("LLM base_url 或 model 未配置", fatal=True)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
        }
        if self.enable_thinking is not None:
            payload["enable_thinking"] = self.enable_thinking

        last_error: AgentLLMError | None = None
        for attempt in range(self.retry_times + 1):
            started = time.perf_counter()
            self.calls += 1
            try:
                response = self._transport(self.endpoint, payload, self.api_key, self.timeout)
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                if not isinstance(response, dict):
                    raise AgentLLMError("模型响应不是 JSON 对象")
                usage = response.get("usage")
                if isinstance(usage, dict):
                    self.tokens += int(usage.get("total_tokens") or 0)
                choices = response.get("choices")
                if not choices or not isinstance(choices, list):
                    raise AgentLLMError("模型响应缺少 choices")
                content = (choices[0] or {}).get("message", {}).get("content")
                if not isinstance(content, str):
                    raise AgentLLMError("模型响应缺少 message.content")
                result = loads_json_content(content)
                _LOG.info(
                    "智能体模型调用完成",
                    extra={
                        "fields": {
                            "model": self.model,
                            "elapsed_ms": elapsed_ms,
                            "tokens": self.tokens,
                        }
                    },
                )
                return result
            except AgentLLMError as exc:
                last_error = exc
            except urllib.error.HTTPError as exc:
                detail = _http_error_detail(exc)
                fatal = exc.code in _FATAL_STATUS
                last_error = AgentLLMError(f"模型请求失败（{detail}）", fatal=fatal)
            except Exception as exc:  # noqa: BLE001 - 网络/超时/解析统一收敛为重试
                last_error = AgentLLMError(f"模型调用失败：{type(exc).__name__}: {exc}")
            if last_error is not None and not last_error.fatal and attempt < self.retry_times:
                time.sleep(self.backoff_base * (2**attempt))
                continue
            break
        assert last_error is not None
        message = str(last_error)
        if len(message) > 200:
            message = message[:199] + "…"
        raise AgentLLMError(message, fatal=last_error.fatal)
