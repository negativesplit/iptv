#!/usr/bin/env python3
"""
IPTV Playlist Generator for iptv-org database.
Fetches feed metadata and stream URLs, merges them, and generates
a single M3U playlist filtered by channel IDs (or language).
"""

from __future__ import annotations

import argparse
from io import StringIO
import logging
from pathlib import Path
import re
import sys
import pandas as pd
import requests

# ============================================================
# CONFIGURATION — Edit these variables to customize your playlist
# ============================================================

# Language filter (ISO 639-3). Only used when CHANNEL_IDS is None.
DEFAULT_LANG = "eng"          # English (was "fas" for Persian)

# Output file name — single file only (no HD/SD split)
DEFAULT_OUTPUT = "playlist.m3u"

# Data sources
DEFAULT_FEEDS_URL = "https://raw.githubusercontent.com/iptv-org/database/master/data/feeds.csv"
DEFAULT_STREAMS_URL = "https://iptv-org.github.io/api/streams.json"
REQUEST_TIMEOUT = 15          # seconds

# Optional: Filter to ONLY these channel IDs (from your custom M3U file).
# Set to None to use language filtering instead.
CHANNEL_IDS: set[str] | None = {
    "AlJazeera.qa@English",
    "AsianFoodNetwork.sg@Vietnam",
    "BBCEarth.uk@US",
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
    "TheDesignNetwork.us@SD",
    "FoodFood.in@SD",
    "Tastemade.us@US",
}

# Custom group title for all channels (set to None to use broadcast_area)
GROUP_TITLE = "Personal"

# ============================================================

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")


