"""Choose which new streamer decks reach the hs-manacost.ru deck feed.

Small samples are allowed (the feed needs volume), so quality and variety come
from other signals:

* a deck from a weak archetype is skipped unless its player is high on the
  Legend ladder;
* a deck that differs by only a few cards from one published in the last days
  is skipped, so one popular list does not fill the feed;
* each archetype gets a small daily quota, and the whole feed a daily ceiling;
* the remaining candidates are ordered by Legend rank tier and by winrate pulled
  towards the archetype average, and only the best few are published per cycle.

The module is transport-free: callers pass candidates, the publish history and
archetype winrates.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

# Winrate shrinkage strength: a deck counts as this many extra games played at
# its archetype's average winrate.
PRIOR_GAMES = 30
TOP_RANK_TIERS = (100, 500)
# Modes without a Legend ladder (Tavern Brawl) sit in the middle tier, so the
# missing rank does not starve them behind every ranked deck.
UNRANKED_MODES = frozenset({"Потасовка"})


@dataclass(frozen=True)
class CurationSettings:
    similar_days: int = 7
    max_card_diff: int = 3
    archetype_daily_limit: int = 2
    weak_winrate: float = 48.0
    weak_max_rank: int = 200
    publish_limit: int = 3  # per cycle; 0 = no limit
    daily_limit: int = 30  # all auto-published decks in 24 hours; 0 = no limit


@dataclass(frozen=True)
class PublishedDeck:
    deck_code: str
    format: str
    archetype: str
    published_at: datetime


def archetype_key(name: Any) -> str:
    """Normalize an archetype name: case, apostrophes and punctuation do not matter."""
    text = str(name or "").lower().replace("ё", "е")
    text = re.sub(r"[’'`´]", "", text)
    return re.sub(r"[^\w]+", " ", text).strip()


def _read_varint(data: bytes, offset: int) -> Tuple[int, int]:
    value = 0
    shift = 0
    while offset < len(data):
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7
    raise ValueError("truncated varint")


def deck_cards(deck_code: str) -> Optional[Counter]:
    """Return main-deck dbfId counts of a Hearthstone deckstring, or None if it is invalid."""
    code = (deck_code or "").strip()
    try:
        raw = base64.b64decode(code + "=" * (-len(code) % 4), validate=False)
        offset = 0
        for _ in range(3):  # reserved, version, format
            _, offset = _read_varint(raw, offset)
        hero_count, offset = _read_varint(raw, offset)
        for _ in range(hero_count):
            _, offset = _read_varint(raw, offset)
        cards: Counter = Counter()
        for copies in (1, 2):
            count, offset = _read_varint(raw, offset)
            for _ in range(count):
                dbf_id, offset = _read_varint(raw, offset)
                cards[dbf_id] += copies
        count, offset = _read_varint(raw, offset)
        for _ in range(count):
            dbf_id, offset = _read_varint(raw, offset)
            copies, offset = _read_varint(raw, offset)
            cards[dbf_id] += copies
    except (ValueError, binascii.Error, IndexError):
        return None
    return cards or None


def card_difference(left: Counter, right: Counter) -> int:
    """Cards that would have to change to turn the larger list into the other one."""
    size = max(sum(left.values()), sum(right.values()))
    return size - sum((left & right).values())


def legend_rank(deck: Mapping[str, Any]) -> Optional[int]:
    for key in ("legend_rank", "peak"):
        match = re.search(r"\d+", str(deck.get(key) or "").replace(",", ""))
        if match and int(match.group(0)) > 0:
            return int(match.group(0))
    return None


def deck_archetype(deck: Mapping[str, Any]) -> str:
    for key in ("_archetype_name", "archetype", "deck_name_source", "deck_name_en", "deck_name"):
        if str(deck.get(key) or "").strip():
            return archetype_key(deck[key])
    return ""


def shrunk_winrate(wins: int, losses: int, archetype_winrate: Optional[float]) -> float:
    prior = (archetype_winrate if archetype_winrate is not None else 50.0) / 100
    return (wins + PRIOR_GAMES * prior) / (wins + losses + PRIOR_GAMES) * 100


def _priority(deck: Mapping[str, Any], archetype_winrate: Optional[float]) -> Tuple[int, float, int]:
    rank = legend_rank(deck)
    tier = next((index for index, limit in enumerate(TOP_RANK_TIERS) if rank is not None and rank <= limit), len(TOP_RANK_TIERS))
    if rank is None and str(deck.get("_normalized_format") or "") in UNRANKED_MODES:
        tier = 1
    wins = int(deck.get("wins") or 0)
    losses = int(deck.get("losses") or 0)
    return (tier, -shrunk_winrate(wins, losses, archetype_winrate), -(wins + losses))


def select_feed_decks(
    candidates: Iterable[Dict[str, Any]],
    *,
    published: Iterable[PublishedDeck],
    archetype_winrates: Mapping[Tuple[str, str], float],
    settings: CurationSettings,
    now: datetime,
) -> Tuple[List[Dict[str, Any]], Counter]:
    """Pick the decks to publish now. Returns (selected, rejection reasons)."""
    recent_cutoff = now - timedelta(days=settings.similar_days)
    day_cutoff = now - timedelta(days=1)
    history: List[Tuple[str, str, Optional[Counter]]] = []
    archetype_counts: Counter = Counter()
    published_today = 0
    for item in published:
        if item.published_at >= recent_cutoff:
            history.append((item.format, item.archetype, deck_cards(item.deck_code)))
        if item.published_at >= day_cutoff:
            published_today += 1
            if item.archetype:
                archetype_counts[(item.format, item.archetype)] += 1

    def winrate_of(deck: Mapping[str, Any]) -> Optional[float]:
        return archetype_winrates.get((str(deck.get("_normalized_format") or ""), deck_archetype(deck)))

    max_items = settings.publish_limit
    if settings.daily_limit:
        room = max(0, settings.daily_limit - published_today)
        max_items = min(max_items, room) if max_items else room
    ordered = sorted(candidates, key=lambda item: _priority(item, winrate_of(item)))
    rejected: Counter = Counter()
    selected: List[Dict[str, Any]] = []
    if (settings.publish_limit or settings.daily_limit) and max_items == 0:
        rejected["daily_limit"] += len(ordered)
        return selected, rejected
    for index, deck in enumerate(ordered):
        if max_items and len(selected) >= max_items:
            rejected["cycle_limit"] += len(ordered) - index
            break
        fmt = str(deck.get("_normalized_format") or "")
        archetype = deck_archetype(deck)
        winrate = winrate_of(deck)
        rank = legend_rank(deck)

        if winrate is not None and winrate < settings.weak_winrate and (rank is None or rank > settings.weak_max_rank):
            rejected["weak_archetype"] += 1
            continue

        cards = deck_cards(str(deck.get("deck_code") or ""))
        if cards is not None and settings.similar_days > 0 and any(
            other_cards is not None
            and other_format == fmt
            and card_difference(cards, other_cards) <= settings.max_card_diff
            for other_format, _, other_cards in history
        ):
            rejected["similar_recent"] += 1
            continue

        if settings.archetype_daily_limit and archetype and archetype_counts[(fmt, archetype)] >= settings.archetype_daily_limit:
            rejected["archetype_daily_limit"] += 1
            continue

        deck["_archetype_key"] = archetype
        selected.append(deck)
        history.append((fmt, archetype, cards))
        if archetype:
            archetype_counts[(fmt, archetype)] += 1

    return selected, rejected
