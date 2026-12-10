"""Conservative catalog facets and exact, unit-aware price ordering.

Facets describe the purchased result, independently of a panel's API form type.
Unknown labels remain visible under ``other``; prices are never converted.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache

from app.domain.catalog_search import SearchDocument, normalize, rank_documents

NETWORK_LABELS = {
    "telegram": "Telegram",
    "instagram": "Instagram",
    "youtube": "YouTube",
    "tiktok": "TikTok",
    "vk": "ВКонтакте",
    "facebook": "Facebook",
    "twitter": "X / Twitter",
    "threads": "Threads",
    "twitch": "Twitch",
    "discord": "Discord",
    "reddit": "Reddit",
    "spotify": "Spotify",
    "soundcloud": "SoundCloud",
    "apple_music": "Apple Music",
    "pinterest": "Pinterest",
    "linkedin": "LinkedIn",
    "snapchat": "Snapchat",
    "whatsapp": "WhatsApp",
    "ok": "Одноклассники",
    "rutube": "Rutube",
    "dzen": "Дзен",
    "rumble": "Rumble",
    "kick": "Kick",
    "likee": "Likee",
    "other": "Другие / не определено",
}
KIND_LABELS = {
    "followers": "Подписчики / участники",
    "views": "Просмотры",
    "likes": "Лайки",
    "dislikes": "Дизлайки",
    "reactions": "Реакции",
    "comments": "Комментарии",
    "shares": "Репосты / поделиться",
    "saves": "Сохранения",
    "reach": "Охват / показы",
    "listens": "Прослушивания",
    "votes": "Голоса / опросы",
    "bot_starts": "Запуски бота",
    "traffic": "Трафик / посещения",
    "reviews": "Отзывы / оценки",
    "other": "Другие / не определено",
}
SORT_LABELS = {
    "relevance": "По соответствию",
    "price_asc": "Цена: сначала дешевле",
    "price_desc": "Цена: сначала дороже",
}

_NETWORK_PATTERNS = {
    "telegram": r"telegram|телеграмм?|тг|tg",
    "instagram": r"instagram|инстаграм|инста|insta|ig",
    "youtube": r"youtube|you tube|ютуб|ютюб|yt",
    "tiktok": r"tiktok|tik tok|тикток|тик ток",
    "vk": r"vkontakte|вконтакте|вк|vk",
    "facebook": r"facebook|face book|фейсбук|fb",
    "twitter": r"twitter|твиттер",
    "threads": r"threads|тредс",
    "twitch": r"twitch|твич",
    "discord": r"discord|дискорд",
    "reddit": r"reddit|реддит",
    "spotify": r"spotify|спотифай",
    "soundcloud": r"soundcloud|sound cloud|саундклауд",
    "apple_music": r"apple music|эппл мьюзик",
    "pinterest": r"pinterest|пинтерест",
    "linkedin": r"linkedin|linked in|линкедин",
    "snapchat": r"snapchat|снапчат",
    "whatsapp": r"whatsapp|whats app|ватсап",
    "ok": r"одноклассники|ok ru",
    "rutube": r"rutube|ру tube|рутуб",
    "dzen": r"dzen|дзен|zen",
    "rumble": r"rumble|рамбл",
    "kick": r"kick",
    "likee": r"likee|лайкии",
}
_KIND_PATTERNS = {
    "followers": r"followers?|subscribers?|members?|подписчик[а-я]*|участник[а-я]*",
    "views": r"views?|viewers?|просмотр[а-я]*|зрител[а-я]*",
    "likes": r"likes?|autolikes?|лайк[а-я]*|автолайк[а-я]*",
    "dislikes": r"dislikes?|дизлайк[а-я]*",
    "reactions": r"reactions?|реакци[а-я]*|автореакци[а-я]*",
    "comments": r"comments?|комментари[а-я]*|комменты|автокомментари[а-я]*",
    "shares": r"shares?|reposts?|retweets?|репост[а-я]*|ретвит[а-я]*",
    "saves": r"saves?|bookmarks?|сохранени[а-я]*|закладк[а-я]*",
    "reach": r"reach|impressions?|охват[а-я]*|показ[а-я]*",
    "listens": r"listens?|plays?|streams?|прослушивани[а-я]*",
    "votes": r"votes?|polls?|голос[а-я]*|опрос[а-я]*",
    "bot_starts": r"bot starts?|botstarts?|запуск[а-я]* бот[а-я]*|старт[а-я]* бот[а-я]*",
    "traffic": r"traffic|visits?|profile visit[а-яa-z]*|трафик[а-я]*|посещени[а-я]*|переход[а-я]*",
    "reviews": r"reviews?|ratings?|отзыв[а-я]*|оценк[а-я]*",
}


def _compile(patterns: dict[str, str]) -> dict[str, re.Pattern[str]]:
    return {key: re.compile(r"\b(?:" + pattern + r")\b") for key, pattern in patterns.items()}


_NETWORKS = _compile(_NETWORK_PATTERNS)
_KINDS = _compile(_KIND_PATTERNS)
_PRICING_MODELS = frozenset(
    {
        "per_1000",
        "per_unit",
        "package",
        "fixed",
        "per_1000_total",
        "per_1000_per_run",
        "per_unit_per_run",
        "per_1000_comments",
        "per_comment",
    }
)


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    document: SearchDocument
    account_id: str
    rate: Decimal | None
    currency: str | None
    pricing_model: str


@dataclass(frozen=True, slots=True)
class CatalogFacets:
    networks: tuple[str, ...]
    kinds: tuple[str, ...]


def _detect(text: str, patterns: dict[str, re.Pattern[str]]) -> tuple[str, ...]:
    return tuple(key for key, pattern in patterns.items() if pattern.search(text))


@lru_cache(maxsize=24000)
def catalog_facets(name: str, category: str) -> CatalogFacets:
    """Use explicit names only, with category leading the network decision.

    A category identifies the destination even if a service name mentions a
    source network. A specific service name leads the purchased-result facet.
    This deliberately does not fuzzy-correct provider labels or guess a site.
    """
    title, group = normalize(name), normalize(category)
    networks = _detect(group, _NETWORKS) or _detect(title, _NETWORKS)
    # X is recognized only as a stand-alone category, avoiding "package x 10".
    if not networks and group == "x":
        networks = ("twitter",)
    kinds = _detect(title, _KINDS) or _detect(group, _KINDS)
    # "Live Stream Views" sells views, not audio streams.
    if "views" in kinds and "listens" in kinds and "live stream" in title + " " + group:
        kinds = tuple(kind for kind in kinds if kind != "listens")
    return CatalogFacets(networks or ("other",), kinds or ("other",))


def _price_group(entry: CatalogEntry) -> tuple[str, str] | None:
    if (
        entry.rate is None
        or not entry.rate.is_finite()
        or entry.rate < 0
        or not entry.currency
        or not entry.currency.strip()
        or entry.pricing_model not in _PRICING_MODELS
    ):
        return None
    return entry.currency.strip().upper(), entry.pricing_model


def select_entries(
    entries: Sequence[CatalogEntry],
    query: str,
    *,
    network: str = "all",
    kind: str = "all",
    panel: str = "all",
    sort: str = "relevance",
) -> list[str]:
    """Filter immutable snapshots, retaining relevance inside equal-price ties.

    Price groups remain in the same currency/unit order for both directions;
    unknown prices always follow all comparable groups. Decimal comparison and
    reverse sorting avoid precision loss from floats or arithmetic negation.
    """
    if network != "all" and network not in NETWORK_LABELS:
        raise ValueError("Неизвестный фильтр соцсети")
    if kind != "all" and kind not in KIND_LABELS:
        raise ValueError("Неизвестный фильтр типа услуги")
    if sort not in SORT_LABELS:
        raise ValueError("Неизвестная сортировка")
    if not isinstance(panel, str) or not panel:
        raise ValueError("Неизвестный фильтр панели")
    selected = []
    for entry in entries:
        if panel != "all" and panel != entry.account_id:
            continue
        facets = catalog_facets(entry.document.name, entry.document.category)
        if network != "all" and network not in facets.networks:
            continue
        if kind != "all" and kind not in facets.kinds:
            continue
        selected.append(entry)
    matched = rank_documents([entry.document for entry in selected], query)
    if sort == "relevance":
        return matched
    by_id = {entry.document.id: entry for entry in selected}
    groups: dict[tuple[str, str], list[str]] = {}
    unknown: list[str] = []
    for identity in matched:
        group = _price_group(by_id[identity])
        if group is None:
            unknown.append(identity)
        else:
            groups.setdefault(group, []).append(identity)

    def price(identity: str) -> Decimal:
        value = by_id[identity].rate
        assert value is not None  # Only known-price groups are sorted.
        return value

    result: list[str] = []
    for group in sorted(groups):
        result.extend(
            sorted(
                groups[group],
                key=price,
                reverse=sort == "price_desc",
            )
        )
    return result + unknown
