# Deckview Changelog

## Unreleased

- HSReplay decks send the streamer's Twitch login to the site
  (`twitch_login` in `manacost/v1/deck-meta`), so the deck card links the
  Twitch channel. Only a valid login (4–25 of `a-z0-9_`) is sent.
- HSReplay streamer decks are a new feed source
  (`hsreplay_streamer_decks` in `HS_DATA_API_STREAMER_SOURCES`): Standard and
  Wild ranked decks that peaked in Legend top 1000 and every Tavern Brawl deck,
  only when played in the last `HS_DATA_API_STREAMER_STREAM_DAYS` (1) days, so
  older lists are not backfilled. They go through the same curation and dedupe
  by deck code with HSGuru, and link to the HSReplay deck page.
- Tavern Brawl decks publish to the «Потасовка» mode (format `Brawl`) and need
  more than `HSGURU_BRAWL_MIN_GAMES` (5) games instead of the ladder's 15. Having
  no Legend rank, they rank with top-500 decks in curation instead of last.
- Deck and streamer names are HTML-escaped in the Telegram channel caption.
- More unique decks reach the feed: up to 60 a day (`HSGURU_DAILY_PUBLISH_LIMIT`,
  was 30) and 3 per archetype a day (`HSGURU_ARCHETYPE_DAILY_LIMIT`, was 2). The
  7-day near-copy filter is unchanged.
- The site deck feed now reads the full HSGuru streamer store
  (`/v1/hsguru/streamer-decks`, refreshed every five minutes). It used to read
  the 60-minute snapshot refreshed every three hours. The snapshot remains the
  fallback, and `HS_DATA_API_STREAMER_STREAM=0` turns the new source off.
- New decks are curated by `deckview.services.feed_curation`:
  - a weak archetype (under 48% on HSGuru) needs a top-200 Legend peak;
  - a deck within 3 cards of one published in the last 7 days is skipped;
  - at most 2 decks per archetype a day, 3 per cycle and 30 a day.
  Small samples remain allowed. `cache/hsguru_seen.json` now records each
  deck's archetype.
- The publish mode prefers the source format (Standard/Wild) over the
  renderer's card-base guess, which had labelled Standard decks as Вольный.

- Upload a lighter q85 4:2:0 copy of each new deck render to Telegram
  (~39% smaller on the Reno fixtures); the q92 artifact stays for the render
  cache and downloads. New `telegram_photo_ms` perf field.
- Stopped decoding the Rust JPEG back into pixels on every render; the PIL
  image is now opened lazily (~20 ms saved per render).
- Deck render errors no longer show exception text or `BATTLE_NET_TOKEN` to
  users; the bot and worker share three plain messages from
  `deckview.services.deck_errors`.
- RQ timeouts and stops now replace the "Собираю колоду" status instead of
  leaving it forever.
- Private chats get a hint when a message has no deck code; quoted codes are
  recognised and short `AA…` words in groups no longer trigger renders.
- `/health` is listed only in admin chats and admin `/help`; `/start` in
  groups greets the sender instead of "None".

- Fixed Telegram download buttons expiring with the two-hour temporary render
  directory: new buttons resolve immutable cached artifacts, while existing
  buttons can recover the photo already stored by Telegram.
- Added versioned, immutable 720px WebP preview derivatives for API deck
  renders while preserving the original JPEG for downloads and lightboxes.
- Backfilled previews on warm API cache hits without adding decode work to the
  Telegram render path.
- Added atomic concurrent publication, corrupt-preview recovery, path
  validation, cache telemetry fields, long-lived nginx caching, and regression
  coverage for preview generation and API responses.
