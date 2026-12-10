"""Facet classification and exact prices have no database or network effects."""

from decimal import Decimal, localcontext

import pytest

from app.domain.catalog_facets import CatalogEntry, catalog_facets, select_entries
from app.domain.catalog_search import SearchDocument, rank_documents


def entry(identity, title, *, category="", panel="a", price="10", currency="USD", unit="per_1000"):
    return CatalogEntry(
        SearchDocument(identity, title, category, identity, panel),
        panel,
        Decimal(price) if price is not None else None,
        currency,
        unit,
    )


@pytest.mark.parametrize(
    ("name", "category", "network", "kind"),
    [
        ("ᴛɢ · 𝐕𝐈𝐄𝐖𝐒", "", "telegram", "views"),
        ("Premium", "Telegram - Members (MQ)", "telegram", "followers"),
        ("Instagram - Save", "", "instagram", "saves"),
        ("Instagram - Profile Visit", "", "instagram", "traffic"),
        ("YouTube Subscribers", "", "youtube", "followers"),
        ("Telegram авто реакции", "", "telegram", "reactions"),
        ("Facebook Live Stream Views", "", "facebook", "views"),
        ("Impressions", "Facebook", "facebook", "reach"),
        ("ВКонтакте Подписчики", "", "vk", "followers"),
        ("VK комментарии", "", "vk", "comments"),
        ("Spotify Прослушивания", "", "spotify", "listens"),
        ("Twitch Viewers", "", "twitch", "views"),
        ("Discord Members", "", "discord", "followers"),
        ("Reddit Comments", "", "reddit", "comments"),
        ("Twitter retweets", "", "twitter", "shares"),
        ("Views", "X", "twitter", "views"),
        ("Rumble Просмотры", "", "rumble", "views"),
        ("Telegram Bot Start", "", "telegram", "bot_starts"),
        ("Голоса в опросах", "Telegram", "telegram", "votes"),
        ("TikTok Likes + Views", "", "tiktok", "likes"),
        ("Посещения", "Private Services", "other", "traffic"),
        ("Custom Package", "", "other", "other"),
    ],
)
def test_real_catalog_labels(name, category, network, kind):
    facets = catalog_facets(name, category)
    assert network in facets.networks and kind in facets.kinds


def test_precedence_and_legitimate_bundles():
    result = catalog_facets("TikTok Likes + Views from Instagram", "TikTok")
    assert result.networks == ("tiktok",)
    assert set(result.kinds) == {"likes", "views"}
    assert catalog_facets("Likes", "Instagram Comments").kinds == ("likes",)
    assert catalog_facets("Facebook Live Stream Views", "").kinds == ("views",)


@pytest.mark.parametrize("name", ["nightglow", "package x 10", "ok quality", "likes only"])
def test_short_aliases_do_not_match_substrings_or_ambiguous_x(name):
    assert catalog_facets(name, "").networks == ("other",)


def test_likee_does_not_invent_likes_and_dislikes_do_not_match_likes():
    assert catalog_facets("Likee custom package", "").kinds == ("other",)
    assert catalog_facets("YouTube Dislikes", "").kinds == ("dislikes",)


def test_combined_filters_multilabel_and_unknowns():
    rows = [
        entry("a", "TikTok Likes + Views", panel="panel-1"),
        entry("b", "TikTok Likes", panel="panel-2"),
        entry("c", "Instagram Views", panel="panel-1"),
        entry("d", "Private package", panel="panel-1"),
    ]
    assert select_entries(rows, "views", network="tiktok", kind="views", panel="panel-1") == ["a"]
    assert select_entries(rows, "likes", network="tiktok", kind="likes", panel="panel-2") == ["b"]
    assert select_entries(rows, "package", network="other", kind="other") == ["d"]
    assert select_entries(rows, "views", network="tiktok", panel="panel-2") == []


def test_relevance_is_unchanged_without_filters():
    rows = [entry("a", "Лайке"), entry("b", "Лайки Premium"), entry("c", "Лайки")]
    assert select_entries(rows, "лайки") == rank_documents([e.document for e in rows], "лайки")


@pytest.mark.parametrize("direction", ["price_asc", "price_desc"])
def test_prices_are_grouped_by_currency_and_unit_with_unknowns_always_last(direction):
    rows = [
        entry("usd-2", "Views", price="2"),
        entry("rub-100", "Views", price="100", currency="RUB"),
        entry("usd-1", "Views", price="1"),
        entry("package", "Views", price="50", unit="package"),
        entry("unknown", "Views", price=None),
        entry("no-currency", "Views", currency=None),
        entry("subscription", "Views", unit="subscription", price="0"),
        entry("unconfirmed", "Views", unit="unconfirmed", price="0"),
        entry("new-model", "Views", unit="unknown-future-model", price="0"),
    ]
    actual = select_entries(rows, "views", sort=direction)
    assert actual[:2] == ["rub-100", "package"]
    assert actual[2:4] == (["usd-1", "usd-2"] if direction == "price_asc" else ["usd-2", "usd-1"])
    assert set(actual[4:]) == {"unknown", "no-currency", "subscription", "unconfirmed", "new-model"}


def test_exact_decimal_order_is_not_rounded_by_context_and_equal_prices_keep_relevance():
    rows = [
        entry("high", "Views", price="123456789012345678.123456789012"),
        entry("low", "Views", price="123456789012345678.123456789011"),
        entry("tie-fragment", "Views Premium", price="2"),
        entry("tie-exact", "Views", price="2"),
    ]
    with localcontext() as context:
        context.prec = 5
        assert select_entries(rows, "views", sort="price_desc") == [
            "high",
            "low",
            "tie-exact",
            "tie-fragment",
        ]
        assert select_entries(rows, "views", sort="price_asc") == [
            "tie-exact",
            "tie-fragment",
            "low",
            "high",
        ]


@pytest.mark.parametrize(
    "options", [{"network": "made-up"}, {"kind": "made-up"}, {"sort": "random"}, {"panel": ""}]
)
def test_invalid_filter_keys_are_rejected(options):
    with pytest.raises(ValueError):
        select_entries([], "views", **options)
