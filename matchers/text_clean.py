"""文本清洗、11 位手机号抽取与剥离（纯标准库）。"""
import re

_CLEAN_PATTERN = re.compile(r"[^\u4e00-\u9fa5a-zA-Z0-9]")
_LONG_DIGITS_PATTERN = re.compile(r"\d{5,}")
_PHONE_PATTERN = re.compile(r"(?<!\d)1[3-9]\d(?:[-\s]?)\d{4}(?:[-\s]?)\d{4}(?!\d)")


def clean_and_transform_text(text: str) -> str:
    """只保留中文/英文字母/数字；字母转大写；剔除长度 >= 5 的连续数字。"""
    cleaned = _CLEAN_PATTERN.sub("", text or "")
    return _LONG_DIGITS_PATTERN.sub("", cleaned.upper())


def extract_and_clean_phone(text: str):
    """返回 (清洗后的 11 位手机号列表, 剥离手机号后的文本)。"""
    raw_phones = _PHONE_PATTERN.findall(text or "")
    clean_phones = [re.sub(r"\D", "", phone) for phone in raw_phones]
    rest = _PHONE_PATTERN.sub("", text or "")
    rest = re.sub(r"\s+", " ", rest).strip()
    return clean_phones, rest
