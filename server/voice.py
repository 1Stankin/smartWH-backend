"""Разбор голосовой фразы: адрес ячейки или название товара."""
from __future__ import annotations

import re

LATIN = str.maketrans(
    {
        "a": "а", "b": "б", "c": "с", "e": "е", "h": "н", "k": "к",
        "m": "м", "o": "о", "p": "р", "t": "т", "x": "х", "y": "у",
    }
)

NUMERALS = {
    "один": "1", "одна": "1", "два": "2", "две": "2", "три": "3",
    "четыре": "4", "пять": "5", "шесть": "6", "семь": "7",
    "восемь": "8", "девять": "9", "десять": "10",
}

STOP_WORDS = {
    "остатки", "остаток", "в", "во", "ячейке", "ячейка", "ячейки",
    "ячейку", "ячейкой", "ячеек", "ящик", "ящике", "бокс", "боксе",
    "что", "сколько", "покажи", "какие", "товары", "товар", "товаров",
    "лежит", "сейчас", "на", "и", "скажи", "единиц", "штук",
    "где", "находится", "найди", "ищи", "искать", "есть", "ли",
}

TOKEN_RE = re.compile(r"[а-яa-z0-9]+")
LETTER_RE = re.compile(r"^[а-я]$")
ATTACHED_RE = re.compile(r"^([а-я])(\d{1,4})$")
DIGITS_RE = re.compile(r"^\d{1,3}$")


def _split_attached(letter: str, digits: str) -> str | None:
    """'а11' -> 'А-1-1', 'а123' -> 'А-1-23'."""
    if len(digits) == 2:
        row, col = digits[0], digits[1]
    elif len(digits) == 3:
        row, col = digits[0], digits[1:]
    elif len(digits) == 4:
        row, col = digits[:2], digits[2:]
    else:
        return None
    return f"{letter.upper()}-{int(row)}-{int(col)}"


def _tokens(raw: str) -> list[str]:
    text = raw.lower().replace("ё", "е").translate(LATIN)
    words = []
    for word in TOKEN_RE.findall(text):
        if word in STOP_WORDS:
            continue
        words.append(NUMERALS.get(word, word))
    return words


def parse_address(raw: str) -> str | None:
    """'остатки в ячейке а 1 1' -> 'А-1-1'. None, если адреса нет."""
    tokens = _tokens(raw)

    for index, token in enumerate(tokens):
        attached = ATTACHED_RE.match(token)
        if attached:
            address = _split_attached(*attached.groups())
            if address:
                return address

        if not LETTER_RE.match(token):
            continue

        numbers: list[str] = []
        for following in tokens[index + 1:]:
            if DIGITS_RE.match(following):
                numbers.append(following)
                if len(numbers) == 2:
                    break
            elif numbers:
                break

        if len(numbers) == 2:
            return f"{token.upper()}-{int(numbers[0])}-{int(numbers[1])}"

    return None


def search_query(raw: str) -> str:
    """'где лежит вода питьевая' -> 'вода питьевая'."""
    return " ".join(_tokens(raw)).strip()
