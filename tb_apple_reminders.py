#!/usr/bin/env python3
"""Native-Messaging-Host für Thunderbird -> Apple Erinnerungen (macOS)."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from typing import Any
from urllib.parse import quote

MAX_MESSAGE_BYTES = 1024 * 1024
MAX_EXCERPT_CHARS = 1500
LIST_DELIMITER = "\x1f"
OSASCRIPT_TIMEOUT_SECONDS = 15

APP_SUPPORT_DIR = (
    Path.home() / "Library" / "Application Support" / "tb-apple-reminders"
)
LOG_FILE_PATH = APP_SUPPORT_DIR / "tb_apple_reminders.log"
MAIL_LINKS_PATH = APP_SUPPORT_DIR / "mail_links.json"

# Fallback-Zeichen für direkte tbmid://-URLs, falls mail_links.json nicht schreibbar ist
TBMID_SAFE_CHARS = "@._-+"

NOTE_LABELS: dict[str, tuple[str, str, str]] = {
    "bg": ("От", "Дата", "Свързан имейл"),
    "cs": ("Od", "Datum", "Přiřazený e-mail"),
    "da": ("Fra", "Dato", "Tilknyttet e-mail"),
    "de": ("Von", "Datum", "Zugeordnete E-Mail"),
    "el": ("Από", "Ημερομηνία", "Συνδεδεμένο email"),
    "en": ("From", "Date", "Linked Email"),
    "es": ("De", "Fecha", "Correo asociado"),
    "et": ("Saatja", "Kuupäev", "Seotud e-kiri"),
    "fi": ("Lähettäjä", "Päiväys", "Liitetty sähköposti"),
    "fr": ("De", "Date", "E-mail associé"),
    "ga": ("Ó", "Dáta", "Ríomhphost nasctha"),
    "hr": ("Od", "Datum", "Povezana e-pošta"),
    "hu": ("Feladó", "Dátum", "Kapcsolódó e-mail"),
    "is": ("Frá", "Dagsetning", "Tengdur tölvupóstur"),
    "it": ("Da", "Data", "E-mail associata"),
    "lt": ("Nuo", "Data", "Susietas el. laiškas"),
    "lv": ("No", "Datums", "Saistītais e-pasts"),
    "mt": ("Minn", "Data", "Imejl marbuta"),
    "nl": ("Van", "Datum", "Gekoppelde e-mail"),
    "no": ("Fra", "Dato", "Tilknyttet e-post"),
    "pl": ("Od", "Data", "Powiązana wiadomość"),
    "pt": ("De", "Data", "E-mail associado"),
    "ro": ("De la", "Data", "E-mail asociat"),
    "sk": ("Od", "Dátum", "Priradený e-mail"),
    "sl": ("Od", "Datum", "Povezana e-pošta"),
    "sv": ("Från", "Datum", "Kopplat mejl"),
    "tr": ("Kimden", "Tarih", "İlişkili e-posta"),
    "uk": ("Від", "Дата", "Пов’язаний лист"),
}

LANG_ALIASES: dict[str, str] = {
    "nb": "no",
    "nn": "no",
}

GET_LISTS_APPLESCRIPT = """\
tell application "Reminders"
    set listNames to name of lists
end tell
set AppleScript's text item delimiters to (character id 31)
return listNames as text
"""

CREATE_REMINDER_APPLESCRIPT = """\
on run argv
    set reminderName to item 1 of argv
    set reminderBody to item 2 of argv
    set targetListName to item 3 of argv
    set dueYearText to item 4 of argv
    set dueMonthText to item 5 of argv
    set dueDayText to item 6 of argv
    set dueHourText to item 7 of argv
    set dueMinuteText to item 8 of argv
    set flaggedText to item 9 of argv
    set priorityText to item 10 of argv

    set isFlagged to (flaggedText is "true")
    set priorityValue to (priorityText as integer)
    set hasDueDate to (dueYearText is not "" and dueMonthText is not "" and dueDayText is not "")
    set hasDueTime to (hasDueDate and dueHourText is not "" and dueMinuteText is not "")

    if hasDueDate then
        set monthList to {January, February, March, April, May, June, July, August, September, October, November, December}
        set dueDateObj to current date
        set day of dueDateObj to 1
        set year of dueDateObj to (dueYearText as integer)
        set month of dueDateObj to item (dueMonthText as integer) of monthList
        set day of dueDateObj to (dueDayText as integer)
        if hasDueTime then
            set time of dueDateObj to ((dueHourText as integer) * hours + (dueMinuteText as integer) * minutes)
        else
            set time of dueDateObj to 0
        end if
    end if

    tell application "Reminders"
        set targetList to missing value
        if targetListName is not "" and targetListName is not "Standardliste" then
            if exists list targetListName then
                set targetList to list targetListName
            end if
        end if

        if targetList is missing value then
            try
                set targetList to default list
            on error
                set targetList to first list
            end try
        end if

        tell targetList
            if hasDueTime then
                make new reminder with properties {name:reminderName, body:reminderBody, flagged:isFlagged, priority:priorityValue, due date:dueDateObj, remind me date:dueDateObj}
            else if hasDueDate then
                make new reminder with properties {name:reminderName, body:reminderBody, flagged:isFlagged, priority:priorityValue, allday due date:dueDateObj}
            else
                make new reminder with properties {name:reminderName, body:reminderBody, flagged:isFlagged, priority:priorityValue}
            end if
        end tell
    end tell
