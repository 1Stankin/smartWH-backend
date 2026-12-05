"""Каноническая форма адреса ячейки: латинская буква зоны, верхний регистр."""
from __future__ import annotations

import re

CYRILLIC_TO_LATIN = str.maketrans(
    {
        "А": "A", "Б": "B", "В": "B", "Г": "G", "Е": "E", "К": "K",
        "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T",
        "У": "Y", "Х": "X",
    }
)

DASH_SPACES = re.compile(r"\s*-\s*")


def normalize(address: str) -> str:
    """'а-1-1', 'А-1-1', ' a - 1 - 1 ' -> 'A-1-1'."""
    cleaned = DASH_SPACES.sub("-", address.strip())
    return cleaned.upper().translate(CYRILLIC_TO_LATIN)
