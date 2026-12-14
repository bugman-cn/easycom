"""按关键词的字面片段筛选候选，最终匹配仍使用原文的 Unicode 正则语义。"""
from __future__ import annotations

from functools import lru_cache
import re


# Python IGNORECASE 下还可与 ASCII 字母相等的四个字符。一对一映射仅用于预筛。
_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZİıſK", "abcdefghijklmnopqrstuvwxyziisk")
_STABLE_RUN = re.compile(r"[\x00-\x7f\u4e00-\u9fff]+")


def _fold(text: str) -> str:
    return text.lower() if text.isascii() else text.translate(_FOLD)


@lru_cache(maxsize=1024)
def keyword_pattern(literal: str, case: bool, word: bool) -> re.Pattern:
    pattern = re.escape(literal)
    if word:
        pattern = r"(?<!\w)" + pattern + r"(?!\w)"
    return re.compile(pattern, 0 if case else re.IGNORECASE)


class KeywordIndex:
    """每个候选词在完整文本上只执行一次 finditer，保留重叠匹配的优先级。"""

    def __init__(self, groups):
        self._buckets = {}
        self.max_length = 0
        for index, (case, word, texts) in enumerate(groups):
            for literal in dict.fromkeys(texts):
                self.max_length = max(self.max_length, len(literal))
                # 串口命令常有很长的公共前缀。尽量按整词索引，仅在大小写
                # 等价关系不确定时选最长的稳定片段。空片段始终进入候选。
                key = literal
                if not case and not literal.isascii():
                    key = max(_STABLE_RUN.findall(literal), key=len, default="")
                bucket = self._buckets.setdefault(len(key), {})
                bucket.setdefault(_fold(key), []).append((index, literal, case, word))

    def candidates(self, text: str):
        folded = _fold(text)
        for width, bucket in self._buckets.items():
            if width > len(folded):
                continue
            if len(bucket) <= 16:
                for key, entries in bucket.items():
                    if key in folded:
                        yield from entries
                continue
            # 大词表只查本行出现的片段，重复出现仍只取一次。
            seen = set()
            for offset in range(len(folded) - width + 1):
                key = folded[offset:offset + width]
                if key in bucket and key not in seen:
                    seen.add(key)
                    yield from bucket[key]
