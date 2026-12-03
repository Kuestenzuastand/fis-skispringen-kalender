#!/usr/bin/env python3
"""
Automatischer ICS-Kalender-Generator für FIS Skispringen
(Weltcup, Nordische Ski-WM, Skiflug-WM & Olympische Winterspiele).

Bezieht offizielle Wettkampfdaten direkt von fis-ski.com und reichert
fehlende Startzeiten aus den offiziellen FIS Event-Program-PDFs an.
Unterstützt automatischen Saisonwechsel über zukünftige Jahre hinweg.
"""

from __future__ import annotations

import datetime as dt
import html
import io
import json
import logging
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from pypdf import PdfReader

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("fis-ics")

BASE_URL = "https://www.fis-ski.com"
USER_AGENT = "Mozilla/5.0 (compatible; FIS-Skispringen-Kalender/1.0)"
HTTP_TIMEOUT = 25

# FIS-Kategorien, die abgefragt werden
TARGET_CATEGORIES = ["WC", "WSC", "SFWC", "OWG"]

CATEGORY_META = {
    "WC": {"short": "WC", "name": "Weltcup", "emoji": "🎿"},
    "WSC": {"short": "WM", "name": "Nordische Ski-WM", "emoji": "🏆"},
    "SFWC": {"short": "Skiflug-WM", "name": "Skiflug-WM", "emoji": "🦅"},
    "OWG": {"short": "Olympia", "name": "Olympische Winterspiele", "emoji": "🥇"},
}

GENDER_LABEL = {
    "m": "Herren",
    "l": "Damen",
    "w": "Damen",
    "a": "Mixed",
}

MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# Fallback-Zeitzonen nach FIS-Ländercode, falls data-timezone fehlt
COUNTRY_TZ_FALLBACK = {
    "GER": "Europe/Berlin",
    "AUT": "Europe/Vienna",
    "SUI": "Europe/Zurich",
    "POL": "Europe/Warsaw",
    "NOR": "Europe/Oslo",
    "FIN": "Europe/Helsinki",
    "SWE": "Europe/Stockholm",
    "SLO": "Europe/Ljubljana",
    "ITA": "Europe/Rome",
    "FRA": "Europe/Paris",
    "CZE": "Europe/Prague",
    "ROU": "Europe/Bucharest",
    "JPN": "Asia/Tokyo",
    "CHN": "Asia/Shanghai",
    "KOR": "Asia/Seoul",
    "KAZ": "Asia/Almaty",
    "USA": "America/New_York",
    "CAN": "America/Toronto",
}


@dataclass
class PdfScheduleItem:
    event_date: dt.date
    time_str: str  # HH:MM (local time)
    kind: str  # "qua" or "comp"
    raw_line: str
    ref_date: Optional[dt.date] = None
    gender: Optional[str] = None  # "m", "l", "a"
    is_team: Optional[bool] = None
    is_qua_tag: Optional[bool] = None
    used: bool = False


@dataclass
class RaceEvent:
    race_id: str
    event_id: str
    season: int
    category: str  # WC, WSC, SFWC, OWG
    place: str
    country: str
    race_date: dt.date
    start_time_local: Optional[str]  # HH:MM
    timezone: str
    gender: str  # m, l, a
    discipline_en: str
    is_qualification: bool
    is_team: bool
    cancelled: bool
    result_url: str
    event_url: str
    time_source: str = "none"  # "fis-db", "fis-pdf", "none"
    hill_info: Optional[str] = None

    @property
    def start_utc(self) -> Optional[dt.datetime]:
        if not self.start_time_local:
            return None
        try:
            hour, minute = map(int, self.start_time_local.split(":"))
            tz = ZoneInfo(self.timezone)
            local_dt = dt.datetime(
                self.race_date.year,
                self.race_date.month,
                self.race_date.day,
                hour,
                minute,
                tzinfo=tz,
            )
            return local_dt.astimezone(dt.timezone.utc)
        except Exception as exc:
            log.warning("Zeitzonenfehler für Race %s (%s %s %s): %s",
                        self.race_id, self.race_date, self.start_time_local, self.timezone, exc)
            return None

    @property
    def duration_minutes(self) -> int:
        if self.is_qualification:
            return 75
        if self.is_team:
            return 135
        return 120


def fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return resp.read()


def fetch_text(url: str) -> str:
    return fetch_bytes(url).decode("utf-8", errors="ignore")


def get_target_seasons(today: Optional[dt.date] = None) -> list[int]:
    """
    Bestimmt automatisch die relevanten FIS-Saisons.
    FIS-Saison YYYY deckt den Winter (YYYY-1)/YYYY ab (z. B. 2027 = 2026/27).
    Es werden immer aktuelle + kommende Saison abgefragt.
    """
    today = today or dt.date.today()
    current_season = today.year + 1 if today.month >= 5 else today.year
    return [current_season, current_season + 1]


