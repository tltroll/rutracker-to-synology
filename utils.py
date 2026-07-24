"""Утилиты бота.

Выбор раздачи теперь делает AI-оркестратор, поэтому фильтрация/приоритизация на стороне
бота больше не нужна. Осталось лишь определение разрешения для выбора папки загрузки.
"""
import re


def extract_resolution(title: str) -> int:
    """Извлекает разрешение из строки качества/названия (2160 / 1080 / 0)."""
    if re.search(r'2160p|4K|UHD', title, re.IGNORECASE):
        return 2160
    if re.search(r'1080p|FullHD', title, re.IGNORECASE):
        return 1080
    return 0
