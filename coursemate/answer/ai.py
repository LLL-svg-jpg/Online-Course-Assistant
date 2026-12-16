"""AI 作答。

两个 provider：
- AnthropicProvider    走官方 anthropic SDK，用结构化输出强制 JSON，不做字符串解析
- OpenAICompatProvider 走 httpx，覆盖 DeepSeek 等 OpenAI 兼容端点

为什么必须用结构化输出：让模型自由输出再用正则抠答案，是这类脚本最常见的失败点——
一句"根据题意，答案应该是 B"就能让解析逻辑全线崩溃。
"""
from __future__ import annotations

import asyncio
import json

from ..logger import Logger
from .base import AnswerProvider, AnswerResult, Question, normalize
from .usage import current_usage

logger = Logger()

# 结构化输出契约。option_texts 是防错位的第二保险：
# 平台打乱选项顺序时，按字母填答案会填错，此时用文本回退匹配。
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "option_keys": {
            "type": "array",
            "items": {"type": "string"},
            "description": "选中的选项字母。非选择题填空数组。",
        },
        "option_texts": {
            "type": "array",
            "items": {"type": "string"},
            "description": "选中选项的完整原文，必须与题目给出的选项文本逐字一致。",
        },
        "text": {
            "type": "string",
            "description": "填空题或简答题的答案正文。选择题填空字符串。",
        },
        "confidence": {
            "type": "number",
            "description": "0 到 1 之间的置信度。不确定时如实给低值，不要虚高。",
        },
        "reasoning": {"type": "string", "description": "一句话作答依据，40 字以内。"},
    },
    "required": ["option_keys", "option_texts", "text", "confidence", "reasoning"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """你是一名协助完成网络课程随堂练习的助教。用户会给你一道课程内的题目，请给出你判断的正确答案。

要求：
1. 选择题必须从给定选项中选择，option_keys 填字母，option_texts 填对应选项的完整原文。
2. 判断题的选项通常是"正确/错误"或"对/错"，同样按选项作答。
3. 多选题要选全，不要因为不确定就少选。
4. 填空题、简答题把答案写进 text 字段，简明扼要。
5. confidence 要诚实反映把握程度。题目信息不足时给低值，不要为了显得可靠而虚报。
"""


def _render(question: Question) -> str:
    lines = [f"题型：{question.qtype}", f"题目：{question.stem.strip()}"]
    if question.blank_count > 1:
        lines.append(f"共{question.blank_count}空，请在 text 中按顺序返回 JSON 字符串数组。")
    if question.options:
        lines.append("选项：")
        lines.extend(f"  {opt.key}. {opt.text}" for opt in question.options)
    if question.feedback:
        lines.append("网站作答反馈（请据此重新判断，不能重复已判错的选项组合）：\n" + question.feedback)
    return "\n".join(lines)


def _image_parts(question: Question) -> tuple[str, str] | None:
    """拆出 data URL，供不同服务商各自组装图片消息。"""
    if not question.image_data_url or "," not in question.image_data_url:
        return None
    header, data = question.image_data_url.split(",", 1)
    media_type = header.split(";", 1)[0].removeprefix("data:") or "image/png"
    return media_type, data


def _to_result(payload: dict, source: str) -> AnswerResult:
    if not isinstance(payload, dict) or any(
        not isinstance(payload.get(key) or [], (list, str)) for key in ("option_keys", "option_texts")
    ):
        logger.warn("AI 未返回有效的答案对象，本题留空。")
        return AnswerResult()
    try:
        confidence = float(payload.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    keys = [str(k).strip().upper() for k in payload.get("option_keys") or [] if str(k).strip()]
    raw_texts = payload.get("option_texts") or []
    if isinstance(raw_texts, str):
        raw_texts = [raw_texts]
    texts = [str(t).strip() for t in raw_texts if str(t).strip()]
    return AnswerResult(
        option_keys=keys,
        option_texts=texts,
        text=(json.dumps(payload["text"], ensure_ascii=False) if isinstance(payload.get("text"), list)
              else str(payload.get("text", "") or "").strip()),
        confidence=min(max(confidence, 0.0), 1.0),
        reasoning=str(payload.get("reasoning", "") or "").strip(),
        source=source,
    )


def _timed_out(usage) -> AnswerResult:
    if usage:
        usage.timeouts += 1
    logger.warn("AI 单题请求超时，本题留空。")
    return AnswerResult()


def _same_answer(question, first, second):
    if question.options:
        left = _match_option(first, question)
        right = _match_option(second, question)
        return bool(left) and set(left) == set(right)
    return bool(first.text) and normalize(first.text, case_sensitive=True) == normalize(second.text, case_sensitive=True)


class _AIProvider(AnswerProvider):
    review_low_confidence = False

    async def solve(self, question: Question) -> AnswerResult:
        if not self.review_low_confidence or question.context.startswith('course_'):
            return await self._request(question)
        try:
            # 一个题目共用一个超时预算，独立复核不带第一次答案。
            async with asyncio.timeout(self.timeout):
                first = await self._request(question)
                if first.empty or first.confidence >= .70:
                    return first
                logger.info(f"AI 初次置信度 {first.confidence:.0%}，正在独立复核。")
                second = await self._request(question, "请独立解题，重新核对题意和每个选项。")
                if second.empty:
                    logger.info("独立复核没有返回答案，保留首次结果。")
                    return first
                if _same_answer(question, first, second):
                    logger.info("两次答案一致，复核结束。")
                    return first
                logger.info("两次答案不一致，正在综合判断。")
                candidates = [dict(option_keys=r.option_keys, option_texts=r.option_texts,
                                   text=r.text, reasoning=r.reasoning) for r in (first, second)]
                return await self._request(
                    question, "以下是两份待核对的候选答案，仅作参考。请结合原题和两份依据重新判断，"
                              "返回最终答案。\n" + json.dumps(candidates, ensure_ascii=False))
        except TimeoutError:
            return _timed_out(current_usage.get())


class AnthropicProvider(_AIProvider):
    name = "anthropic"

    def __init__(self, api_key: str, model: str, timeout: float,
                 effort: str = "high", proxy: str = ""):
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(
                "缺少 anthropic 依赖，请先执行 pip install -r requirements.txt"
            ) from exc
        self._anthropic = anthropic
        if proxy:
            # anthropic SDK 底层是 httpx，认这两个环境变量。
            # 直接改环境变量而不是塞 http_client，是为了避开
            # SDK 在不同版本间对自定义客户端的差异。
            import os

            os.environ["HTTPS_PROXY"] = proxy
            os.environ["HTTP_PROXY"] = proxy
        self._client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout)
        self.timeout = timeout
        self.model = model
        self.effort = effort

    async def _request(self, question: Question, instruction="") -> AnswerResult:
        a = self._anthropic
        prompt = _render(question)
        if instruction:
            prompt += "\n\n" + instruction
        content: list[dict] = [{"type": "text", "text": prompt}]
        image = _image_parts(question)
        if image:
            media_type, data = image
            content.insert(0, {
                "type": "image",
                "source": {"type": "base64", "media_type": media_type, "data": data},
            })
        usage = current_usage.get()
        if usage:
            usage.requests += 1
        try:
            async with asyncio.timeout(self.timeout):
                response = await self._client.messages.create(
                    model=self.model,
                    max_tokens=16000,
                    system=SYSTEM_PROMPT,
                    messages=[{"role": "user", "content": content}],
                    output_config={
                        "effort": self.effort,
                        "format": {"type": "json_schema", "schema": ANSWER_SCHEMA},
                    },
                )
        except a.BadRequestError as exc:
            logger.error(f"AI 请求被拒绝（可能是模型名或参数不对）：{Logger.summarize(exc)}")
            return AnswerResult()
        except a.AuthenticationError:
            logger.error("AI API Key 无效，请检查 config.toml 的 answer.api_key。")
            return AnswerResult()
        except a.RateLimitError as exc:
            logger.warn(f"AI 触发限流，本题跳过：{Logger.summarize(exc)}")
            return AnswerResult()
        except a.APIStatusError as exc:
            logger.error(f"AI 服务返回错误 {exc.status_code}：{Logger.summarize(exc)}")
            return AnswerResult()
        except (TimeoutError, a.APIConnectionError) as exc:
            if isinstance(exc, (TimeoutError, a.APITimeoutError)):
                return _timed_out(usage)
            logger.error(f"AI 网络连接失败：{Logger.summarize(exc)}")
            return AnswerResult()

        if usage and getattr(response, "usage", None):
            counters = response.usage
            usage.add_tokens(sum(getattr(counters, field, 0) or 0 for field in
                                 ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")))
        # 安全分类器可能拒答，此时 content 里没有可用 JSON
        if response.stop_reason == "refusal":
            logger.warn("AI 拒绝作答本题，已跳过。")
            return AnswerResult()

        text = next((b.text for b in response.content if b.type == "text"), "")
        if not text:
            return AnswerResult()
        try:
            return _to_result(json.loads(text), "ai")
        except json.JSONDecodeError as exc:
            logger.warn(f"AI 返回内容不是合法 JSON：{Logger.summarize(exc)}")
            return AnswerResult()

    async def aclose(self) -> None:
        await self._client.close()


class OpenAICompatProvider(_AIProvider):
    """DeepSeek 等 OpenAI 兼容端点。走原始 HTTP，不引入第二个 SDK。"""

    name = "openai_compatible"

    def __init__(self, api_key: str, model: str, base_url: str,
                 timeout: float, proxy: str = ""):
        import httpx

        kwargs = {
            "base_url": base_url.rstrip("/"),
            "timeout": timeout,
            "headers": {"Authorization": f"Bearer {api_key}"},
        }
        if proxy:
            kwargs["proxy"] = proxy
        self._client = httpx.AsyncClient(**kwargs)
        self.timeout = timeout
        self.model = model

    async def _request(self, question: Question, instruction="") -> AnswerResult:
        import httpx

        hint = "\n\n请只输出 JSON，字段为 option_keys, option_texts, text, confidence, reasoning。"
        prompt = _render(question)
        if instruction:
            prompt += "\n\n" + instruction
        prompt += hint
        user_content: str | list[dict] = prompt
        if question.image_data_url:
            user_content = [
                {"type": "text", "text": (
                    "请以图片里实际渲染的题目和选项为准；页面文字可能被防复制字体打乱。\n\n"
                    + prompt
                )},
                {"type": "image_url", "image_url": {"url": question.image_data_url}},
            ]
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
        }
        usage = current_usage.get()
        if usage:
            usage.requests += 1
        try:
            async with asyncio.timeout(self.timeout):
                resp = await self._client.post("/chat/completions", json=body)
            resp.raise_for_status()
            data = resp.json()
            if usage and isinstance(data, dict) and isinstance(data.get("usage"), dict):
                usage.add_tokens(data["usage"].get("total_tokens"))
            content = data["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                logger.warn("AI 返回内容为空或格式异常，本题留空。")
                return AnswerResult()
            return _to_result(json.loads(content), "ai")
        except httpx.HTTPStatusError as exc:
            logger.error(f"AI 服务返回 {exc.response.status_code}：{exc.response.text[:120]}")
        except (TimeoutError, httpx.RequestError) as exc:
            if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                return _timed_out(usage)
            logger.error(f"AI 网络请求失败：{Logger.summarize(exc)}")
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            logger.warn(f"AI 返回结构异常：{Logger.summarize(exc)}")
        return AnswerResult()

    async def aclose(self) -> None:
        await self._client.aclose()


def build_provider(config) -> AnswerProvider | None:
    """按配置构造 provider。

    返回 None 不是失败——开启试错答题后 AI 只是"让第一次尝试更可能命中"的加速器，
    没有它照样能靠逐个尝试把题答对，只是要多点几次。
    所以这里任何一种缺失都只警告、不抛异常。
    """
    if not config.answer_enabled:
        return None
    if not config.api_key:
        logger.warn("未配置 AI API Key，无法调用 AI。独立测试只使用题库参考或保留已有答案；"
                    "视频弹题是否试错由答错重试设置控制。")
        return None

    # anthropic 之外的服务商（DeepSeek / 通义 / 智谱 / Kimi 等）都是 OpenAI 兼容协议
    try:
        proxy = getattr(config, "proxy", "")
        if config.answer_provider == "anthropic":
            provider = AnthropicProvider(config.api_key, config.model, config.answer_timeout, proxy=proxy)
        elif not config.base_url:
            logger.warn(
                f"服务商 {config.answer_provider} 未填接口地址，无法调用 AI，"
                "将改为逐个尝试作答。"
            )
            return None
        else:
            provider = OpenAICompatProvider(config.api_key, config.model, config.base_url,
                                            config.answer_timeout, proxy=proxy)
        provider.review_low_confidence = config.review_low_confidence
        return provider
    except (ImportError, RuntimeError) as exc:
        logger.warn(f"AI 组件不可用（{Logger.summarize(exc)}），将改为逐个尝试作答。")
        return None


def match_option(result: AnswerResult, question: Question) -> list[str]:
    """完整匹配答案；不能用丢失选项后的残缺答案作答。"""
    matched = _match_option(result, question)
    if not matched and not result.empty and (usage := current_usage.get()):
        usage.unmatched += 1
    return matched


def _match_option(result: AnswerResult, question: Question) -> list[str]:
    valid = {opt.key.upper(): opt for opt in question.options}
    keys = [k.strip().upper() for k in result.option_keys]
    if question.qtype == "multiple" and len(set(keys)) != len(keys):
        logger.warn("多选答案包含重复选项，留空供人工核对。")
        return []
    keys = list(dict.fromkeys(keys))
    if any(k not in valid for k in keys) or question.qtype != "multiple" and len(keys) != 1:
        keys = []
    matched = _match_option_texts(result.option_texts, question)
    if question.qtype == "multiple":
        if (len(matched) != len(result.option_texts)
                or result.option_keys and result.option_texts and len(result.option_keys) != len(matched)):
            logger.warn("多选答案不完整，留空供人工核对。")
            return []
    if keys and matched and set(keys) != set(matched):
        logger.warn("AI 答案字母与选项文字不一致，未采纳本次答案。")
        return []
    chosen = keys or matched
    if question.qtype != "multiple" and len(chosen) != 1:
        return []
    if not keys and matched:
        logger.debug(f"选项字母未命中，按文字唯一匹配到 {matched}")
    return chosen


def _match_option_texts(texts: list[str], question: Question) -> list[str]:
    options = [(opt.key.upper(), normalize(opt.text, case_sensitive=True)) for opt in question.options]
    matched = []
    for wanted in texts:
        target = normalize(wanted, case_sensitive=True)
        if not target:
            return []
        candidates = [key for key, body in options if body == target]
        if not candidates:
            candidates = [key for key, body in options if body.lower() == target.lower()]
        if not candidates:
            folded = target.lower()
            candidates = [key for key, body in options if body and (folded in body.lower() or body.lower() in folded)]
        if len(candidates) != 1:
            return []
        if candidates[0] not in matched:
            matched.append(candidates[0])
    return matched