def discover_event_ids(season: int, category: str) -> list[str]:
    url = (
        f"{BASE_URL}/DB/ski-jumping/calendar-results.html"
        f"?sectorcode=JP&seasoncode={season}&categorycode={category}"
    )
    try:
        page = fetch_text(url)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise
    pattern = rf'event-details\.html\?sectorcode=JP&(?:amp;)?eventid=(\d+)&(?:amp;)?seasoncode={season}'
    return sorted(set(re.findall(pattern, page)))


def parse_venue_heading(h1_text: str) -> tuple[str, str]:
    clean = " ".join(h1_text.split())
    m = re.match(r"^(.*?)\s*\(([A-Z]{2,4})\)$", clean)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return clean, ""


def parse_pdf_schedule(pdf_bytes: bytes, default_year: int) -> tuple[list[PdfScheduleItem], Optional[str]]:
    """
    Extrahiert Startzeiten (Qualifikation & Wettkampf) aus einem offiziellen
    FIS Event-Program-PDF (über alle Seiten).
    """
    reader = PdfReader(io.BytesIO(pdf_bytes))
    full_text = "\n".join((p.extract_text() or "") for p in reader.pages)

    # Optional Schanzen-Info (z. B. HS-134 / HS 137) aus dem PDF ziehen
    hill_match = re.search(r"\bHS[\s-]?(\d{2,3})\b", full_text)
    hill_info = f"HS {hill_match.group(1)}" if hill_match else None

    items: list[PdfScheduleItem] = []
    current_date: Optional[dt.date] = None

    date_header_re = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})\s+Event\b")
    time_row_re = re.compile(r"^(\d{1,2}:\d{2})\s+(.+)$")

    for raw_line in full_text.splitlines():
        line = " ".join(raw_line.split())
        if not line:
            continue

        dm = date_header_re.match(line)
        if dm:
            day, month, year = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
            try:
                current_date = dt.date(year, month, day)
            except ValueError:
                current_date = None
            continue

        if current_date is None:
            continue

        # Ignoriere Zeilen nach dem Ende der Schedule-Sektion, falls sie keine echten Einträge sind
        tm = time_row_re.match(line)
        if not tm:
            continue

        time_str = tm.group(1)
        if len(time_str) == 4:  # z.B. 9:30 -> 09:30
            time_str = "0" + time_str
        rest = tm.group(2)
        rest_low = rest.lower()

        # Nur echte Qualifikationen und Wettkampfstarts übernehmen.
        # Wichtig: Zuerst explizit auf "Competition start" / "Start Qualification" prüfen,
        # da im Orts-Feld manchmal Hinweise wie "After the Competition Victory Ceremony" stehen.
        kind: Optional[str] = None
        if re.match(r"^(?:start\s+)?qualif", rest_low):
            kind = "qua"
        elif re.match(r"^(?:competition\s+start|1st\s+round|first\s+round)\b", rest_low):
            kind = "comp"
        elif any(skip in rest_low for skip in [
            "team captains", "tcm", "training", "trial round",
            "public draw", "opening", "award", "ceremony", "press",
            "bib ", "inspection", "control", "meeting", "dinner", "transfer",
        ]):
            continue
        elif "qualification" in rest_low or "quali" in rest_low:
            kind = "qua"
        elif "competition start" in rest_low or "1st round" in rest_low or "first round" in rest_low:
            kind = "comp"
        else:
            continue

        # Strukturiertes FIS-Race-Tag auslesen, z. B.:
        # "4 Dec - QUA Women's IND", "20 Nov - WC Team TE", "20 Mar - WC Men's TE"
        ref_date: Optional[dt.date] = None
        gender: Optional[str] = None
        is_team: Optional[bool] = None
        is_qua_tag: Optional[bool] = None

        tag_m = re.search(
            r"(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s*-\s*"
            r"([A-Z0-9]+)\s+(Men'?s|Women'?s|Mixed|Team)\s+([A-Z]+)",
            rest,
            re.IGNORECASE,
        )
        if tag_m:
            r_day = int(tag_m.group(1))
            r_mon = MONTH_MAP[tag_m.group(2).lower()]
            # Jahr bestimmen (Jahreswechsel Dez/Jan beachten)
            r_year = current_date.year
            if current_date.month == 12 and r_mon == 1:
                r_year += 1
            elif current_date.month == 1 and r_mon == 12:
                r_year -= 1
            try:
                ref_date = dt.date(r_year, r_mon, r_day)
            except ValueError:
                ref_date = current_date

            tag_cat = tag_m.group(3).upper()
            tag_gen = tag_m.group(4).lower()
            tag_disc = tag_m.group(5).upper()

            is_qua_tag = tag_cat == "QUA"
            if "women" in tag_gen:
                gender = "l"
            elif "men" in tag_gen:
                gender = "m"
            elif "mixed" in tag_gen or "team" in tag_gen:
                gender = "a"

            if tag_disc in ("TE", "TEAM", "ST", "MT"):
                is_team = True
            elif tag_disc in ("IND", "IN", "LH", "NH", "FH"):
                is_team = False
        else:
            # Freitext-Fallback (z. B. "11:45 Start Qualification woman" in Titisee-Neustadt)
            if re.search(r"\b(women|woman|ladies|female|damen)\b", rest_low):
                gender = "l"
            elif re.search(r"\b(mixed)\b", rest_low):
                gender = "a"
                is_team = True
            elif re.search(r"\b(men|man|male|herren)\b", rest_low):
                gender = "m"
            if re.search(r"\b(team|super\s*team)\b", rest_low):
                is_team = True

        items.append(
            PdfScheduleItem(
                event_date=current_date,
                time_str=time_str,
                kind=kind,
                raw_line=line,
                ref_date=ref_date,
                gender=gender,
                is_team=is_team,
                is_qua_tag=is_qua_tag,
            )
        )

    return items, hill_info


