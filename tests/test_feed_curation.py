from __future__ import annotations

import base64
import json
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from deckview.bot.publishing import resolve_deck_mode
from deckview.integrations import hs_data_api, hsguru_fetch
from deckview.services.feed_curation import (
    CurationSettings,
    PublishedDeck,
    archetype_key,
    card_difference,
    deck_cards,
    select_feed_decks,
)

STANDARD_CODE = (
    "AAECAf0GEsODB4KYB4ilB4mlB4qlB5GlB5OlB5SlB5WlB5alB5elB5qlB9rXB63ZB9vgB6D2B+35B4uGCAuPnwTnoASEmQfemwfenQeNvge32QeN3Aea9gfp+Qf6iQgAAA=="
)
NOW = datetime(2026, 12, 1, 12, 0, 0)


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def encode_deck(cards: Counter, *, hero: int = 893, fmt: int = 2) -> str:
    singles = sorted(card for card, copies in cards.items() if copies == 1)
    doubles = sorted(card for card, copies in cards.items() if copies == 2)
    raw = bytearray(b"\x00\x01")
    raw += _varint(fmt) + _varint(1) + _varint(hero)
    for group in (singles, doubles):
        raw += _varint(len(group))
        for card in group:
            raw += _varint(card)
    raw += _varint(0)
    return base64.b64encode(bytes(raw)).decode()


def variant(base: Counter, *, swaps: int, start: int = 900000) -> Counter:
    """Replace `swaps` single copies of the base list with new cards."""
    cards = Counter(base)
    removed = 0
    for card in sorted(cards):
        while cards[card] and removed < swaps:
            cards[card] -= 1
            removed += 1
        if removed >= swaps:
            break
    cards = +cards
    for offset in range(swaps):
        cards[start + offset] += 1
    return cards


def candidate(code: str, *, archetype: str, wins: int, losses: int, rank: str = "", fmt: str = "Стандарт") -> dict:
    return {
        "deck_code": code,
        "deck_name": archetype,
        "_archetype_name": archetype,
        "_normalized_format": fmt,
        "wins": wins,
        "losses": losses,
        "legend_rank": rank,
        "peak": rank,
    }


class DeckCardsTests(unittest.TestCase):
    def test_decodes_a_renathal_deck(self) -> None:
        cards = deck_cards(STANDARD_CODE)  # 18 single and 11 double copies
        self.assertIsNotNone(cards)
        self.assertEqual(sum(cards.values()), 40)
        self.assertIsNone(deck_cards("not a deck"))

    def test_card_difference_counts_changed_cards(self) -> None:
        base = deck_cards(STANDARD_CODE)
        self.assertEqual(card_difference(base, base), 0)
        self.assertEqual(card_difference(base, variant(base, swaps=2)), 2)

    def test_archetype_key_ignores_case_and_apostrophes(self) -> None:
        self.assertEqual(archetype_key("Zee C'Thun Shaman"), archetype_key("zee c’thun  shaman"))


class SelectFeedDecksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = deck_cards(STANDARD_CODE)
        self.settings = CurationSettings(publish_limit=0, daily_limit=0)

    def select(self, candidates, *, published=(), winrates=None, settings=None):
        return select_feed_decks(
            candidates,
            published=list(published),
            archetype_winrates=winrates or {},
            settings=settings or self.settings,
            now=NOW,
        )

    def test_weak_archetype_needs_a_top_legend_rank(self) -> None:
        winrates = {("Стандарт", archetype_key("Weak Warlock")): 46.0}
        low = candidate(STANDARD_CODE, archetype="Weak Warlock", wins=12, losses=5, rank="850")
        top = candidate(encode_deck(variant(self.base, swaps=8)), archetype="Weak Warlock", wins=12, losses=5, rank="42")
        selected, rejected = self.select([low, top], winrates=winrates)
        self.assertEqual(selected, [top])
        self.assertEqual(rejected["weak_archetype"], 1)

    def test_small_sample_from_a_normal_archetype_is_kept(self) -> None:
        winrates = {("Стандарт", archetype_key("Rafaam Warlock")): 53.0}
        deck = candidate(STANDARD_CODE, archetype="Rafaam Warlock", wins=10, losses=6)
        selected, _ = self.select([deck], winrates=winrates)
        self.assertEqual(selected, [deck])

    def test_near_copy_of_a_recent_deck_is_skipped(self) -> None:
        published = [PublishedDeck(STANDARD_CODE, "Стандарт", "", NOW - timedelta(days=2))]
        near = candidate(encode_deck(variant(self.base, swaps=2)), archetype="Rafaam Warlock", wins=20, losses=9)
        far = candidate(encode_deck(variant(self.base, swaps=6)), archetype="Rafaam Warlock", wins=20, losses=9)
        selected, rejected = self.select([near, far], published=published)
        self.assertEqual(selected, [far])
        self.assertEqual(rejected["similar_recent"], 1)

    def test_old_or_other_format_decks_do_not_block(self) -> None:
        published = [
            PublishedDeck(STANDARD_CODE, "Стандарт", "", NOW - timedelta(days=8)),
            PublishedDeck(STANDARD_CODE, "Вольный", "", NOW - timedelta(hours=1)),
        ]
        deck = candidate(encode_deck(variant(self.base, swaps=1)), archetype="Rafaam Warlock", wins=20, losses=9)
        selected, _ = self.select([deck], published=published)
        self.assertEqual(selected, [deck])

    def test_near_copies_in_one_batch_keep_the_best(self) -> None:
        weaker = candidate(STANDARD_CODE, archetype="Rafaam Warlock", wins=9, losses=7, rank="900")
        stronger = candidate(encode_deck(variant(self.base, swaps=1)), archetype="Rafaam Warlock", wins=30, losses=10, rank="900")
        selected, rejected = self.select([weaker, stronger])
        self.assertEqual(selected, [stronger])
        self.assertEqual(rejected["similar_recent"], 1)

    def test_archetype_daily_limit(self) -> None:
        published = [
            PublishedDeck(encode_deck(variant(self.base, swaps=10, start=800000)), "Стандарт", archetype_key("Rafaam Warlock"), NOW - timedelta(hours=3)),
            PublishedDeck(encode_deck(variant(self.base, swaps=10, start=810000)), "Стандарт", archetype_key("Rafaam Warlock"), NOW - timedelta(hours=5)),
        ]
        deck = candidate(STANDARD_CODE, archetype="Rafaam Warlock", wins=20, losses=9)
        selected, rejected = self.select([deck], published=published)
        self.assertEqual(selected, [])
        self.assertEqual(rejected["archetype_daily_limit"], 1)

    def test_brawl_without_ranks_is_not_starved_behind_low_ladder_ranks(self) -> None:
        brawl = candidate(encode_deck(variant(self.base, swaps=8, start=730000)), archetype="Ramp Druid", wins=6, losses=0, fmt="Потасовка")
        top = candidate(encode_deck(variant(self.base, swaps=8, start=740000)), archetype="A Deck", wins=9, losses=7, rank="35")
        low = candidate(encode_deck(variant(self.base, swaps=8, start=750000)), archetype="B Deck", wins=30, losses=10, rank="900")
        selected, _ = self.select([low, brawl, top], settings=CurationSettings(publish_limit=2, daily_limit=0))
        self.assertEqual(selected, [top, brawl])

    def test_top_ranks_then_pulled_winrate_then_cycle_limit(self) -> None:
        top = candidate(encode_deck(variant(self.base, swaps=8, start=700000)), archetype="A Deck", wins=9, losses=7, rank="35")
        lucky = candidate(encode_deck(variant(self.base, swaps=8, start=710000)), archetype="B Deck", wins=15, losses=1, rank="900")
        solid = candidate(encode_deck(variant(self.base, swaps=8, start=720000)), archetype="C Deck", wins=70, losses=30, rank="900")
        selected, rejected = self.select([lucky, solid, top], settings=CurationSettings(publish_limit=2, daily_limit=0))
        self.assertEqual(selected, [top, solid])
        self.assertEqual(rejected["cycle_limit"], 1)
        self.assertEqual(selected[0]["_archetype_key"], "a deck")

    def test_daily_ceiling_counts_every_published_deck(self) -> None:
        published = [
            PublishedDeck(encode_deck(variant(self.base, swaps=10, start=600000 + 100 * index)), "Вольный", "", NOW - timedelta(hours=2))
            for index in range(4)
        ]
        decks = [
            candidate(encode_deck(variant(self.base, swaps=10, start=500000 + 100 * index)), archetype=f"Deck {index}", wins=20, losses=9)
            for index in range(3)
        ]
        selected, rejected = self.select(decks, published=published, settings=CurationSettings(publish_limit=3, daily_limit=5))
        self.assertEqual(len(selected), 1)
        self.assertEqual(rejected["cycle_limit"], 2)
        selected, rejected = self.select(decks, published=published, settings=CurationSettings(publish_limit=3, daily_limit=4))
        self.assertEqual((selected, rejected["daily_limit"]), ([], 3))


