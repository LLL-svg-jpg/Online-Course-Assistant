"""题目与答案的数据模型。

设计要点：AI 返回的选项字母可能与页面实际顺序错位（尤其是选项被打乱时），
所以 AnswerResult 同时保留 option_keys 和 option_texts，
填答案时优先按 key，失败则退回按文本匹配。这个双保险思路来自 OCS 的 answer-wrapper。
"""
from __future__ import annotations

import hashlib
import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Literal

QuestionType = Literal["single", "multiple", "judge", "fill", "unknown"]

_WS = re.compile(r"\s+")
# 题干里常见的干扰前缀：序号、题型标注、分值
_NOISE = re.compile(r"^[\s\d\.、,，)）]*(?:（?[单多]选题?）?|判断题|填空题|简答题)?[\s:：]*")
_NUMBER_LABEL = re.compile(r"^\s*\d+(?:[.．]\s+|、\s*)(?![\s\d])")
_TYPE_LABEL = re.compile(r"^\s*[（(](?:单选题|多选题|判断题|填空题|简答题)(?:\s*[,，]\s*\d+(?:\.\d+)?\s*分)?[）)]\s*")
JUDGEMENT_TEXT = {"对":"对", "正确":"对", "√":"对", "true":"对",
                  "错":"错", "错误":"错", "×":"错", "false":"错"}


def question_stem(text, *, case_sensitive=True):
    return normalize(_TYPE_LABEL.sub("", _NUMBER_LABEL.sub("", text)), case_sensitive=case_sensitive)


async def visual_identity(scope):
    """识别题图本身，避开选中状态、题号及页边水印。"""
    parts = []
    for node in await scope.locator(
        'img:visible,svg:visible,canvas:visible,math:visible,[class*="formula"]:visible,.font-cxsecret:visible'
    ).all():
        value = await node.evaluate("""n => {
            if (n.tagName === 'IMG') {
                const src = n.currentSrc || n.src;
                if (src.startsWith('data:') || !n.naturalWidth) return src;
                return null;
            }
            if (n.tagName === 'CANVAS' || n.matches('.font-cxsecret')) return null;
            return n.outerHTML;
        }""")
        if value is None:
            value = hashlib.sha256(await node.screenshot(timeout=5000)).hexdigest()
        if value:
            parts.append(value)
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest() if parts else ""


def normalize(text: str, *, case_sensitive: bool = False) -> str:
    """归一化文本，用于缓存键和选项匹配。

    去除空白差异、全角半角标点差异，避免同一道题因为渲染差异反复调用 AI。
    """
    if not text:
        return ""
    text = _WS.sub(" ", text).strip()
    trans = str.maketrans("（）［］｛｝，。；：？！“”‘’", "()[]{},.;:?!\"\"''")
    text = text.translate(trans)
    text = text.strip()
    return text if case_sensitive else text.lower()


@dataclass
class Option:
    key: str      # A / B / C / D
    text: str

    def __str__(self) -> str:
        return f"{self.key}. {self.text}"


@dataclass
class Question:
    stem: str
    options: list[Option] = field(default_factory=list)
    qtype: QuestionType = "unknown"
    # popup 是视频内弹题；chapter 是独立章节测验。
    # 章节测验不能套用视频弹题的“逐个试到对”策略。
    context: str = "popup"
    index: int = -1
    # 学习通章节测验使用防复制字体，DOM 文本会乱码；截图保留真实渲染文字。
    image_data_url: str = ""
    # 独立章节测验重新进入时可能已保存答案。已有选择只记录、绝不覆盖。
    selected_keys: list[str] = field(default_factory=list)
    # 网站已给出的错题反馈，仅作为 AI 重答依据，不参与题目身份。
    feedback: str = ""
    visual_id: str | None = None
    blank_count: int = 0

    @property
    def image_identity(self) -> str:
        if self.visual_id is not None:
            return self.visual_id
        return hashlib.sha256(self.image_data_url.encode()).hexdigest() if self.image_data_url else ""

    def option_identity(self, text: str, *, case_sensitive: bool = True) -> str:
        text = normalize(text, case_sensitive=case_sensitive)
        return JUDGEMENT_TEXT.get(text.lower(), text) if self.qtype == "judge" else text

    @property
    def cache_key(self) -> str:
        return self._cache_key("v3", case_sensitive=True)

    @property
    def previous_cache_key(self) -> str:
        return self._cache_key("v2", case_sensitive=False)

    def _cache_key(self, version: str, *, case_sensitive: bool) -> str:
        texts = [self.option_identity(o.text, case_sensitive=case_sensitive) for o in self.options]
        image = self.image_identity
        options = [(o.key, t) for o, t in zip(self.options, texts)] if image else sorted(texts)
        data = [question_stem(self.stem, case_sensitive=case_sensitive), self.qtype, options, image]
        return version + ":" + hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()

    @property
    def fingerprint(self) -> str:
        """页面回读还须核对选项顺序，避免切题后沿用原来的字母。"""
        data = [question_stem(self.stem), self.qtype, self.blank_count,
                [(o.key, self.option_identity(o.text)) for o in self.options], self.image_identity]
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:32]

    @property
    def legacy_fingerprint(self) -> str:
        payload = normalize(_NOISE.sub("", self.stem)) + "||" + "|".join(normalize(o.text) for o in self.options)
        return hashlib.sha256(payload.encode()).hexdigest()[:32]

    @property
    def is_choice(self) -> bool:
        return self.qtype in ("single", "multiple", "judge") and bool(self.options)

    def describe(self) -> str:
        head = self.stem.strip()[:60].replace("\n", " ")
        return f"[{self.qtype}] {head}{'...' if len(self.stem) > 60 else ''}"


@dataclass
class AnswerResult:
    option_keys: list[str] = field(default_factory=list)
    option_texts: list[str] = field(default_factory=list)
    text: str = ""              # 填空/简答题的答案
    confidence: float = 0.0     # 0~1，低置信度会在日志里显著标注
    reasoning: str = ""
    source: str = "none"        # cache / ai / none

    @property
    def empty(self) -> bool:
        return not self.option_keys and not self.option_texts and not self.text

    def describe(self) -> str:
        if self.option_keys:
            body = ",".join(self.option_keys)
        else:
            body = self.text[:40]
        return f"{body} (置信度 {self.confidence:.0%}, 来源 {self.source})"


class AnswerProvider(ABC):
    """答案来源抽象。AI、题库 API、人工都可以实现这个接口。"""

    name: str = "base"

    @abstractmethod
    async def solve(self, question: Question) -> AnswerResult:
        """解答一道题。无法作答时返回 empty 的 AnswerResult，不要抛异常。"""

    async def aclose(self) -> None:
        """释放连接等资源。默认无操作。"""
        return None
