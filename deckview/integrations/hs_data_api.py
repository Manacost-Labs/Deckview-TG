"""
Client and normalizers for https://api.hs-manacost.ru datasets.

The API is backed by github.com/Zulut30/hearthstone-parses and gives us cached
HSGuru/MetaStats/Hearthstone-Decks data without making Deckview fight
Cloudflare on every bot request.
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterable, List, Optional

from deckview.config import (
    HS_DATA_API_BASE_URL,
    HS_DATA_API_DECK_INDEX_SOURCES,
    HS_DATA_API_ENABLED,
    HS_DATA_API_META_STANDARD_SOURCE,
    HS_DATA_API_META_WILD_SOURCE,
    HS_DATA_API_STREAMER_SOURCES,
    HS_DATA_API_STREAMER_STREAM,
    HS_DATA_API_STREAMER_STREAM_DAYS,
    HS_DATA_API_STREAMER_STREAM_MAX_RANK,
    HS_DATA_API_STREAMER_STREAM_MAX_ROWS,
    HS_DATA_API_TIMEOUT,
    HS_DATA_API_USER_AGENT,
)


class HSDataAPIError(RuntimeError):
    pass


_CACHE_TTL = 900
# The legacy 60-minute snapshot dataset; with HS_DATA_API_STREAMER_STREAM this id
# reads the full streamer store instead.
STREAMER_SNAPSHOT_SOURCE_ID = "hsguru_streamer_decks_legend_1000"
STREAMER_STREAM_PAGE_SIZE = 200
_STREAM_FORMATS = {"standard": "Standard", "wild": "Wild"}
# HSReplay Streamer Decks dataset (Data API source ``hsreplay_streamer_decks``):
# Standard/Wild ranked decks that peaked in Legend top 1000 and every Tavern
# Brawl deck. Brawl gets its own format so it lands in the «Потасовка» mode.
HSREPLAY_STREAMER_STRUCTURED_TYPE = "hsreplay_streamer_decks"
_HSREPLAY_FORMATS = {"standard": "Standard", "wild": "Wild", "brawl": "Brawl"}
_dataset_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}
_archetype_winrate_cache: Dict[str, tuple[float, Dict[str, float]]] = {}
_db_decks_cache: Dict[tuple[str, str, str, str, int], tuple[float, List[Dict[str, Any]]]] = {}
_ARCHETYPE_DICT_TTL = 60.0
_ARCHETYPE_DICT_ERROR_BACKOFF = 15.0
_ARCHETYPE_MAX_BATCH = 1000
_ARCHETYPE_MAX_NAME_LEN = 180
_archetype_dict_lock = threading.Lock()
_archetype_dict_generation = 0
_archetype_dict_cache: Optional[tuple[float, str, Dict[str, Any]]] = None


class _PreserveMethodRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow HTTP 307/308 redirects on POST without downgrading method or dropping body."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code in (307, 308):
            new_headers = {
                k: v for k, v in req.header_items()
                if k.lower() not in ("host", "content-length")
            }
            return urllib.request.Request(
                newurl,
                data=req.data,
                headers=new_headers,
                origin_req_host=req.origin_req_host,
                unverifiable=True,
                method=req.get_method(),
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_redirect_opener = urllib.request.build_opener(_PreserveMethodRedirectHandler())
_deck_code_re = re.compile(r"\bAAE[A-Za-z0-9+/]{40,}={0,3}")
_twitch_login_re = re.compile(r"^[a-z0-9_]{4,25}$")


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    match = re.search(r"-?\d[\d\s,\xa0]*", text)
    if not match:
        return default
    try:
        return int(re.sub(r"[\s,\xa0]", "", match.group(0)))
    except ValueError:
        return default


def _first_text(row: Dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _dataset_url(source_id: str) -> str:
    quoted = urllib.parse.quote(source_id.strip(), safe="")
    return f"{HS_DATA_API_BASE_URL}/datasets/{quoted}"


def _api_url(path: str, params: Optional[Dict[str, Any]] = None) -> str:
    url = f"{HS_DATA_API_BASE_URL}/{path.lstrip('/')}"
    if not params:
        return url
    clean_params = {
        key: value
        for key, value in params.items()
        if value is not None and str(value).strip() != ""
    }
    if not clean_params:
        return url
    return f"{url}?{urllib.parse.urlencode(clean_params)}"


def fetch_dataset(source_id: str, *, use_cache: bool = True) -> Dict[str, Any]:
    """Fetch one cached JSON dataset from the public data API."""
    if not HS_DATA_API_ENABLED:
        raise HSDataAPIError("HS Data API is disabled")
    source_id = (source_id or "").strip()
    if not source_id:
        raise HSDataAPIError("empty source_id")

    now = time.monotonic()
    cached = _dataset_cache.get(source_id)
    if use_cache and cached and now - cached[0] < _CACHE_TTL:
        return cached[1]

    request = urllib.request.Request(
        _dataset_url(source_id),
        headers={
            "Accept": "application/json",
            "User-Agent": HS_DATA_API_USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=HS_DATA_API_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        snippet = e.read(240).decode("utf-8", "replace").replace("\n", " ").strip()
        raise HSDataAPIError(f"{source_id} HTTP {e.code}: {snippet}") from e
    except Exception as e:
        raise HSDataAPIError(f"{source_id}: {e}") from e

    if not isinstance(payload, dict):
        raise HSDataAPIError(f"{source_id}: non-object JSON payload")
    _dataset_cache[source_id] = (now, payload)
    return payload


def _fetch_api_json(path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not HS_DATA_API_ENABLED:
        raise HSDataAPIError("HS Data API is disabled")
    request = urllib.request.Request(
        _api_url(path, params),
        headers={
            "Accept": "application/json",
            "User-Agent": HS_DATA_API_USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=HS_DATA_API_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        snippet = e.read(240).decode("utf-8", "replace").replace("\n", " ").strip()
        raise HSDataAPIError(f"{path} HTTP {e.code}: {snippet}") from e
    except Exception as e:
        raise HSDataAPIError(f"{path}: {e}") from e
    if not isinstance(payload, dict):
        raise HSDataAPIError(f"{path}: non-object JSON payload")
    return payload


def get_db_decks(
    *,
    q: str = "",
    format_name: str = "",
    class_name: str = "",
    source_id: str = "",
    limit: int = 20,
    use_cache: bool = True,
) -> List[Dict[str, Any]]:
    """Search the API's SQL-backed deck table."""
    if not HS_DATA_API_ENABLED:
        raise HSDataAPIError("HS Data API is disabled")

    q = (q or "").strip()
    format_name = (format_name or "").strip()
    class_name = (class_name or "").strip()
    source_id = (source_id or "").strip()
    limit = max(1, min(int(limit or 20), 200))
    cache_key = (q.lower(), format_name.lower(), class_name.lower(), source_id.lower(), limit)

    now = time.monotonic()
    cached = _db_decks_cache.get(cache_key)
    if use_cache and cached and now - cached[0] < _CACHE_TTL:
        return cached[1]

    request = urllib.request.Request(
        _api_url(
            "/api/db/decks",
            {
                "q": q,
                "format_name": format_name,
                "class_name": class_name,
                "source_id": source_id,
                "limit": limit,
            },
        ),
        headers={
            "Accept": "application/json",
            "User-Agent": HS_DATA_API_USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=HS_DATA_API_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        snippet = e.read(240).decode("utf-8", "replace").replace("\n", " ").strip()
        raise HSDataAPIError(f"db decks HTTP {e.code}: {snippet}") from e
    except Exception as e:
        raise HSDataAPIError(f"db decks: {e}") from e

    rows = payload.get("decks") if isinstance(payload, dict) else None
    result = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    _db_decks_cache[cache_key] = (now, result)
    return result


def _structured(dataset: Dict[str, Any]) -> Dict[str, Any]:
    data = dataset.get("data") if isinstance(dataset, dict) else None
    structured = data.get("structured") if isinstance(data, dict) else None
    return structured if isinstance(structured, dict) else {}


def _source_url(dataset: Dict[str, Any]) -> str:
    data = dataset.get("data") if isinstance(dataset, dict) else None
    for container in (data, dataset):
        if not isinstance(container, dict):
            continue
        for key in ("final_url", "fetch_url", "url"):
            value = container.get(key)
            if value:
                return str(value)
    return ""


def _extract_deck_code(*values: Any) -> str:
    for value in values:
        if not value:
            continue
        match = _deck_code_re.search(str(value))
        if match:
            return match.group(0)
    return ""


def _extract_deck_name(deck_blob: str, deck_code: str) -> str:
    text = (deck_blob or "").strip()
    if not text:
        return ""

    name = ""
    if "###" in text:
        tail = text.split("###", 1)[1].strip()
        code_pos = tail.find(deck_code) if deck_code else -1
        if code_pos > 0:
            name = tail[:code_pos].strip()
        elif "#" in tail:
            name = tail.split("#", 1)[0].strip()
        else:
            name = tail.strip()

    if not name:
        cleaned = _deck_code_re.sub(" ", text)
        cleaned = cleaned.replace("###", " ").strip()
        if "#" in cleaned:
            cleaned = cleaned.split("#", 1)[0].strip()
        name = cleaned

    name = re.sub(r"\s+", " ", name).strip(" -#")
    return name[:90] if name else ""


def _parse_win_loss(value: str) -> tuple[int, int]:
    match = re.search(r"(\d+)\s*[-–]\s*(\d+)", value or "")
    if not match:
        return 0, 0
    return int(match.group(1)), int(match.group(2))


def _extract_legend_rank(value: str) -> str:
    match = re.search(r"\d+", (value or "").replace(",", ""))
    return match.group(0) if match else ""


def normalize_streamer_row(
    row: Dict[str, Any],
    *,
    source_id: str,
    dataset: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Normalize an HSGuru streamer-decks API row into Deckview's deck shape."""
    if not isinstance(row, dict):
        return None
    deck_blob = _first_text(row, "Deck", "deck", "title")
    deck_code = _extract_deck_code(deck_blob, row.get("deck_code"), row.get("code"))
    if not deck_code:
        return None

    deck_name_en = _first_text(row, "deck_name", "name", "Archetype", "archetype")
    if not deck_name_en:
        deck_name_en = _extract_deck_name(deck_blob, deck_code)
    if not deck_name_en:
        deck_name_en = "Deck"

    win_loss = _first_text(row, "Win - Loss", "win_loss", "score", "Score")
    wins, losses = _parse_win_loss(win_loss)
    peak = _first_text(row, "Peak", "peak", "rank", "Rank")

    return {
        "deck_code": deck_code,
        "deck_name": deck_name_en,
        "deck_name_en": deck_name_en,
        "streamer": _first_text(row, "Streamer", "streamer", "player", "Player"),
        "format": _first_text(row, "Format", "format"),
        "wins": wins,
        "losses": losses,
        "total_games": wins + losses,
        "peak": peak,
        "latest": _first_text(row, "Latest", "latest"),
        "worst": _first_text(row, "Worst", "worst"),
        "legend_rank": _extract_legend_rank(peak),
        "last_played": _first_text(row, "Last Played", "last_played"),
        "source_id": source_id,
        "source_url": _source_url(dataset),
        "source_fetched_at": str(dataset.get("fetched_at") or ""),
    }


def normalize_hearthstone_decks_row(
    row: Dict[str, Any],
    *,
    source_id: str,
    dataset: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Normalize a hearthstone-decks.net top legend row into Deckview's deck shape."""
    if not isinstance(row, dict):
        return None
    deck_code = _extract_deck_code(row.get("deck_code"), row.get("code"), row.get("Deck"))
    if not deck_code:
        return None

    title = _first_text(row, "title", "Title")
    deck_name = _first_text(row, "archetype", "archetype_name", "deck_name", "name")
    if not deck_name and title:
        deck_name = re.sub(r"\s+#\d+\s+Legend.*$", "", title).strip()
        deck_name = re.sub(r"\s+\(Score:.*?\)\s*$", "", deck_name).strip()
    if not deck_name:
        deck_name = "Deck"

    score = _first_text(row, "score", "Score")
    if not score and title:
        match = re.search(r"Score:\s*([0-9]+\s*[-–]\s*[0-9]+)", title)
        score = match.group(1) if match else ""
    wins, losses = _parse_win_loss(score)
    total = wins + losses
    winrate = f"{wins / total * 100:.1f}%" if total else ""
    rank = _first_text(row, "rank", "Rank")

    return {
        "deck_code": deck_code,
        "deck_name": deck_name,
        "deck_name_en": deck_name,
        "streamer": _first_text(row, "player", "Player"),
        "player": _first_text(row, "player", "Player"),
        "format": _first_text(row, "format", "Format"),
        "wins": wins,
        "losses": losses,
        "total_games": total,
        "winrate": winrate,
        "peak": rank,
        "latest": "",
        "worst": "",
        "legend_rank": _extract_legend_rank(rank),
        "last_played": _first_text(row, "date", "Date"),
        "source_id": source_id,
        "source_site": "hearthstone-decks.net",
        "source_url": _first_text(row, "url", "URL") or _source_url(dataset),
        "source_fetched_at": str(dataset.get("fetched_at") or ""),
    }


def _parse_utc(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def normalize_hsreplay_streamer_row(
    row: Dict[str, Any],
    *,
    source_id: str,
    dataset: Dict[str, Any],
    now: Optional[datetime] = None,
    max_age_days: int = HS_DATA_API_STREAMER_STREAM_DAYS,
) -> Optional[Dict[str, Any]]:
    """Normalize an HSReplay streamer-deck row; only decks played in the last days."""
    if not isinstance(row, dict):
        return None
    deck_code = _extract_deck_code(row.get("deck_code"))
    deck_format = _HSREPLAY_FORMATS.get(str(row.get("format") or "").strip().lower(), "")
    if not deck_code or not deck_format:
        return None
    played_at = _parse_utc(row.get("last_played_at"))
    now = now or datetime.now(timezone.utc)
    if played_at is None or played_at < now - timedelta(days=max(1, max_age_days)):
        return None

    archetype = _first_text(row, "archetype")
    games = max(0, _safe_int(row.get("games")))
    wins = min(games, max(0, _safe_int(row.get("wins"))))
    losses = games - wins

    def rank_text(key: str) -> str:
        value = _safe_int(row.get(key))
        return str(value) if value > 0 else ""

    source_url = _first_text(row, "deck_url")
    if not source_url.startswith("https://hsreplay.net/"):
        source_url = "https://hsreplay.net/decks/streamers/"
    twitch_login = _first_text(row, "streamer_login").lower()
    return {
        "deck_code": deck_code,
        "deck_name": archetype or "Deck",
        "deck_name_en": archetype or "Deck",
        "archetype": archetype,
        "streamer": _first_text(row, "streamer", "streamer_login"),
        "format": deck_format,
        "wins": wins,
        "losses": losses,
        "total_games": games,
        "peak": rank_text("peak_legend_rank"),
        "latest": rank_text("latest_legend_rank"),
        "worst": rank_text("worst_legend_rank"),
        "legend_rank": rank_text("peak_legend_rank"),
        "last_played": _first_text(row, "last_played_at"),
        "source_id": source_id,
        "source_site": "hsreplay.net",
        "source_url": source_url,
        "source_fetched_at": str(dataset.get("fetched_at") or ""),
        "twitch_login": twitch_login if _twitch_login_re.match(twitch_login) else "",
    }


def normalize_streamer_stream_row(row: Dict[str, Any], *, fetched_at: str = "") -> Optional[Dict[str, Any]]:
    """Normalize a /v1/hsguru/streamer-decks row into Deckview's deck shape."""
    if not isinstance(row, dict):
        return None
    deck_code = _extract_deck_code(row.get("deck_code"))
    if not deck_code:
        return None
    archetype = _first_text(row, "archetype")
    wins = max(0, _safe_int(row.get("wins")))
    losses = max(0, _safe_int(row.get("losses")))
    streamer = row.get("streamer") if isinstance(row.get("streamer"), dict) else {}
    streamer_name = _first_text(streamer, "display_name", "slug")

    def rank_text(key: str) -> str:
        value = _safe_int(row.get(key))
        return str(value) if value > 0 else ""

    return {
        "deck_code": deck_code,
        "deck_name": archetype or "Deck",
        "deck_name_en": archetype or "Deck",
        "archetype": archetype,
        "streamer": streamer_name,
        "format": _STREAM_FORMATS.get(str(row.get("format") or "").strip().lower(), ""),
        "wins": wins,
        "losses": losses,
        "total_games": wins + losses,
        "peak": rank_text("peak_rank"),
        "latest": rank_text("latest_rank"),
        "worst": rank_text("worst_rank"),
        "legend_rank": rank_text("peak_rank"),
        "last_played": _first_text(row, "last_played_at"),
        "source_id": "hsguru_streamers",
        "source_url": _first_text(row, "hsguru_url") or "https://www.hsguru.com/streamer-decks",
        "source_fetched_at": fetched_at,
    }


def get_streamer_stream_decks() -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Read every streamer deck played in the last days from the Data API store."""
    rows: List[Dict[str, Any]] = []
    meta: Dict[str, Any] = {}
    offset = 0
    max_pages = -(-HS_DATA_API_STREAMER_STREAM_MAX_ROWS // STREAMER_STREAM_PAGE_SIZE)
    for _ in range(max_pages):
        payload = _fetch_api_json(
            "/v1/hsguru/streamer-decks",
            {
                "days": HS_DATA_API_STREAMER_STREAM_DAYS,
                "max_rank": HS_DATA_API_STREAMER_STREAM_MAX_RANK or None,
                "limit": STREAMER_STREAM_PAGE_SIZE,
                "offset": offset,
            },
        )
        page = payload.get("data")
        if not isinstance(page, list):
            raise HSDataAPIError("/v1/hsguru/streamer-decks: no data list")
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        rows.extend(row for row in page if isinstance(row, dict))
        if len(page) < STREAMER_STREAM_PAGE_SIZE:
            break
        offset += STREAMER_STREAM_PAGE_SIZE

    fetched_at = str(meta.get("fetched_at") or "")
    decks = [deck for deck in (normalize_streamer_stream_row(row, fetched_at=fetched_at) for row in rows) if deck]
    stats = {
        "source_id": "hsguru_streamers",
        "type": "streamer_stream",
        "state": "stale" if meta.get("stale") else "ok",
        "fetched_at": fetched_at,
        "rows": len(rows),
        "parsed_decks": len(decks),
    }
    return decks, stats


def get_archetype_winrates(format_name: str, *, min_games: int = 1000) -> Dict[str, float]:
    """Archetype name -> winrate (%) for the current patch, all ranks, from HSGuru."""
    format_name = (format_name or "").strip().lower()
    now = time.monotonic()
    cached = _archetype_winrate_cache.get(format_name)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1]

    result: Dict[str, float] = {}
    offset = 0
    for _ in range(20):
        payload = _fetch_api_json(
            "/v1/hsguru/archetypes",
            {"format": format_name, "min_games": min_games, "limit": 200, "offset": offset},
        )
        page = payload.get("data")
        if not isinstance(page, list):
            break
        for row in page:
            if not isinstance(row, dict) or not row.get("archetype"):
                continue
            try:
                result[str(row["archetype"])] = float(row.get("winrate"))
            except (TypeError, ValueError):
                continue
        if len(page) < 200:
            break
        offset += 200

    _archetype_winrate_cache[format_name] = (now, result)
    return result


def _dedupe_by_code(decks: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    ordered: List[str] = []
    by_code: Dict[str, Dict[str, Any]] = {}
    for deck in decks:
        code = (deck.get("deck_code") or "").strip()
        if not code:
            continue
        if code not in by_code:
            ordered.append(code)
            by_code[code] = deck
            continue
        current = by_code[code]
        new_score = int(deck.get("total_games") or 0), int(bool(deck.get("streamer"))), int(bool(deck.get("format")))
        old_score = int(current.get("total_games") or 0), int(bool(current.get("streamer"))), int(bool(current.get("format")))
        if new_score > old_score:
            by_code[code] = deck
    return [by_code[code] for code in ordered]


def get_streamer_decks(source_ids: Optional[Iterable[str]] = None) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return normalized publishable-source decks plus per-source stats."""
    sources = tuple(source_ids or HS_DATA_API_STREAMER_SOURCES)
    decks: List[Dict[str, Any]] = []
    stats: List[Dict[str, Any]] = []
    errors: List[str] = []

    for source_id in sources:
        if source_id == STREAMER_SNAPSHOT_SOURCE_ID and HS_DATA_API_STREAMER_STREAM:
            try:
                parsed, stream_stats = get_streamer_stream_decks()
                if not parsed:
                    raise HSDataAPIError("streamer stream returned no decks")
                decks.extend(parsed)
                stats.append(stream_stats)
                continue
            except Exception as e:
                # Fall back to the snapshot dataset below.
                stats.append({"source_id": "hsguru_streamers", "error": str(e)[:300]})
        try:
            dataset = fetch_dataset(source_id)
            structured = _structured(dataset)
            stype = structured.get("type")
            rows = structured.get("rows") or structured.get("decks") or []
            if not isinstance(rows, list):
                rows = []
            if stype == "hearthstone_decks":
                normalizer = normalize_hearthstone_decks_row
            elif stype == HSREPLAY_STREAMER_STRUCTURED_TYPE:
                normalizer = normalize_hsreplay_streamer_row
            else:
                normalizer = normalize_streamer_row
            parsed = [deck for deck in (normalizer(row, source_id=source_id, dataset=dataset) for row in rows) if deck]
            decks.extend(parsed)
            stats.append({
                "source_id": source_id,
                "type": stype,
                "state": dataset.get("state"),
                "fetched_at": dataset.get("fetched_at"),
                "backend": dataset.get("backend"),
                "rows": len(rows),
                "parsed_decks": len(parsed),
            })
        except Exception as e:
            errors.append(f"{source_id}: {e}")
            stats.append({"source_id": source_id, "error": str(e)[:300]})

    unique = _dedupe_by_code(decks)
    if not unique and errors:
        raise HSDataAPIError("; ".join(errors))
    return unique, stats


def get_meta_strategies(format_id: int) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    source_id = HS_DATA_API_META_STANDARD_SOURCE if int(format_id) == 1 else HS_DATA_API_META_WILD_SOURCE
    dataset = fetch_dataset(source_id)
    structured = _structured(dataset)
    rows = structured.get("strategies") or structured.get("rows") or []
    if not isinstance(rows, list):
        rows = []
    stats = {
        "source_id": source_id,
        "state": dataset.get("state"),
        "fetched_at": dataset.get("fetched_at"),
        "backend": dataset.get("backend"),
        "rows": len(rows),
    }
    return [row for row in rows if isinstance(row, dict)], stats


def _add_index_value(index: Dict[str, str], name: Any, code: str) -> None:
    if not name or not code:
        return
    key = re.sub(r"\s+", " ", str(name).strip().lower())
    if len(key) >= 3 and key not in index:
        index[key] = code


def build_deck_code_index(source_ids: Optional[Iterable[str]] = None) -> Dict[str, str]:
    """Build {english archetype/title lower-case: deck_code} from API datasets."""
    sources = tuple(source_ids or HS_DATA_API_DECK_INDEX_SOURCES)
    index: Dict[str, str] = {}
    for source_id in sources:
        try:
            dataset = fetch_dataset(source_id)
            structured = _structured(dataset)
        except Exception as e:
            print(f"[HS Data API] deck index source {source_id} failed: {e}")
            continue

        stype = structured.get("type")
        rows: List[Any] = []
        if stype == "metastats_decks":
            rows = structured.get("decks") or []
        elif stype == "hearthstone_decks":
            rows = structured.get("decks") or []
        elif stype == "streamer_decks":
            rows = structured.get("rows") or []

        for row in rows:
            if not isinstance(row, dict):
                continue
            if stype == "streamer_decks":
                deck_blob = _first_text(row, "Deck", "deck")
                code = _extract_deck_code(deck_blob, row.get("deck_code"), row.get("code"))
                name = _extract_deck_name(deck_blob, code)
                _add_index_value(index, name, code)
                continue

            code = _extract_deck_code(row.get("deck_code"), row.get("code"), row.get("Deck"))
            _add_index_value(index, row.get("archetype_name"), code)
            _add_index_value(index, row.get("archetype"), code)
            title = row.get("title")
            _add_index_value(index, title, code)
            if title:
                _add_index_value(index, re.sub(r"#\d+.*$", "", str(title)).strip(), code)
                _add_index_value(index, re.sub(r"\s+#\d+\s+Legend.*$", "", str(title)).strip(), code)
    return index


def parse_popularity(value: Any) -> tuple[str, int]:
    text = str(value or "").strip()
    popularity = ""
    game_count = 0
    match_pop = re.match(r"([\d.]+%)", text)
    if match_pop:
        popularity = match_pop.group(1)
    match_games = re.search(r"\(([\d\s,\xa0]+)\)", text)
    if match_games:
        game_count = _safe_int(match_games.group(1))
    return popularity, game_count


def invalidate_archetype_dictionary_cache() -> None:
    global _archetype_dict_cache, _archetype_dict_generation
    with _archetype_dict_lock:
        _archetype_dict_generation += 1
        _archetype_dict_cache = None


def fetch_archetype_dictionary(*, use_cache: bool = True, timeout: float = 5.0) -> Dict[str, Any]:
    """Fetch the unified archetype translation dictionary from api.kolodahearthstone.com."""
    global _archetype_dict_cache
    if not HS_DATA_API_ENABLED:
        raise HSDataAPIError("HS Data API is disabled")

    now = time.monotonic()
    cached_etag = ""
    cached_payload: Optional[Dict[str, Any]] = None
    with _archetype_dict_lock:
        generation = _archetype_dict_generation
        if use_cache and _archetype_dict_cache is not None:
            fetched_at, cached_etag, cached_payload = _archetype_dict_cache
            if now - fetched_at < _ARCHETYPE_DICT_TTL:
                return cached_payload

    headers = {
        "Accept": "application/json",
        "User-Agent": HS_DATA_API_USER_AGENT,
    }
    if use_cache and cached_etag:
        headers["If-None-Match"] = cached_etag

    request = urllib.request.Request(
        _api_url("translate/archetype/dictionary"),
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=min(timeout, HS_DATA_API_TIMEOUT)) as response:
            etag = response.headers.get("ETag") or ""
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            if e.code == 304 and use_cache and cached_payload is not None:
                with _archetype_dict_lock:
                    if generation == _archetype_dict_generation:
                        _archetype_dict_cache = (time.monotonic(), cached_etag, cached_payload)
                return cached_payload
            if use_cache and cached_payload is not None:
                with _archetype_dict_lock:
                    if generation == _archetype_dict_generation:
                        backoff_at = time.monotonic() - _ARCHETYPE_DICT_TTL + _ARCHETYPE_DICT_ERROR_BACKOFF
                        _archetype_dict_cache = (backoff_at, cached_etag, cached_payload)
                return cached_payload
            snippet = e.read(240).decode("utf-8", "replace").replace("\n", " ").strip()
            raise HSDataAPIError(f"translate/archetype/dictionary HTTP {e.code}: {snippet}") from e
        finally:
            e.close()
    except Exception as e:
        if use_cache and cached_payload is not None:
            with _archetype_dict_lock:
                if generation == _archetype_dict_generation:
                    backoff_at = time.monotonic() - _ARCHETYPE_DICT_TTL + _ARCHETYPE_DICT_ERROR_BACKOFF
                    _archetype_dict_cache = (backoff_at, cached_etag, cached_payload)
            return cached_payload
        raise HSDataAPIError(f"translate/archetype/dictionary: {e}") from e

    if not isinstance(payload, dict):
        raise HSDataAPIError("translate/archetype/dictionary: non-object JSON payload")
    with _archetype_dict_lock:
        if generation == _archetype_dict_generation:
            _archetype_dict_cache = (time.monotonic(), etag, payload)
    return payload


def translate_archetype_batch(
    names: List[str],
    *,
    mode: str = "layered",
    disambiguate: bool = False,
    timeout: float = 5.0,
) -> List[Dict[str, Any]]:
    """Translate a list of English archetype names via /translate/archetype/batch."""
    if not HS_DATA_API_ENABLED:
        raise HSDataAPIError("HS Data API is disabled")
    clean = [str(n or "").strip() for n in names if str(n or "").strip()]
    if not clean:
        return []
    if len(clean) > _ARCHETYPE_MAX_BATCH:
        raise HSDataAPIError(f"at most {_ARCHETYPE_MAX_BATCH} names allowed")
    if any(len(item) > _ARCHETYPE_MAX_NAME_LEN for item in clean):
        raise HSDataAPIError(f"archetype name exceeds {_ARCHETYPE_MAX_NAME_LEN} chars")
    body = json.dumps(
        {"names": clean, "mode": mode, "disambiguate": disambiguate},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        _api_url("translate/archetype/batch"),
        data=body,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": HS_DATA_API_USER_AGENT,
        },
    )
    try:
        with _redirect_opener.open(request, timeout=min(timeout, HS_DATA_API_TIMEOUT)) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            snippet = e.read(240).decode("utf-8", "replace").replace("\n", " ").strip()
            raise HSDataAPIError(f"translate/archetype/batch HTTP {e.code}: {snippet}") from e
        finally:
            e.close()
    except Exception as e:
        raise HSDataAPIError(f"translate/archetype/batch: {e}") from e

    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise HSDataAPIError("translate/archetype/batch: missing items list")
    return [row for row in items if isinstance(row, dict)]
