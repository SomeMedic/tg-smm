"""Deterministic catalog search; no network, SQL extensions or optional packages."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache, lru_cache

MAX_QUERY_LENGTH = 160
MAX_QUERY_WORDS = 8
_SMALL_CAPS = str.maketrans(
    dict(zip("ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘʀꜱᴛᴜᴠᴡʏᴢ", "abcdefghijklmnoprstuvwyz", strict=True))
)
_WORDS = re.compile(r"[^\W_]+", re.UNICODE)
# Index aliases as weaker matches, preserving the literal spelling's relevance.
_ALIASES = (
    "telegram телеграм телеграмм тг tg",
    "instagram инстаграм инста insta ig",
    "youtube ютуб ютюб yt",
    "tiktok тикток",
    "vkontakte вконтакте вк vk",
    "twitter твиттер",
    "likes лайки лайк",
    "views просмотры просмотр",
    "followers subscribers подписчики подписчик",
    "members участники участник подписчики",
    "comments комментарии комментарий",
    "reactions реакции реакция",
)
_GROUPS = tuple(tuple(group.split()) for group in _ALIASES)


def normalize(text: str) -> str:
    return " ".join(
        _WORDS.findall(
            unicodedata.normalize("NFKC", text).casefold().translate(_SMALL_CAPS).replace("ё", "е")
        )
    )


def query_words(query: str) -> tuple[str, ...]:
    if len(query) > MAX_QUERY_LENGTH:
        raise ValueError(f"Сократите запрос до {MAX_QUERY_LENGTH} символов")
    words = tuple(dict.fromkeys(normalize(query).split()))
    if not words:
        raise ValueError("Введите название, часть слова или ID услуги")
    if len(words) > MAX_QUERY_WORDS or any(len(word) > 64 for word in words):
        raise ValueError(f"Используйте до {MAX_QUERY_WORDS} слов, каждое не длиннее 64 символов")
    return words


@dataclass(frozen=True, slots=True)
class SearchDocument:
    id: str
    name: str
    category: str
    external_id: str
    panel: str = ""


@lru_cache(maxsize=24000)
def _terms(name: str, category: str, panel: str) -> tuple[tuple[str, int], ...]:
    terms: dict[str, int] = {}
    for priority, text in enumerate((name, category, panel)):
        for word in normalize(text).split():
            terms.setdefault(word, priority)
    for group in _GROUPS:
        if any(word in terms for word in group):
            for word in group:
                terms.setdefault(word, 3)
    return tuple(terms.items())


def _prefix_distance(query: str, word: str, limit: int) -> int:
    """Banded optimal-string-alignment distance to a word or its prefix.

    Adjacent transposition counts as one typo. Considering prefixes also finds
    a misspelled fragment of a long word, without scanning every substring.
    """
    if len(word) < len(query) - limit:
        return limit + 1
    word = word[: len(query) + limit]
    infinity = limit + 1
    previous = list(range(len(word) + 1))
    before_previous = previous
    for i, char in enumerate(query, 1):
        current = [infinity] * (len(word) + 1)
        current[0] = i
        for j in range(max(1, i - limit), min(len(word), i + limit) + 1):
            current[j] = min(
                current[j - 1] + 1,
                previous[j] + 1,
                previous[j - 1] + (char != word[j - 1]),
            )
            if i > 1 and j > 1 and char == word[j - 2] and query[i - 2] == word[j - 1]:
                current[j] = min(current[j], before_previous[j - 2] + 1)
        if min(current) > limit:
            return infinity
        before_previous, previous = previous, current
    return min(previous[max(1, len(query) - limit) :])


def rank_documents(documents: Sequence[SearchDocument], query: str) -> list[str]:
    """All query words must match; exact matches precede fragments and typos.

    Matching unique terms once per query bounds work for catalogs with repeated
    platform/category words. Short tokens and numeric IDs are never fuzzy.
    """
    words = query_words(query)

    @cache
    def match(part: str, word: str) -> tuple[int, int] | None:
        if part == word:
            return 0, 0
        if word.startswith(part):
            return 0, 1
        if part in word:
            return 0, 2
        if len(part) < 3 or part.isdecimal() or word.isdecimal():
            return None
        limit = 1 if len(part) < 6 else 2
        distance = _prefix_distance(part, word, limit)
        return (distance, 3) if distance <= limit else None

    ranked: list[tuple[tuple, str]] = []
    phrase = " ".join(words)
    for document in documents:
        terms = _terms(document.name, document.category, document.panel)
        scores: list[tuple[int, int, int]] = []
        external_id = normalize(document.external_id)
        for part in words:
            candidates = [
                (*score, priority)
                for word, priority in terms
                if (score := match(part, word)) is not None
            ]
            if part == external_id:
                candidates.append((0, 0, 0))
            if not candidates:
                break
            scores.append(min(candidates))
        else:
            name = normalize(document.name)
            ranking = (
                not (len(words) == 1 and words[0] == external_id),
                sum(item[0] for item in scores),
                sum(item[1] for item in scores),
                sum(item[2] for item in scores),
                phrase not in name,
                name,
                document.id,
            )
            ranked.append((ranking, document.id))
    ranked.sort()
    return [identity for _, identity in ranked]
