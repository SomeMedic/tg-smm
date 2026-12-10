"""Relevance, fragments, Unicode and bounded typo tolerance."""

from decimal import Decimal

import pytest

from app.application.conversations import money, page_rows, pagination
from app.domain.catalog_search import SearchDocument, _prefix_distance, query_words, rank_documents


def item(identity, name, category="", external_id="100", panel="Panel"):
    return SearchDocument(identity, name, category, external_id, panel)


@pytest.mark.parametrize(
    "query",
    [
        "подписчики",
        "подпис",
        "писчик",
        "подписчки",  # deletion
        "подписчиик",  # adjacent transposition
        "подписчикии",  # insertion
        "падписчики",  # substitution
        "падписчки",  # two errors
        "подпич",  # misspelled fragment
        "ТЕЛЕГРАМ подпис",
        "подпис телеграм",
        "телегарм падписчки",
        "tg подпис",
    ],
)
def test_fragments_typos_and_reordered_words(query):
    assert rank_documents(
        [item("yes", "Telegram Подписчики"), item("no", "YouTube Просмотры")], query
    ) == ["yes"]


def test_exact_then_fragments_then_typos():
    docs = [item("typo", "Лайке"), item("fragment", "Лайки Premium"), item("exact", "Лайки")]
    assert rank_documents(docs, "лайки") == ["exact", "fragment", "typo"]


def test_exact_words_outrank_phrase_inside_other_words():
    docs = [item("exact", "Лайки Телеграм"), item("fragment", "Супертелеграм Лайкизатор")]
    assert rank_documents(docs, "телеграм лайки") == ["exact", "fragment"]


@pytest.mark.parametrize(
    "value", ["10", "10.000000000000", "123456789012345678.123456789012", "0.000000000001"]
)
def test_search_prices_trim_only_insignificant_zeroes_without_rounding(value):
    result = money(Decimal(value), "RUB", compact=True)
    assert Decimal(result.removesuffix(" RUB")) == Decimal(value)
    assert "10.000" not in result


def test_compact_search_pages_keep_pager_and_results_in_sync():
    assert page_rows(list(range(7)), 1, size=5) == ([5, 6], 1)
    assert pagination("cq:token", 1, 7, size=5) == [[("←", "cq:token:0"), ("2 / 2", "noop")]]
    assert page_rows(list(range(7)), 100, size=5) == ([5, 6], 1)


def test_all_words_required_category_panel_and_english_aliases():
    docs = [
        item("yes", "Views", "YouTube", panel="SOC PROOF"),
        item("wrong-kind", "Likes", "YouTube"),
        item("wrong-site", "Views", "Instagram"),
    ]
    assert rank_documents(docs, "ютуб просмотр soc") == ["yes"]
    assert rank_documents(docs, "ютуб просмотр ананас") == []


def test_unicode_smallcaps_ornamental_fonts_case_yo_and_separators():
    docs = [item("yes", "ᴛɢ · 𝐕𝐈𝐄𝐖𝐒 | Живые Ёлки", "telegram")]
    assert rank_documents(docs, "ТГ views елки") == ["yes"]


def test_exact_external_id_first_no_fuzzy_id_and_no_sql_wildcards():
    docs = [item("id", "Прочее", external_id="00123"), item("title", "00123 Новости")]
    assert rank_documents(docs, "00123") == ["id", "title"]
    assert rank_documents(docs, "00124") == []
    assert rank_documents(docs, "%Новости_") == ["title"]


def test_short_tokens_do_not_match_by_typos():
    assert rank_documents([item("no", "VK Likes")], "тг") == []
    assert rank_documents([item("yes", "VK Likes")], "vk") == ["yes"]


def test_stable_order_independent_of_database_order():
    docs = [item("b", "Подписчики"), item("a", "Подписчики")]
    assert rank_documents(docs, "подпис") == rank_documents(list(reversed(docs)), "подпис")


@pytest.mark.parametrize("query", ["", "   ", "💙%_", "a" * 161, "a" * 65, "a b c d e f g h i"])
def test_invalid_or_expensive_queries_bounded(query):
    with pytest.raises(ValueError):
        query_words(query)


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("abcdef", "abcedf", 1),
        ("abcdef", "abxcdef", 1),
        ("abcdef", "abdf", 2),
        ("abc", "abcd-long", 0),
    ],
)
def test_distance_includes_transpositions_and_prefixes(left, right, expected):
    assert _prefix_distance(left, right, 2) == expected