class StreamerStreamTests(unittest.TestCase):
    ROW = {
        "deck_id": 42678942,
        "deck_code": STANDARD_CODE,
        "archetype": "AYAYA Rogue",
        "format": "standard",
        "peak_rank": 87,
        "latest_rank": None,
        "worst_rank": 350,
        "wins": 62,
        "losses": 52,
        "games": 114,
        "last_played_at": "2026-12-01T02:01:37+00:00",
        "hsguru_url": "https://www.hsguru.com/deck/42678942",
        "streamer": {"slug": "pizzahs", "display_name": "PizzaHS"},
    }

    def test_row_without_archetype_has_no_quota_bucket(self) -> None:
        deck = hs_data_api.normalize_streamer_stream_row(dict(self.ROW, archetype=None))
        self.assertEqual((deck["deck_name"], deck["archetype"]), ("Deck", ""))
        payload = hsguru_fetch._deck_to_payload(dict(deck, deck_name_source="Deck"))
        self.assertEqual(payload["_archetype_name"], "")

    def test_normalizes_a_stream_row(self) -> None:
        deck = hs_data_api.normalize_streamer_stream_row(self.ROW, fetched_at="2026-12-01T02:05:24Z")
        self.assertEqual(deck["format"], "Standard")
        self.assertEqual(deck["streamer"], "PizzaHS")
        self.assertEqual((deck["wins"], deck["losses"], deck["total_games"]), (62, 52, 114))
        self.assertEqual((deck["peak"], deck["latest"], deck["worst"], deck["legend_rank"]), ("87", "", "350", "87"))
        self.assertEqual(deck["archetype"], "AYAYA Rogue")
        self.assertEqual(deck["source_url"], "https://www.hsguru.com/deck/42678942")

    def test_snapshot_source_reads_the_stream_and_pages(self) -> None:
        pages = [
            {"data": [dict(self.ROW, deck_code=STANDARD_CODE)] * hs_data_api.STREAMER_STREAM_PAGE_SIZE, "meta": {"fetched_at": "t"}},
            {"data": [], "meta": {"fetched_at": "t"}},
        ]
        with mock.patch.object(hs_data_api, "_fetch_api_json", side_effect=pages) as fetch, \
                mock.patch.object(hs_data_api, "HS_DATA_API_STREAMER_STREAM", True), \
                mock.patch.object(hs_data_api, "fetch_dataset") as dataset:
            decks, stats = hs_data_api.get_streamer_decks([hs_data_api.STREAMER_SNAPSHOT_SOURCE_ID])
        self.assertEqual(len(decks), 1)
        self.assertEqual(stats[0]["rows"], hs_data_api.STREAMER_STREAM_PAGE_SIZE)
        self.assertEqual(fetch.call_args_list[1].args[1]["offset"], hs_data_api.STREAMER_STREAM_PAGE_SIZE)
        self.assertEqual(fetch.call_args_list[0].args[1]["max_rank"], 1000)
        dataset.assert_not_called()

    def test_stream_failure_falls_back_to_the_snapshot(self) -> None:
        snapshot = {
            "state": "ok",
            "data": {"url": "https://www.hsguru.com/streamer-decks", "structured": {"type": "streamer_decks", "rows": [
                {"Deck": "Rafaam Warlock", "deck_code": STANDARD_CODE, "Streamer": "X", "Format": "Standard", "Win - Loss": "20 - 9"},
            ]}},
        }
        with mock.patch.object(hs_data_api, "_fetch_api_json", side_effect=hs_data_api.HSDataAPIError("down")), \
                mock.patch.object(hs_data_api, "HS_DATA_API_STREAMER_STREAM", True), \
                mock.patch.object(hs_data_api, "fetch_dataset", return_value=snapshot):
            decks, stats = hs_data_api.get_streamer_decks([hs_data_api.STREAMER_SNAPSHOT_SOURCE_ID])
        self.assertEqual([deck["streamer"] for deck in decks], ["X"])
        self.assertIn("error", stats[0])