def match_pdf_times_to_races(races: list[RaceEvent], pdf_items: list[PdfScheduleItem]) -> None:
    """
    Ordnet extrahierte PDF-Startzeiten den passenden FIS-Rennen zu.
    Unterstützt auch den Fall, dass eine Qualifikation am Vortag stattfindet
    (wie z. B. Zhangjiakou: Event-Datum 14.01., Referenz-Tag "15 Jan - QUA Women's IND").
    """
    if not pdf_items:
        return

    def gender_matches(race: RaceEvent, item: PdfScheduleItem) -> bool:
        if item.gender is None:
            return True
        if race.gender == item.gender:
            return True
        # Mixed Team steht im PDF manchmal als "Team TE" (gender="a"), im HTML auch "a"
        return False

    def team_matches(race: RaceEvent, item: PdfScheduleItem) -> bool:
        if item.is_team is None:
            return True
        return race.is_team == item.is_team

    def kind_matches(race: RaceEvent, item: PdfScheduleItem) -> bool:
        return (item.kind == "qua") == race.is_qualification

    # Mehrstufiges Matching (von präzise nach locker)
    def try_match(race: RaceEvent, predicate) -> Optional[PdfScheduleItem]:
        for item in pdf_items:
            if not item.used and predicate(race, item):
                item.used = True
                return item
        return None

    for race in races:
        if race.start_time_local:
            continue

        # Stufe 1: Exakter Match über ref_date + kind + gender + team
        hit = try_match(
            race,
            lambda r, it: (
                it.ref_date == r.race_date
                and kind_matches(r, it)
                and it.gender is not None
                and gender_matches(r, it)
                and team_matches(r, it)
            ),
        )

        # Stufe 2: Exakter Match über event_date + kind + gender + team
        if not hit:
            hit = try_match(
                race,
                lambda r, it: (
                    it.event_date == r.race_date
                    and kind_matches(r, it)
                    and it.gender is not None
                    and gender_matches(r, it)
                    and team_matches(r, it)
                ),
            )

        # Stufe 3: Match über event_date + kind + gender (falls is_team nicht eindeutig)
        if not hit:
            hit = try_match(
                race,
                lambda r, it: (
                    it.event_date == r.race_date
                    and kind_matches(r, it)
                    and gender_matches(r, it)
                ),
            )

        # Stufe 4: Qualifikation am Vortag ohne exaktes ref_date (±1 Tag)
        if not hit and race.is_qualification:
            hit = try_match(
                race,
                lambda r, it: (
                    abs((it.event_date - r.race_date).days) <= 1
                    and kind_matches(r, it)
                    and it.gender is not None
                    and gender_matches(r, it)
                ),
            )

        if hit:
            race.start_time_local = hit.time_str
            # Falls das PDF ein genaueres lokales Datum angibt (z. B. Quali am Vorabend)
            if hit.event_date != race.race_date and abs((hit.event_date - race.race_date).days) == 1:
                race.race_date = hit.event_date
            race.time_source = "fis-pdf"