def fetch_dataframe(url: str, file_type: str = "csv") -> pd.DataFrame:
    """Download data using requests to ensure timeouts and proper headers."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; PlaylistGenerator/2.0)"}
    response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    if file_type == "csv":
        return pd.read_csv(StringIO(response.text))
    elif file_type == "json":
        return pd.DataFrame(response.json())
    else:
        raise ValueError(f"Unsupported file type: {file_type}")


def build_playlist(
    lang: str = DEFAULT_LANG,
    output_file: str = DEFAULT_OUTPUT,
    feeds_url: str = DEFAULT_FEEDS_URL,
    streams_url: str = DEFAULT_STREAMS_URL,
    include_offline: bool = False,
    channel_ids: set[str] | None = CHANNEL_IDS,
    group_title: str | None = GROUP_TITLE,
) -> None:
    logging.info("Starting playlist generation...")

    # 1. Download Feeds Metadata
    logging.info(f"Downloading feeds metadata from: {feeds_url}")
    try:
        df_feeds = fetch_dataframe(feeds_url, file_type="csv")
    except Exception as e:
        logging.error(f"Failed to retrieve feeds CSV: {e}")
        sys.exit(1)

    # Ensure consistent channel key
    if "channel" not in df_feeds.columns and "id" in df_feeds.columns:
        df_feeds.rename(columns={"id": "channel"}, inplace=True)

    # 2. Filter by Channel IDs (if provided) OR Language
    if channel_ids:
        logging.info(f"Filtering to {len(channel_ids)} specific channel ID(s)...")
        df_filtered = df_feeds[df_feeds["channel"].astype(str).isin(channel_ids)].copy()

        # Report any channel IDs that weren't found in the database
        found = set(df_filtered["channel"].astype(str))
        missing = channel_ids - found
        if missing:
            logging.warning(f"Channel IDs not found in feeds: {sorted(missing)}")

        if df_filtered.empty:
            logging.error("None of the specified channel IDs were found.")
            return
    else:
        if "languages" not in df_feeds.columns:
            logging.error("Column 'languages' was not found in the feeds dataset.")
            sys.exit(1)
        logging.info(f"Filtering feeds for language: '{lang}'...")
        lang_pattern = rf"\b{re.escape(lang)}\b"
        df_filtered = df_feeds[
            df_feeds["languages"].astype(str).str.contains(lang_pattern, regex=True, na=False)
        ].copy()

    if df_filtered.empty:
        logging.warning("No channels matched the filter criteria.")
        return

    logging.info(f"Found {len(df_filtered)} matching feed(s).")

    # 3. Download Streams Data
    logging.info(f"Downloading streams list from: {streams_url}")
    try:
        df_streams = fetch_dataframe(streams_url, file_type="json")
    except Exception as e:
        logging.error(f"Failed to retrieve streams JSON: {e}")
        sys.exit(1)

    # Filter out offline streams if requested
    if not include_offline and "status" in df_streams.columns:
        df_streams = df_streams[df_streams["status"] != "offline"]

    # 4. Merge Feeds and Streams
    logging.info("Merging feeds with streams...")
    merged = pd.merge(
        df_streams,
        df_filtered,
        on="channel",
        how="inner",
        suffixes=("_stream", "_feed"),
    ).fillna("")

    if merged.empty:
        logging.warning("No active streams matched the filtered feeds.")
        return

    logging.info(f"Total matched streams: {len(merged)}")

    # 5. Write Single M3U Playlist (no HD/SD split)
    path = Path(output_file)
    logging.info(f"Writing M3U playlist: {path}")

    with path.open("w", encoding="utf-8") as f:
        f.write("#EXTM3U\n")

        for row in merged.itertuples(index=False):
            url = str(getattr(row, "url", "")).strip()
            if not url:
                continue

            channel_id = str(getattr(row, "channel", "")).strip()

            # Name: try 'name' (feeds), then 'name_feed', then channel_id
            name = (
                str(getattr(row, "name", "")).strip()
                or str(getattr(row, "name_feed", "")).strip()
                or channel_id
            )

            # Group: custom GROUP_TITLE if set, else broadcast_area
            if group_title:
                group = group_title
            else:
                raw_area = str(getattr(row, "broadcast_area", ""))
                group = raw_area.replace("c/", "").replace(";", ", ") if raw_area else "General"

            language = str(getattr(row, "languages", ""))
            quality = str(getattr(row, "quality", "")) or str(getattr(row, "format", ""))
            logo = str(getattr(row, "logo", "")).strip() or str(getattr(row, "logo_feed", "")).strip()
            user_agent = str(getattr(row, "user_agent", "")).strip()
            referrer = str(getattr(row, "referrer", "")).strip()

            # Build EXTINF line (with logo if available)
            extinf = f'#EXTINF:-1 tvg-id="{channel_id}" tvg-name="{name}"'
            if logo:
                extinf += f' tvg-logo="{logo}"'
            extinf += (
                f' group-title="{group}" '
                f'tvg-language="{language}" '
                f'tvg-quality="{quality}",{name}\n'
            )

            entry = extinf
            if user_agent:
                entry += f"#EXTVLCOPT:http-user-agent={user_agent}\n"
            if referrer:
                entry += f"#EXTVLCOPT:http-referrer={referrer}\n"
            entry += f"{url}\n\n"

            f.write(entry)

    logging.info(f"✅ Success! Generated: {path.name} ({len(merged)} streams)")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate a single M3U playlist from iptv-org.")
    parser.add_argument(
        "-l", "--lang", default=DEFAULT_LANG,
        help=f"ISO 639-3 language code (default: {DEFAULT_LANG})"
    )
    parser.add_argument(
        "-o", "--output", default=DEFAULT_OUTPUT,
        help=f"Output file path (default: {DEFAULT_OUTPUT})"
    )
    parser.add_argument(
        "--include-offline", action="store_true",
        help="Include streams marked as offline"
    )
    parser.add_argument(
        "--by-language", action="store_true",
        help="Filter by language instead of channel IDs (ignores CHANNEL_IDS)"
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    build_playlist(
        lang=args.lang,
        output_file=args.output,
        include_offline=args.include_offline,
        channel_ids=None if args.by_language else CHANNEL_IDS,
    )