class HSReplayStreamerTests(unittest.TestCase):
    NOW = datetime(2026, 12, 5, 18, 0, 0, tzinfo=timezone.utc)
    ROW = {
        "id": "reqvam:Qb4PvwRCqVnLUWmwru82Ag:FT_STANDARD:BGT_RANKED_STANDARD",
        "format": "standard",
        "game_type": "BGT_RANKED_STANDARD",
        "deck_code": STANDARD_CODE,
        "deck_url": "https://hsreplay.net/decks/Qb4PvwRCqVnLUWmwru82Ag/",
        "archetype": "Coin Rogue",
        "streamer": "reqvam",
        "streamer_login": "reqvam",
        "games": 40,
        "wins": 28,
        "losses": 12,
        "peak_legend_rank": 3,
        "latest_legend_rank": 3,
        "worst_legend_rank": 37,
        "last_played_at": "2026-12-05T17:47:17Z",
    }

    def _normalize(self, row: dict, **kwargs) -> dict | None:
        return hs_data_api.normalize_hsreplay_streamer_row(
            row, source_id="hsreplay_streamer_decks", dataset={"fetched_at": "t"}, now=self.NOW, **kwargs
        )

    def test_normalizes_a_ranked_row(self) -> None:
        deck = self._normalize(self.ROW)
        self.assertEqual(deck["format"], "Standard")
        self.assertEqual(deck["streamer"], "reqvam")
        self.assertEqual((deck["wins"], deck["losses"], deck["total_games"]), (28, 12, 40))
        self.assertEqual((deck["peak"], deck["latest"], deck["worst"], deck["legend_rank"]), ("3", "3", "37", "3"))
        self.assertEqual((deck["deck_name_en"], deck["archetype"]), ("Coin Rogue", "Coin Rogue"))
        self.assertEqual(deck["source_url"], "https://hsreplay.net/decks/Qb4PvwRCqVnLUWmwru82Ag/")
        self.assertEqual(deck["source_site"], "hsreplay.net")
        self.assertEqual(deck["twitch_login"], "reqvam")

    def test_twitch_login_reaches_the_site_only_when_valid(self) -> None:
        from deckview.integrations.wordpress import WordPressClient

        self.assertEqual(self._normalize(dict(self.ROW, streamer_login="bad login/<x>"))["twitch_login"], "")
        payload = hsguru_fetch._deck_to_payload(dict(self._normalize(self.ROW), deck_name_source="Coin Rogue"))
        self.assertEqual(payload["twitch_login"], "reqvam")

        sent = []

        def fake_request(method, path, data=None, headers=None, timeout=None):
            sent.append((path, json.loads(data.decode("utf-8")) if data else None))
            return {"success": True, "data": {"id": 7, "link": "https://example.test/deck/7"}}

        client = WordPressClient()
        with mock.patch.object(client, "_request", side_effect=fake_request), \
                mock.patch.object(client, "find_term_id", return_value=None):
            client.create_deck_post(title="Coin Rogue", deck_code=STANDARD_CODE, dust_cost=0, streamer="reqvam", twitch_login="reqvam")
            client.create_deck_post(title="Coin Rogue", deck_code=STANDARD_CODE, dust_cost=0, streamer="X")
        meta_bodies = [body for path, body in sent if path.startswith("/wp-json/manacost/v1/deck-meta/")]
        self.assertEqual(meta_bodies[0]["twitch_login"], "reqvam")
        self.assertNotIn("twitch_login", meta_bodies[1])

    def test_only_fresh_decks_are_candidates(self) -> None:
        stale = dict(self.ROW, last_played_at="2026-12-04T17:00:00Z")
        self.assertIsNone(self._normalize(stale, max_age_days=1))
        self.assertIsNotNone(self._normalize(stale, max_age_days=2))
        self.assertIsNone(self._normalize(dict(self.ROW, last_played_at="")))

    def test_brawl_row_lands_in_the_brawl_mode(self) -> None:
        brawl = dict(self.ROW, format="brawl", game_type="BGT_TAVERNBRAWL", peak_legend_rank=None, games=6, wins=4)
        deck = self._normalize(brawl)
        self.assertEqual(deck["format"], "Brawl")
        self.assertEqual(deck["legend_rank"], "")
        payload = hsguru_fetch._deck_to_payload(dict(deck, deck_name_source="Coin Rogue"))
        self.assertEqual(payload["_normalized_format"], "Потасовка")
        self.assertEqual(resolve_deck_mode(None, payload["format"], "Вольный"), "Потасовка")

    def test_brawl_uses_its_own_minimum_games(self) -> None:
        brawl = {"format": "Brawl", "wins": 4, "losses": 2, "total_games": 6}
        ladder = dict(brawl, format="Standard")
        with mock.patch.object(hsguru_fetch, "BRAWL_MIN_GAMES", 5), mock.patch.object(hsguru_fetch, "MIN_GAMES", 15):
            self.assertTrue(hsguru_fetch.is_publishable_deck(brawl))
            self.assertFalse(hsguru_fetch.is_publishable_deck(ladder))
            self.assertFalse(hsguru_fetch.is_publishable_deck(dict(brawl, wins=3, losses=3)))

    def test_unknown_rows_and_foreign_links_are_rejected(self) -> None:
        self.assertIsNone(self._normalize(dict(self.ROW, format="twist")))
        self.assertIsNone(self._normalize(dict(self.ROW, deck_code="not a deck")))
        deck = self._normalize(dict(self.ROW, deck_url="javascript:alert(1)", wins=99))
        self.assertEqual(deck["source_url"], "https://hsreplay.net/decks/streamers/")
        self.assertEqual((deck["wins"], deck["losses"]), (40, 0))

    def test_dataset_source_uses_the_hsreplay_normalizer(self) -> None:
        dataset = {
            "state": "ok",
            "fetched_at": "2026-12-05T17:55:00+00:00",
            "data": {"structured": {"type": "hsreplay_streamer_decks", "rows": [self.ROW, dict(self.ROW, format="x")]}},
        }
        with mock.patch.object(hs_data_api, "fetch_dataset", return_value=dataset), \
                mock.patch.object(hs_data_api, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.NOW
            decks, stats = hs_data_api.get_streamer_decks(["hsreplay_streamer_decks"])
        self.assertEqual([deck["source_site"] for deck in decks], ["hsreplay.net"])
        self.assertEqual((stats[0]["rows"], stats[0]["parsed_decks"]), (2, 1))

    def test_hsreplay_is_a_default_streamer_source(self) -> None:
        from deckview import config

        self.assertIn("hsreplay_streamer_decks", config.HS_DATA_API_STREAMER_SOURCES)


class PublishFlowTests(unittest.TestCase):
    def test_upstream_names_are_escaped_in_the_html_caption(self) -> None:
        from deckview.bot.publishing import _build_channel_caption

        caption = _build_channel_caption(
            deck_name='Rogue <a href="https://evil">x</a>',
            streamer="Tom & <b>Jerry</b>",
            wins=3,
            losses=1,
            deck_code=STANDARD_CODE,
            deck_mode="Потасовка",
        )
        self.assertNotIn("<a href", caption)
        self.assertIn("Rogue &lt;a href=&quot;https://evil&quot;&gt;x&lt;/a&gt;", caption)
        self.assertIn("Tom &amp; &lt;b&gt;Jerry&lt;/b&gt;", caption)

    def test_source_format_beats_the_rendered_mode(self) -> None:
        self.assertEqual(resolve_deck_mode(None, "Standard", "Вольный"), "Стандарт")
        self.assertEqual(resolve_deck_mode("Потасовка", "Standard", "Вольный"), "Потасовка")
        self.assertEqual(resolve_deck_mode(None, "", "Вольный"), "Вольный")
        self.assertEqual(resolve_deck_mode(None, None, None), "Стандарт")

    def test_cycle_limit_uses_the_smaller_knob(self) -> None:
        captured = {}

        def fake_select(payloads, **kwargs):
            captured["limit"] = kwargs["settings"].publish_limit
            return [], Counter()

        with mock.patch.object(hsguru_fetch, "HSGURU_PUBLISH_BATCH_LIMIT", 10), \
                mock.patch.object(hsguru_fetch, "HSGURU_STREAM_PUBLISH_LIMIT", 3), \
                mock.patch.object(hsguru_fetch, "select_feed_decks", side_effect=fake_select), \
                mock.patch.object(hsguru_fetch, "load_seen", return_value={"codes": set(), "decks": {}}), \
                mock.patch.object(hsguru_fetch, "_archetype_winrate_index", return_value={}):
            hsguru_fetch.curate_payloads([{"deck_code": STANDARD_CODE}])
            self.assertEqual(captured["limit"], 3)
            hsguru_fetch.curate_payloads([{"deck_code": STANDARD_CODE}], limit=1)
            self.assertEqual(captured["limit"], 1)

    def test_curated_payload_records_its_archetype(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            seen_path = Path(directory) / "seen.json"
            with mock.patch.object(hsguru_fetch, "_seen_path", return_value=seen_path), \
                    mock.patch.object(hsguru_fetch, "_lock_path", return_value=Path(directory) / "lock"), \
                    mock.patch.object(hsguru_fetch, "get_archetype_winrates", return_value={"Rafaam Warlock": 53.0}):
                deck = {
                    "deck_code": STANDARD_CODE,
                    "deck_name": "Рафаам Чернокнижник",
                    "deck_name_source": "Rafaam Warlock",
                    "format": "Standard",
                    "wins": 20,
                    "losses": 9,
                }
                payloads = hsguru_fetch.payloads_from_decks([deck], limit=0)
                selected, rejected = hsguru_fetch.curate_payloads(payloads, limit=None)
                self.assertEqual(len(selected), 1)
                self.assertEqual(rejected, {})
                hsguru_fetch.mark_deck_published(selected[0])
                stored = json.loads(seen_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["decks"][STANDARD_CODE]["archetype"], "rafaam warlock")
        self.assertEqual(stored["decks"][STANDARD_CODE]["format"], "Стандарт")


if __name__ == "__main__":
    unittest.main()