def parse_event_page(event_id: str, season: int, default_category: str) -> list[RaceEvent]:
    url = f"{BASE_URL}/DB/general/event-details.html?sectorcode=JP&eventid={event_id}&seasoncode={season}"
    page = fetch_text(url)
    soup = BeautifulSoup(page, "html.parser")

    h1 = soup.find("h1")
    place, country = parse_venue_heading(h1.get_text(" ", strip=True) if h1 else f"Event {event_id}")

    # Pseudo-Events wie "FIS Four Hills Tournament (FIS)" (Gesamtwertung) ignorieren
    if country == "FIS":
        return []

    races: list[RaceEvent] = []
    rows = soup.select("#eventdetailscontent .table-row")

    for row in rows:
        link = row.select_one('a[href*="raceid="]')
        if not link:
            continue
        href = link.get("href", "")
        rm = re.search(r"raceid=(\d+)", href)
        if not rm:
            continue
        race_id = rm.group(1)

        tz_el = row.select_one(".timezone-date")
        if not tz_el:
            continue
        date_str = (tz_el.get("data-date") or "").strip()
        if not date_str:
            continue
        try:
            race_date = dt.date.fromisoformat(date_str)
        except ValueError:
            continue

        time_str = (tz_el.get("data-time") or "").strip()
        tz_name = (tz_el.get("data-timezone") or "").strip() or COUNTRY_TZ_FALLBACK.get(country, "Europe/Zurich")

        # Disziplin
        clip = row.select_one(".clip")
        discipline_en = clip.get_text(" ", strip=True) if clip else "Competition"

        # Geschlecht
        gender = "m"
        gender_el = row.select_one('[class*="gender__item_"]')
        if gender_el:
            for cls in gender_el.get("class", []):
                if cls.startswith("gender__item_"):
                    g = cls.replace("gender__item_", "").lower()
                    if g in ("m", "l", "w", "a"):
                        gender = "l" if g == "w" else g

        # Status (abgesagt?)
        row_text_low = row.get_text(" ", strip=True).lower()
        cancelled = bool(row.select_one(".status__item_cancelled")) or "cancelled" in row_text_low

        # Kategorie der Zeile bestimmen (z. B. WC, WSC, SFWC, OWG, QUA)
        # Manche Events haben WC + COC auf derselben Seite – nur Zielkategorien & deren QUA behalten
        row_cat = default_category
        cat_tokens = [
            el.get_text(" ", strip=True).upper()
            for el in row.select("a")
            if el.get_text(" ", strip=True).upper() in ("WC", "WSC", "SFWC", "OWG", "QUA", "COC", "ICOC", "GP", "FC", "FIS")
        ]
        if any(c in ("COC", "ICOC", "GP", "FC", "FIS") for c in cat_tokens) and not any(
            c in TARGET_CATEGORIES for c in cat_tokens
        ):
            continue
        for c in cat_tokens:
            if c in TARGET_CATEGORIES:
                row_cat = c
                break

        is_qua = "qualification" in discipline_en.lower() or ("QUA" in cat_tokens and default_category in TARGET_CATEGORIES)
        is_team = "team" in discipline_en.lower()

        result_url = f"{BASE_URL}/DB/general/results.html?seasoncode={season}&sectorcode=JP&raceid={race_id}"

        races.append(
            RaceEvent(
                race_id=race_id,
                event_id=event_id,
                season=season,
                category=row_cat,
                place=place,
                country=country,
                race_date=race_date,
                start_time_local=time_str if re.match(r"^\d{1,2}:\d{2}$", time_str) else None,
                timezone=tz_name,
                gender=gender,
                discipline_en=discipline_en,
                is_qualification=is_qua,
                is_team=is_team,
                cancelled=cancelled,
                result_url=result_url,
                event_url=url,
                time_source="fis-db" if re.match(r"^\d{1,2}:\d{2}$", time_str) else "none",
            )
        )

    if not races:
        return []

    # Falls mindestens ein Rennen noch keine Startzeit aus der FIS-DB hat,
    # die angehängten Event-Program-PDFs laden und parsen
    needs_pdf = any(r.start_time_local is None for r in races)
    pdf_urls: list[str] = []
    for item_div in soup.select(".drop-btn__item"):
        span = item_div.find("span")
        anchor = item_div.find("a", href=True)
        if span and anchor and "program" in span.get_text(" ", strip=True).lower():
            href = anchor["href"]
            if href.endswith(".pdf") and href not in pdf_urls:
                pdf_urls.append(href)

    if needs_pdf and pdf_urls:
        all_pdf_items: list[PdfScheduleItem] = []
        hill_info: Optional[str] = None
        for pdf_url in pdf_urls:
            try:
                pdf_bytes = fetch_bytes(pdf_url)
                items, h_info = parse_pdf_schedule(pdf_bytes, season)
                all_pdf_items.extend(items)
                if h_info and not hill_info:
                    hill_info = h_info
            except Exception as exc:
                log.warning("PDF konnte nicht gelesen werden (%s): %s", pdf_url, exc)

        if hill_info:
            for r in races:
                r.hill_info = hill_info

        match_pdf_times_to_races(races, all_pdf_items)

    return races


