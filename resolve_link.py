#!/usr/bin/env python3
"""Löst tbmid://-Kurzlinks (mail_links.json) und direkte tbmid://-Links für Thunderbird auf."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import unquote

APP_SUPPORT_DIR = (
    Path.home() / "Library" / "Application Support" / "tb-apple-reminders"
)
MAIL_LINKS_PATH = APP_SUPPORT_DIR / "mail_links.json"


def lookup_short_id(short_id: str, links_path: Path = MAIL_LINKS_PATH) -> str:
    """Sucht eine Kurz-ID in mail_links.json und liefert die bereinigte Message-ID."""
    if not short_id or not links_path.is_file():
        return ""
    try:
        data = json.loads(links_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""

    raw_msg_id = ""
    if isinstance(data, dict):
        by_id = data.get("by_id")
        if isinstance(by_id, dict) and short_id in by_id:
            raw_msg_id = str(by_id[short_id] or "")
        elif short_id in data and isinstance(data[short_id], str):
            raw_msg_id = data[short_id]

    return raw_msg_id.strip().strip("<>").strip()


def resolve_tbmid_url(raw_url: str, links_path: Path = MAIL_LINKS_PATH) -> str:
    """Löst sowohl tbmid://mail/<kurz_id> als auch alte tbmid://<msg_id>-Links auf."""
    value = str(raw_url or "").strip()
    lowered = value.lower()
    if lowered.startswith("tbmid://"):
        body = value[8:]
    elif lowered.startswith("tbmid:"):
        body = value[6:]
    else:
        body = value

    body = body.strip().strip("/")
    if not body:
        return ""

    # Neues Kurzlink-Format: tbmid://mail/<kurz_id>
    if body.lower().startswith("mail/"):
        short_id = unquote(body[5:]).strip().strip("/")
        return lookup_short_id(short_id, links_path=links_path)

    # Abwärtskompatibles Direktformat: tbmid://<url_encoded_msg_id>
    return unquote(body).strip().strip("/<>").strip()


def open_in_thunderbird(clean_msg_id: str) -> int:
    """Öffnet die aufgelöste Message-ID explizit in Thunderbird."""
    if not clean_msg_id:
        return 1
    result = subprocess.run(
        ["/usr/bin/open", "-a", "Thunderbird", f"mid:{clean_msg_id}"],
        check=False,
    )
    return result.returncode


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        return 1
    clean_msg_id = resolve_tbmid_url(args[0])
    if not clean_msg_id:
        return 1
    return open_in_thunderbird(clean_msg_id)


if __name__ == "__main__":
    sys.exit(main())
