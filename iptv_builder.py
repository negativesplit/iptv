#!/usr/bin/env python3
"""
IPTV Playlist Generator for the iptv-org database.

Reads a hand-picked list of channel IDs (CHANNEL_IDS below), looks up their
current stream URLs in iptv-org's API, and writes a single M3U playlist.

Uses only the Python standard library, so no requirements.txt is needed.

Channel ID format (copy it from https://iptv-org.github.io):
    "AlJazeera.qa@English"   -> that specific feed of the channel
    "AlJazeera.qa"           -> every feed of the channel
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

# ============================================================
# CONFIGURATION — edit these to customise your playlist
# ============================================================

# Add or remove channels here. One ID per line, quoted, trailing comma.
# Order here = order in the playlist.
CHANNEL_IDS: list[str] = [
    "AlJazeera.qa@English",
    "AsianFoodNetwork.sg@Vietnam",
    "CookingChannel.us@SD",
    "BBCNews.uk@Africa",
    "CGTN.cn@SD",
    "CGTNDocumentary.cn@SD",
    "CNA.sg@SD",
    "CNAInternational.sg@SD",
    "HistoryAsia.us@SD",
    "CNNInternational.us@Europe",
    "CNNInternational.us@NorthAmerica",
    "CNNOriginals.us@SD",
    "DW.de@English",
    "EntertainmentTonight.us@SD",
    "FoodNetwork.us@East",
    "TheJamieOliverChannel.us@SD",
    "TheGrahamNortonShow.uk@SD",
    "INTRAVEL.nl@Philippines",
    "MyDestinationTV.us@SD",
    "HGTV.nz@SD",
    "FoodFood.in@SD",
    "Tastemade.us@US",
    "AmericasTestKitchen.us@SD",
    "GordonRamsaysHellsKitchen.us@SD",
    "CookingPanda.us@SD",
]

# Group shown in your media client. Set to None to use each feed's broadcast area.
GROUP_TITLE: str | None = "Personal"

# How many stream URLs to keep per feed (best quality first).
# 1 = one entry per channel. 2+ = extra entries act as manual fallbacks.
MAX_STREAMS_PER_FEED = 1

# Language filter (ISO 639-3), only used with --by-language.
DEFAULT_LANG = "eng"

DEFAULT_OUTPUT = "playlist.m3u"

BASE_DB = "https://raw.githubusercontent.com/iptv-org/database/master/data"
DEFAULT_FEEDS_URL = f"{BASE_DB}/feeds.csv"
DEFAULT_CHANNELS_URL = f"{BASE_DB}/channels.csv"
DEFAULT_LOGOS_URL = f"{BASE_DB}/logos.csv"
DEFAULT_STREAMS_URL = "https://iptv-org.github.io/api/streams.json"

REQUEST_TIMEOUT = 30  # seconds
RETRIES = 3

# ============================================================

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
log = logging.getLogger("iptv_builder")
IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"


class BuildError(Exception):
    """Fatal problem: the playlist must NOT be considered updated."""


def fetch_text(url: str) -> str:
    """Download a URL (http(s):// or file://) with timeout and retries."""
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (compatible; PlaylistGenerator/3.0)"}
    )
    last: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                return resp.read().decode("utf-8-sig")
        except Exception as exc:  # noqa: BLE001
            last = exc
            log.warning("Attempt %d/%d failed for %s: %s", attempt, RETRIES, url, exc)
            if attempt < RETRIES:
                time.sleep(2 * attempt)
    raise BuildError(f"Could not download {url}: {last}")


def fetch_csv(url: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(fetch_text(url))))


def fetch_json(url: str):
    try:
        return json.loads(fetch_text(url))
    except json.JSONDecodeError as exc:
        raise BuildError(f"{url} did not return valid JSON: {exc}") from exc