end run
"""


def write_log(level: str, message: str) -> None:
    """Schreibt optional Fehler-/Diagnosemeldungen in das Application-Support-Logfile."""
    try:
        APP_SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with LOG_FILE_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"[{timestamp}] [{level}] {message}\n")
    except OSError:
        pass


def read_exact(stream: Any, size: int) -> bytes:
    """Liest exakt `size` Bytes aus dem Stream oder bricht bei EOF ab."""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_native_message() -> dict[str, Any] | None:
    """Liest eine WebExtension-Native-Messaging-Nachricht von stdin."""
    raw_length = read_exact(sys.stdin.buffer, 4)
    if not raw_length:
        return None
    if len(raw_length) < 4:
        raise ValueError("Unvollständiger Längen-Header empfangen.")

    (message_length,) = struct.unpack("<I", raw_length)
    if message_length == 0:
        raise ValueError("Leere Nachricht empfangen.")
    if message_length > MAX_MESSAGE_BYTES:
        raise ValueError(f"Nachricht überschreitet das Limit ({message_length} Bytes).")

    raw_payload = read_exact(sys.stdin.buffer, message_length)
    if len(raw_payload) < message_length:
        raise ValueError("Unvollständige Nutzdaten empfangen.")

    data = json.loads(raw_payload.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("JSON-Nutzdaten müssen ein Objekt sein.")
    return data


def send_native_message(payload: dict[str, Any]) -> None:
    """Sendet eine 4-Byte-präfigierte UTF-8-JSON-Antwort über stdout."""
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(encoded)))
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def clean_message_id(raw_id: Any) -> str:
    """Bereinigt headerMessageId von Schema-Präfixen, spitzen Klammern und Whitespace."""
    if not raw_id:
        return ""
    value = str(raw_id).strip()
    lowered = value.lower()
    if lowered.startswith("tbmid://"):
        value = value[8:].strip()
    elif lowered.startswith("tbmid:"):
        value = value[6:].strip()
    elif lowered.startswith("mid://"):
        value = value[6:].strip()
    elif lowered.startswith("mid:"):
        value = value[4:].strip()
    return value.strip("<> \t\r\n")


def _load_mail_links(links_path: Path) -> dict[str, Any]:
    try:
        if links_path.is_file():
            data = json.loads(links_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("by_id"), dict):
                next_id = int(data.get("next_id") or 1)
                by_id = {
                    str(k): str(v)
                    for k, v in data["by_id"].items()
                    if k and v
                }
                return {"next_id": max(1, next_id), "by_id": by_id}
    except (OSError, ValueError, TypeError):
        pass
    return {"next_id": 1, "by_id": {}}


def _save_mail_links(data: dict[str, Any], links_path: Path) -> None:
    links_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=str(links_path.parent),
        prefix=".mail_links_",
        suffix=".tmp",
        delete=False,
    ) as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
        temp_path = Path(handle.name)
    os.replace(temp_path, links_path)


def build_short_mail_url(
    raw_id: Any,
    links_path: Path = MAIL_LINKS_PATH,
) -> str:
    """Erzeugt einen kurzen Link `tbmid://mail/<kurz_id>` und speichert das Mapping."""
    cleaned = clean_message_id(raw_id)
    if not cleaned:
        return ""

    try:
        store = _load_mail_links(links_path)
        by_id: dict[str, str] = store["by_id"]

        # Bestehende Kurz-ID für dieselbe Message-ID wiederverwenden
        for existing_id, existing_msg_id in by_id.items():
            if existing_msg_id == cleaned:
                return f"tbmid://mail/{existing_id}"

        next_id = int(store["next_id"])
        while str(next_id) in by_id:
            next_id += 1

        short_id = str(next_id)
        by_id[short_id] = cleaned
        store["next_id"] = next_id + 1
        _save_mail_links(store, links_path)
        return f"tbmid://mail/{short_id}"
    except OSError as exc:
        write_log("WARN", f"mail_links.json nicht schreibbar, nutze Direktlink: {exc}")
        encoded = quote(cleaned, safe=TBMID_SAFE_CHARS)
        return f"tbmid://{encoded}"


def format_date(raw_date: Any, lang: str = "de") -> str:
    """Formatiert ein ISO-8601-Datum sprachabhängig in die lokale Zeitzone."""
    if not raw_date:
        return ""
    text = str(raw_date).strip()
    if not text:
        return ""
    try:
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        if lang == "en":
            return dt.strftime("%Y-%m-%d %H:%M")
        if lang == "fr":
            return dt.strftime("%d/%m/%Y, %H:%M")
        return dt.strftime("%d.%m.%Y, %H:%M")
    except ValueError:
        return text


def parse_due_datetime(
    raw_due_date: Any,
    raw_due_time: Any = None,
) -> tuple[str, str, str, str, str]:
    """Validiert optionales dueDate (YYYY-MM-DD) und optionales dueTime (HH:MM)."""
    if not raw_due_date:
        return "", "", "", "", ""
    date_text = str(raw_due_date).strip()
    if not date_text:
        return "", "", "", "", ""

    try:
        parsed_date = datetime.strptime(date_text, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(
            f"Ungültiges Fälligkeitsdatum '{date_text}' (erwartet YYYY-MM-DD)."
        ) from exc

    time_text = str(raw_due_time or "").strip()
    if not time_text:
        # Ganztages-Erinnerung ohne Uhrzeit (allday due date)
        return (
            str(parsed_date.year),
            str(parsed_date.month),
            str(parsed_date.day),
            "",
            "",
        )

    try:
        parsed_time = datetime.strptime(time_text, "%H:%M")
    except ValueError as exc:
        raise ValueError(
            f"Ungültige Uhrzeit '{time_text}' (erwartet HH:MM)."
        ) from exc

    return (
        str(parsed_date.year),
        str(parsed_date.month),
        str(parsed_date.day),
        str(parsed_time.hour),
        str(parsed_time.minute),
    )


def parse_priority(raw_priority: Any) -> int:
    """Parst die Priorität (0 = Keine, 1 = Hoch, 5 = Mittel, 9 = Niedrig)."""
    if raw_priority is None or raw_priority == "":
        return 0
    if isinstance(raw_priority, bool):
        raise ValueError(f"Ungültige Priorität: {raw_priority!r}")
    try:
        value = int(raw_priority)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Ungültige Priorität: {raw_priority!r}") from exc
    if value < 0 or value > 9:
        raise ValueError(f"Priorität muss zwischen 0 und 9 liegen (erhalten: {value}).")
    return value


def parse_flagged(raw_flagged: Any) -> bool:
    """Parst den Flagged-Status als Boolean."""
    if isinstance(raw_flagged, bool):
        return raw_flagged
    if isinstance(raw_flagged, str):
        return raw_flagged.strip().lower() in {"true", "1", "yes", "ja"}
    return bool(raw_flagged)


def format_excerpt(raw_excerpt: Any) -> str:
    """Bereinigt Zeilenumbrüche und begrenzt den E-Mail-Auszug auf MAX_EXCERPT_CHARS."""
    if not raw_excerpt:
        return ""
    text = str(raw_excerpt).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    if len(text) > MAX_EXCERPT_CHARS:
        limit = MAX_EXCERPT_CHARS - 1
        cut = text[:limit]
        if not text[limit].isspace():
            last_space = cut.rfind(" ")
            if last_space >= int(limit * 0.4):
                cut = cut[:last_space]
        text = cut.rstrip() + "…"
    return text


def parse_reminder_lists(raw_output: str) -> list[str]:
    """Parst die mit Unit-Separator getrennten Listennamen aus osascript."""
    cleaned = raw_output.rstrip("\r\n")
    if not cleaned:
        return []
    names = [part.strip() for part in cleaned.split(LIST_DELIMITER)]
    return list(dict.fromkeys(name for name in names if name))


def get_reminder_lists() -> list[str]:
    """Liest alle verfügbaren Erinnerungslisten aus Apple Erinnerungen aus."""
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", GET_LISTS_APPLESCRIPT],
            capture_output=True,
            text=True,
            timeout=OSASCRIPT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Apple Erinnerungen hat nach {OSASCRIPT_TIMEOUT_SECONDS}s nicht geantwortet."
        ) from exc

    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        stdout = (result.stdout or "").strip()
        detail = stderr or stdout or f"osascript beendet mit Code {result.returncode}"
        raise RuntimeError(detail)

    return parse_reminder_lists(result.stdout or "")


def build_reminder_fields(
    message: dict[str, Any],
    links_path: Path = MAIL_LINKS_PATH,
) -> dict[str, Any]:
    """Validiert und bereitet alle Felder für die Erstellung der Erinnerung auf."""
    lang_raw = (
        str(message.get("lang") or "en")
        .strip()
        .lower()
        .replace("_", "-")
        .split("-")[0]
    )
    lang_norm = LANG_ALIASES.get(lang_raw, lang_raw)
    lang = lang_norm if lang_norm in NOTE_LABELS else "en"
    from_label, date_label, link_label = NOTE_LABELS[lang]

    subject = str(message.get("subject") or "").strip() or "(Kein Betreff)"
    author = str(message.get("author") or "").strip()
    formatted_date = format_date(message.get("date"), lang=lang)
    short_url = build_short_mail_url(
        message.get("headerMessageId"),
        links_path=links_path,
    )
    target_list_name = str(message.get("listName") or "").strip()
    excerpt = format_excerpt(message.get("excerpt"))
    due_parts = parse_due_datetime(message.get("dueDate"), message.get("dueTime"))
    flagged = parse_flagged(message.get("flagged", False))
    priority = parse_priority(message.get("priority", 0))

    header_lines: list[str] = []
    if author:
        header_lines.append(f"{from_label}: {author}")
    if formatted_date:
        header_lines.append(f"{date_label}: {formatted_date}")
    if short_url:
        header_lines.append(f"{link_label}: {short_url}")

    header_block = "\n".join(header_lines)
    if excerpt:
        body = f"{header_block}\n\n---\n{excerpt}" if header_block else excerpt
    else:
        body = header_block

    return {
        "subject": subject,
        "body": body,
        "target_list_name": target_list_name,
        "due_parts": due_parts,
        "flagged": flagged,
        "priority": priority,
    }


def create_reminder_async(fields: dict[str, Any]) -> None:
    """Startet osascript entkoppelt im Hintergrund, damit der Host sofort antwortet."""
    due_year, due_month, due_day, due_hour, due_minute = fields["due_parts"]
    flagged_str = "true" if fields["flagged"] else "false"
    priority_str = str(fields["priority"])

    subprocess.Popen(
        [
            "/usr/bin/osascript",
            "-e",
            CREATE_REMINDER_APPLESCRIPT,
            "--",
            fields["subject"],
            fields["body"],
            fields["target_list_name"],
            due_year,
            due_month,
            due_day,
            due_hour,
            due_minute,
            flagged_str,
            priority_str,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def handle_message(
    message: dict[str, Any],
    links_path: Path = MAIL_LINKS_PATH,
) -> dict[str, Any]:
    """Verarbeitet eine empfangene Native-Messaging-Anfrage."""
    if message.get("action") == "get_lists":
        lists = get_reminder_lists()
        return {"ok": True, "lists": lists}

    fields = build_reminder_fields(message, links_path=links_path)
    create_reminder_async(fields)
    return {"ok": True}


def main() -> int:
    while True:
        try:
            message = read_native_message()
            if message is None:
                return 0
            response = handle_message(message)
            send_native_message(response)
        except Exception as exc:  # noqa: BLE001
            write_log("ERROR", str(exc))
            send_native_message({"ok": False, "error": str(exc)})
            return 0


if __name__ == "__main__":
    sys.exit(main())