def translate_discipline(discipline_en: str, gender: str) -> str:
    d = discipline_en.strip()
    d_low = d.lower()
    is_qua = "qualification" in d_low

    hill = ""
    if "normal hill" in d_low:
        hill = "Normalschanze"
    elif "large hill" in d_low:
        hill = "Großschanze"
    elif "flying hill" in d_low or "ski flying" in d_low:
        hill = "Skifliegen"
    elif "medium hill" in d_low:
        hill = "Mittelschanze"

    if "super team" in d_low:
        base = "Super-Team"
    elif "team" in d_low:
        base = "Mixed-Team" if gender == "a" else "Team"
    elif "flying" in d_low:
        base = "Skifliegen Einzel"
        hill = ""
    elif "individual" in d_low:
        base = "Einzel"
    else:
        base = d.replace("Qualification", "").strip()

    parts = [base]
    if hill:
        parts.append(f"({hill})")
    text = " ".join(parts)
    if is_qua:
        text = f"Qualifikation – {text}"
    return text


def format_summary(race: RaceEvent) -> str:
    meta = CATEGORY_META.get(race.category, {"short": race.category, "emoji": "🎿"})
    gender_de = GENDER_LABEL.get(race.gender, "")
    disc_de = translate_discipline(race.discipline_en, race.gender)
    prefix = "[ABGESAGT] " if race.cancelled else ""
    return f"{prefix}{meta['emoji']} {meta['short']} {gender_de}: {race.place} – {disc_de}"


def format_description(race: RaceEvent) -> str:
    meta = CATEGORY_META.get(race.category, {"name": race.category})
    gender_de = GENDER_LABEL.get(race.gender, race.gender)
    disc_de = translate_discipline(race.discipline_en, race.gender)

    lines = [
        f"Wettbewerb: FIS Skispringen – {meta['name']}",
        f"Disziplin: {disc_de} ({gender_de})",
        f"Ort: {race.place}" + (f" ({race.country})" if race.country else ""),
    ]
    if race.hill_info:
        lines.append(f"Schanze: {race.hill_info}")

    if race.start_time_local:
        source_label = "FIS Datenbank" if race.time_source == "fis-db" else "FIS Event-Programm"
        lines.append(f"Startzeit (Ortszeit): {race.start_time_local} ({race.timezone}) [Quelle: {source_label}]")
    else:
        lines.append("Startzeit: noch nicht von der FIS veröffentlicht (wird automatisch nachgetragen)")

    if race.cancelled:
        lines.append("Status: ABGESAGT")

    lines.extend([
        "",
        f"Startliste & Ergebnisse: {race.result_url}",
        f"FIS Event-Übersicht: {race.event_url}",
    ])
    return "\n".join(lines)


def ics_escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def fold_ics_line(line: str) -> str:
    """RFC 5545 Line Folding: max. 75 UTF-8 Bytes pro Zeile."""
    encoded = line.encode("utf-8")
    if len(encoded) <= 75:
        return line
    out: list[str] = []
    cur = ""
    cur_bytes = 0
    limit = 75
    for ch in line:
        ch_len = len(ch.encode("utf-8"))
        if cur_bytes + ch_len > limit:
            out.append(cur)
            cur = " " + ch
            cur_bytes = 1 + ch_len
            limit = 75
        else:
            cur += ch
            cur_bytes += ch_len
    if cur:
        out.append(cur)
    return "\r\n".join(out)