def parse_targets(ids: list[str]) -> list[tuple[str, str]]:
    """'Chan.us@Feed' -> ('Chan.us', 'Feed'); 'Chan.us' -> ('Chan.us', '')."""
    targets: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in ids:
        raw = raw.strip()
        if not raw or raw.startswith("#"):
            continue
        channel, _, feed = raw.partition("@")
        key = (channel.strip(), feed.strip())
        if key not in seen:
            seen.add(key)
            targets.append(key)
    return targets


def quality_rank(q: str | None) -> int:
    m = re.search(r"(\d{3,4})", q or "")
    return int(m.group(1)) if m else 0


def clean(value: object) -> str:
    """Make a value safe for an M3U attribute / title."""
    return re.sub(r"\s+", " ", str(value or "")).replace('"', "'").strip()


def build_playlist(
    output_file: str,
    channel_ids: list[str],
    by_language: str | None,
    feeds_url: str,
    channels_url: str,
    logos_url: str,
    streams_url: str,
) -> None:
    log.info("Downloading iptv-org data...")
    feeds = fetch_csv(feeds_url)
    channels = fetch_csv(channels_url)
    logos = fetch_csv(logos_url)
    streams = fetch_json(streams_url)
    if not isinstance(streams, list) or not streams:
        raise BuildError("streams.json is empty or not a list — refusing to overwrite the playlist.")

    feed_by_key = {(f["channel"], f["id"]): f for f in feeds}
    feeds_by_channel: dict[str, list[dict[str, str]]] = {}
    for f in feeds:
        feeds_by_channel.setdefault(f["channel"], []).append(f)
    channel_by_id = {c["id"]: c for c in channels}

    # ---- decide which (channel, feed) pairs we want -------------------
    if by_language:
        pattern = re.compile(rf"\b{re.escape(by_language)}\b")
        targets = [(f["channel"], f["id"]) for f in feeds if pattern.search(f.get("languages") or "")]
        log.info("Language mode '%s': %d feed(s).", by_language, len(targets))
    else:
        targets = parse_targets(channel_ids)
        log.info("Selected %d channel/feed ID(s) from CHANNEL_IDS.", len(targets))

    if not targets:
        raise BuildError("No channels selected (CHANNEL_IDS is empty).")

    # Expand 'Channel' (no @feed) to all of its feeds, and flag unknown IDs.
    expanded: list[tuple[str, str]] = []
    unknown: list[str] = []
    for channel, feed in targets:
        if feed:
            if (channel, feed) in feed_by_key:
                expanded.append((channel, feed))
            else:
                unknown.append(f"{channel}@{feed}")
        elif channel in feeds_by_channel:
            expanded.extend((channel, f["id"]) for f in feeds_by_channel[channel])
        else:
            unknown.append(channel)
    for item in unknown:
        log.warning("ID not found in iptv-org feeds (typo, or removed upstream): %s", item)
        if IN_ACTIONS:
            print(f"::warning::ID not found in iptv-org feeds: {item}")

    # ---- index streams / logos ----------------------------------------
    has_feed_field = any("feed" in s for s in streams)
    streams_by_key: dict[tuple[str, str], list[dict]] = {}
    for s in streams:
        if not s.get("channel") or not s.get("url"):
            continue
        key = (s["channel"], (s.get("feed") or "") if has_feed_field else "")
        streams_by_key.setdefault(key, []).append(s)

    logos_by_channel: dict[str, list[dict[str, str]]] = {}
    for lg in logos:
        if (lg.get("in_use") or "TRUE").upper() != "FALSE":
            logos_by_channel.setdefault(lg["channel"], []).append(lg)

    def pick_logo(channel: str, feed: str) -> str:
        rows = logos_by_channel.get(channel, [])
        for wanted in (lambda r: r.get("feed") == feed, lambda r: not r.get("feed"), lambda r: True):
            for r in rows:
                if wanted(r) and r.get("url"):
                    return r["url"]
        return ""

    # Channels selected more than once (e.g. CNN International Europe + NorthAmerica)
    # get the feed name appended so they can be told apart in the client.
    feeds_per_channel: dict[str, int] = {}
    for channel, _ in expanded:
        feeds_per_channel[channel] = feeds_per_channel.get(channel, 0) + 1

    # ---- build entries --------------------------------------------------
    lines = ["#EXTM3U"]
    entries = 0
    no_stream: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()

    for channel, feed in expanded:
        if (channel, feed) in seen_pairs:
            continue
        seen_pairs.add((channel, feed))

        candidates = streams_by_key.get((channel, feed if has_feed_field else ""), [])
        # dedupe URLs, best quality first (sort is stable, so upstream order breaks ties)
        uniq: dict[str, dict] = {}
        for s in candidates:
            uniq.setdefault(s["url"].strip(), s)
        ranked = sorted(uniq.values(), key=lambda s: quality_rank(s.get("quality")), reverse=True)
        ranked = ranked[:MAX_STREAMS_PER_FEED]

        if not ranked:
            no_stream.append(f"{channel}@{feed}")
            continue

        feed_row = feed_by_key[(channel, feed)]
        name = clean((channel_by_id.get(channel) or {}).get("name")) or channel
        if feeds_per_channel[channel] > 1:
            name = f"{name} ({clean(feed_row.get('name')) or feed})"

        if GROUP_TITLE:
            group = GROUP_TITLE
        else:
            area = (feed_row.get("broadcast_area") or "").replace("c/", "")
            group = area.replace(";", ", ") or "General"

        language = clean(feed_row.get("languages"))
        logo = clean(pick_logo(channel, feed))
        tvg_id = f"{channel}@{feed}"

        for s in ranked:
            quality = clean(s.get("quality")) or clean(feed_row.get("format"))
            extinf = f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{name}"'
            if logo:
                extinf += f' tvg-logo="{logo}"'
            extinf += (
                f' group-title="{clean(group)}" tvg-language="{language}"'
                f' tvg-quality="{quality}",{name}'
            )
            lines.append(extinf)
            if s.get("user_agent"):
                lines.append(f"#EXTVLCOPT:http-user-agent={clean(s['user_agent'])}")
            if s.get("referrer"):
                lines.append(f"#EXTVLCOPT:http-referrer={clean(s['referrer'])}")
            lines.append(s["url"].strip())
            lines.append("")
            entries += 1

    for item in no_stream:
        log.warning("No stream currently listed for: %s", item)
        if IN_ACTIONS:
            print(f"::warning::No stream currently listed for {item}")

    if entries == 0:
        raise BuildError(
            "Zero streams matched — refusing to overwrite the playlist. "
            "Check CHANNEL_IDS (format: Channel.cc@Feed) against https://iptv-org.github.io"
        )

    # ---- write atomically ----------------------------------------------
    path = Path(output_file)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    log.info(
        "Wrote %s: %d stream(s) for %d feed(s); %d without a stream; %d unknown ID(s).",
        path, entries, len(seen_pairs) - len(no_stream), len(no_stream), len(unknown),
    )


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Generate an M3U playlist from iptv-org.")
    p.add_argument("-o", "--output", default=DEFAULT_OUTPUT, help=f"Output file (default: {DEFAULT_OUTPUT})")
    p.add_argument("-l", "--lang", default=DEFAULT_LANG, help="ISO 639-3 code used with --by-language")
    p.add_argument("--by-language", action="store_true", help="Select every feed in --lang instead of CHANNEL_IDS")
    p.add_argument("--feeds-url", default=DEFAULT_FEEDS_URL)
    p.add_argument("--channels-url", default=DEFAULT_CHANNELS_URL)
    p.add_argument("--logos-url", default=DEFAULT_LOGOS_URL)
    p.add_argument("--streams-url", default=DEFAULT_STREAMS_URL)
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    try:
        build_playlist(
            output_file=args.output,
            channel_ids=CHANNEL_IDS,
            by_language=args.lang if args.by_language else None,
            feeds_url=args.feeds_url,
            channels_url=args.channels_url,
            logos_url=args.logos_url,
            streams_url=args.streams_url,
        )
    except BuildError as exc:
        log.error("%s", exc)
        if IN_ACTIONS:
            print(f"::error::{exc}")
        sys.exit(1)