def build_ics(races: list[RaceEvent], cal_name: str, cal_desc: str, generated_utc: dt.datetime) -> str:
    dtstamp = generated_utc.strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//FIS Skispringen Auto-Kalender//DE",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{ics_escape(cal_name)}",
        f"X-WR-CALDESC:{ics_escape(cal_desc)}",
        "REFRESH-INTERVAL;VALUE=DURATION:PT12H",
        "X-PUBLISHED-TTL:PT12H",
    ]

    # Sortiert nach Datum und Uhrzeit
    sorted_races = sorted(
        races,
        key=lambda r: (
            r.race_date,
            r.start_time_local or "99:99",
            int(r.race_id) if r.race_id.isdigit() else 0,
        ),
    )

    for race in sorted_races:
        uid = f"fis-jp-race-{race.race_id}@fis-skispringen-kalender"
        summary = format_summary(race)
        description = format_description(race)
        location = f"{race.place}, {race.country}" if race.country else race.place
        status = "CANCELLED" if race.cancelled else "CONFIRMED"

        lines.append("BEGIN:VEVENT")
        lines.append(f"UID:{uid}")
        lines.append(f"DTSTAMP:{dtstamp}")

        start_utc = race.start_utc
        if start_utc:
            end_utc = start_utc + dt.timedelta(minutes=race.duration_minutes)
            lines.append(f"DTSTART:{start_utc.strftime('%Y%m%dT%H%M%SZ')}")
            lines.append(f"DTEND:{end_utc.strftime('%Y%m%dT%H%M%SZ')}")
        else:
            next_day = race.race_date + dt.timedelta(days=1)
            lines.append(f"DTSTART;VALUE=DATE:{race.race_date.strftime('%Y%m%d')}")
            lines.append(f"DTEND;VALUE=DATE:{next_day.strftime('%Y%m%d')}")

        lines.append(f"SUMMARY:{ics_escape(summary)}")
        lines.append(f"DESCRIPTION:{ics_escape(description)}")
        lines.append(f"LOCATION:{ics_escape(location)}")
        lines.append(f"URL:{race.result_url}")
        lines.append(f"STATUS:{status}")
        lines.append("TRANSP:TRANSPARENT")
        lines.append(f"CATEGORIES:Skispringen,{CATEGORY_META.get(race.category, {}).get('name', race.category)}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(fold_ics_line(l) for l in lines) + "\r\n"


def build_landing_page(
    races: list[RaceEvent],
    generated_utc: dt.datetime,
    seasons: list[int],
) -> str:
    berlin_tz = ZoneInfo("Europe/Berlin")
    gen_local = generated_utc.astimezone(berlin_tz).strftime("%d.%m.%Y, %H:%M Uhr MEZ/MESZ")
    today_local = generated_utc.astimezone(berlin_tz).date()

    upcoming = [
        r for r in sorted(
            races,
            key=lambda x: (x.race_date, x.start_time_local or "99:99"),
        )
        if r.race_date >= today_local and not r.cancelled
    ]

    with_times = sum(1 for r in races if r.start_time_local)
    rows_html = []
    for r in upcoming[:15]:
        if r.start_utc:
            dt_de = r.start_utc.astimezone(berlin_tz)
            when = dt_de.strftime("%d.%m.%Y · %H:%M Uhr")
            badge = '<span class="badge ok">Uhrzeit bestätigt</span>'
        else:
            when = r.race_date.strftime("%d.%m.%Y · Ganztägig")
            badge = '<span class="badge pending">Uhrzeit folgt</span>'

        rows_html.append(
            f"<tr>"
            f"<td>{html.escape(when)}</td>"
            f"<td><a href=\"{html.escape(r.result_url)}\" target=\"_blank\" rel=\"noopener\">"
            f"{html.escape(format_summary(r))}</a></td>"
            f"<td>{badge}</td>"
            f"</tr>"
        )

    upcoming_table = "\n".join(rows_html) if rows_html else (
        '<tr><td colspan="3">Aktuell stehen keine weiteren Springen an – die nächste Saison wird automatisch geladen.</td></tr>'
    )

    seasons_str = ", ".join(f"{s - 1}/{str(s)[-2:]}" for s in seasons)

    return f"""<!DOCTYPE html>
<html lang="de">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>FIS Skispringen – Auto-Update Kalender</title>
  <style>
    :root {{
      --bg: #0f172a;
      --card: #1e293b;
      --border: #334155;
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-hover: #0ea5e9;
      --ok: #22c55e;
      --warn: #f59e0b;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      padding: 2rem 1rem;
    }}
    .wrap {{ max-width: 900px; margin: 0 auto; }}
    h1 {{ margin: 0 0 .4rem; font-size: 1.9rem; }}
    .sub {{ color: var(--muted); margin: 0 0 1.8rem; }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
      gap: 1rem;
      margin-bottom: 2rem;
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 1.2rem;
    }}
    .card h2 {{ margin: 0 0 .35rem; font-size: 1.1rem; }}
    .card p {{ margin: 0 0 1rem; color: var(--muted); font-size: .9rem; }}
    .btns {{ display: flex; flex-wrap: wrap; gap: .5rem; }}
    a.btn, button.btn {{
      display: inline-block;
      background: var(--accent);
      color: #082f49;
      font-weight: 600;
      text-decoration: none;
      border: none;
      border-radius: 8px;
      padding: .5rem .85rem;
      font-size: .88rem;
      cursor: pointer;
    }}
    a.btn:hover, button.btn:hover {{ background: var(--accent-hover); color: #fff; }}
    a.btn.secondary, button.btn.secondary {{
      background: transparent;
      color: var(--text);
      border: 1px solid var(--border);
    }}
    a.btn.secondary:hover, button.btn.secondary:hover {{
      border-color: var(--accent);
      color: var(--accent);
    }}
    .stats {{
      display: flex; flex-wrap: wrap; gap: 1.5rem;
      font-size: .9rem; color: var(--muted);
      margin-bottom: 1.5rem;
    }}
    .stats strong {{ color: var(--text); }}
    table {{
      width: 100%; border-collapse: collapse;
      background: var(--card); border: 1px solid var(--border);
      border-radius: 12px; overflow: hidden;
    }}
    th, td {{
      text-align: left; padding: .75rem .9rem;
      border-bottom: 1px solid var(--border); font-size: .92rem;
    }}
    th {{ color: var(--muted); font-weight: 600; font-size: .82rem; text-transform: uppercase; }}
    tr:last-child td {{ border-bottom: none; }}
    td a {{ color: var(--text); text-decoration: none; }}
    td a:hover {{ color: var(--accent); text-decoration: underline; }}
    .badge {{
      display: inline-block; padding: .15rem .55rem; border-radius: 999px;
      font-size: .78rem; font-weight: 600; white-space: nowrap;
    }}
    .badge.ok {{ background: rgba(34,197,94,.18); color: #86efac; }}
    .badge.pending {{ background: rgba(245,158,11,.18); color: #fcd34d; }}
    footer {{ margin-top: 2rem; color: var(--muted); font-size: .85rem; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>🎿 FIS Skispringen – Live-Kalender</h1>
    <p class="sub">Weltcup, Nordische Ski-WM, Skiflug-WM &amp; Olympische Winterspiele – automatisch aktualisiert aus offiziellen FIS-Daten inkl. Event-Programmen.</p>

    <div class="stats">
      <div><strong>{len(races)}</strong> Termine gesamt</div>
      <div><strong>{with_times}</strong> mit exakter Startzeit</div>
      <div>Saisons: <strong>{html.escape(seasons_str)}</strong></div>
      <div>Stand: <strong>{html.escape(gen_local)}</strong></div>
    </div>

    <div class="grid">
      <div class="card">
        <h2>Komplett-Kalender (Empfohlen)</h2>
        <p>Alle Weltcups, WMs, Skiflug-WMs &amp; Olympia – Herren, Damen, Mixed inkl. Qualifikationen.</p>
        <div class="btns">
          <a class="btn sub-link" data-file="skispringen.ics" href="skispringen.ics">Abonnieren</a>
          <button class="btn secondary copy-btn" data-file="skispringen.ics">URL kopieren</button>
        </div>
      </div>

      <div class="card">
        <h2>Ohne Qualifikationen</h2>
        <p>Nur die Hauptwettkämpfe (Herren, Damen &amp; Mixed).</p>
        <div class="btns">
          <a class="btn sub-link" data-file="skispringen-ohne-quali.ics" href="skispringen-ohne-quali.ics">Abonnieren</a>
          <button class="btn secondary copy-btn" data-file="skispringen-ohne-quali.ics">URL kopieren</button>
        </div>
      </div>

      <div class="card">
        <h2>Nur Herren (+ Mixed)</h2>
        <p>Herren-Wettkämpfe &amp; Qualifikationen inkl. Mixed-Team.</p>
        <div class="btns">
          <a class="btn sub-link" data-file="skispringen-herren.ics" href="skispringen-herren.ics">Abonnieren</a>
          <button class="btn secondary copy-btn" data-file="skispringen-herren.ics">URL kopieren</button>
        </div>
      </div>

      <div class="card">
        <h2>Nur Damen (+ Mixed)</h2>
        <p>Damen-Wettkämpfe &amp; Qualifikationen inkl. Mixed-Team.</p>
        <div class="btns">
          <a class="btn sub-link" data-file="skispringen-damen.ics" href="skispringen-damen.ics">Abonnieren</a>
          <button class="btn secondary copy-btn" data-file="skispringen-damen.ics">URL kopieren</button>
        </div>
      </div>
    </div>

    <h2>Nächste Termine (MEZ/MESZ)</h2>
    <table>
      <thead>
        <tr><th>Zeit (DE)</th><th>Wettbewerb</th><th>Status</th></tr>
      </thead>
      <tbody>
        {upcoming_table}
      </tbody>
    </table>

    <footer>
      Tipp für Google Kalender: „URL kopieren“ klicken → Google Kalender im Browser öffnen → links neben „Weitere Kalender“ auf <strong>+</strong> → <strong>Per URL</strong> → Link einfügen.<br />
      Datenquelle: <a href="https://www.fis-ski.com/DB/ski-jumping/calendar-results.html" style="color:var(--accent)">fis-ski.com</a>
    </footer>
  </div>

  <script>
    function fullHttpsUrl(file) {{
      return new URL(file, window.location.href).href;
    }}
    document.querySelectorAll('.sub-link').forEach(a => {{
      const file = a.dataset.file;
      if (window.location.protocol.startsWith('http')) {{
        a.href = fullHttpsUrl(file).replace(/^https?:/, 'webcal:');
      }}
    }});
    document.querySelectorAll('.copy-btn').forEach(btn => {{
      btn.addEventListener('click', async () => {{
        const url = fullHttpsUrl(btn.dataset.file);
        await navigator.clipboard.writeText(url);
        const orig = btn.textContent;
        btn.textContent = 'Kopiert!';
        setTimeout(() => btn.textContent = orig, 1800);
      }});
    }});
  </script>
</body>
</html>
"""


def collect_all_races(seasons: list[int]) -> list[RaceEvent]:
    all_races: dict[str, RaceEvent] = {}

    for season in seasons:
        seen_event_ids: dict[str, str] = {}
        for category in TARGET_CATEGORIES:
            eids = discover_event_ids(season, category)
            log.info("Saison %d | Kategorie %-4s -> %d Stationen gefunden", season, category, len(eids))
            for eid in eids:
                # Höherwertige Kategorie (OWG/WSC/SFWC) priorisieren, falls doppelt gelistet
                if eid not in seen_event_ids or seen_event_ids[eid] == "WC":
                    seen_event_ids[eid] = category

        for eid, category in sorted(seen_event_ids.items()):
            try:
                races = parse_event_page(eid, season, category)
            except Exception as exc:
                log.warning("Fehler bei Event %s (Saison %d): %s", eid, season, exc)
                continue

            for r in races:
                # Deduplizieren über race_id
                if r.race_id not in all_races:
                    all_races[r.race_id] = r

    return list(all_races.values())


def main() -> int:
    out_dir = Path(__file__).resolve().parent / "docs"
    out_dir.mkdir(parents=True, exist_ok=True)

    now_utc = dt.datetime.now(dt.timezone.utc)
    seasons = get_target_seasons(now_utc.date())
    log.info("Starte FIS Skispringen Kalender-Sync für Saisons: %s", seasons)

    races = collect_all_races(seasons)
    if not races:
        log.error("Keine Termine von fis-ski.com geladen – breche ab, um bestehende ICS-Dateien nicht zu leeren.")
        return 1

    with_db = sum(1 for r in races if r.time_source == "fis-db")
    with_pdf = sum(1 for r in races if r.time_source == "fis-pdf")
    all_day = sum(1 for r in races if r.time_source == "none")
    log.info(
        "Gesamt: %d Termine | %d mit FIS-DB-Zeit | %d mit PDF-Programm-Zeit | %d ganztägig (Zeit folgt)",
        len(races), with_db, with_pdf, all_day,
    )

    feeds = [
        (
            "skispringen.ics",
            "FIS Skispringen (WC, WM & Olympia)",
            "Weltcup, Nordische Ski-WM, Skiflug-WM & Olympische Winterspiele – Herren, Damen & Mixed inkl. Qualifikationen.",
            races,
        ),
        (
            "skispringen-ohne-quali.ics",
            "FIS Skispringen – Nur Wettkämpfe",
            "Weltcup, WM, Skiflug-WM & Olympia – Herren, Damen & Mixed ohne Qualifikationen.",
            [r for r in races if not r.is_qualification],
        ),
        (
            "skispringen-herren.ics",
            "FIS Skispringen – Herren & Mixed",
            "Weltcup, WM, Skiflug-WM & Olympia – Herren inkl. Mixed-Team & Qualifikationen.",
            [r for r in races if r.gender in ("m", "a")],
        ),
        (
            "skispringen-damen.ics",
            "FIS Skispringen – Damen & Mixed",
            "Weltcup, WM, Skiflug-WM & Olympia – Damen inkl. Mixed-Team & Qualifikationen.",
            [r for r in races if r.gender in ("l", "a")],
        ),
    ]

    for filename, name, desc, subset in feeds:
        ics_content = build_ics(subset, name, desc, now_utc)
        (out_dir / filename).write_text(ics_content, encoding="utf-8", newline="")
        log.info("Geschrieben: %s (%d Termine)", out_dir / filename, len(subset))

    # Landing Page + JSON-Status schreiben
    landing = build_landing_page(races, now_utc, seasons)
    (out_dir / "index.html").write_text(landing, encoding="utf-8")

    summary_json = {
        "generated_utc": now_utc.isoformat(),
        "seasons": seasons,
        "total_events": len(races),
        "timed_from_fis_db": with_db,
        "timed_from_fis_pdf": with_pdf,
        "all_day_pending": all_day,
    }
    (out_dir / "status.json").write_text(json.dumps(summary_json, indent=2), encoding="utf-8")
    log.info("Fertig! Landing-Page: %s", out_dir / "index.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
