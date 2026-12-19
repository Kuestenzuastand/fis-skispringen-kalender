#!/usr/bin/env python3
"""
Automatischer ICS-Kalender-Generator für FIS Skispringen
(Weltcup, Nordische Ski-WM, Skiflug-WM & Olympische Winterspiele).

Features:
- Zieht offizielle Wettkampfdaten für aktuelle & kommende Saison von fis-ski.com
- Reicht fehlende Startzeiten aus den offiziellen FIS Event-Program-PDFs nach
- Ergänzt bei anstehenden Springen den direkten FIS-Live-Ticker-Link (über Codex)
- Trägt bei abgeschlossenen Springen die offiziellen Top-10-Ergebnisse (spoilerfrei
  in der Beschreibung, inkl. Weiten & Punkten) ein
- Lädt die aktuellen Top 10 im Gesamtweltcup (Herren & Damen) für Kalender & Übersicht
"""

from __future__ import annotations

import concurrent.futures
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
LIVE_BASE_URL = "https://live.fis-ski.com"
USER_AGENT = "Mozilla/5.0 (compatible; FIS-Skispringen-Kalender/1.1)"
HTTP_TIMEOUT = 25
MAX_WORKERS = 5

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

TEAM_NAME_DE = {
    "AUSTRIA": "Österreich",
    "GERMANY": "Deutschland",
    "NORWAY": "Norwegen",
    "SLOVENIA": "Slowenien",
    "JAPAN": "Japan",
    "POLAND": "Polen",
    "SWITZERLAND": "Schweiz",
    "FINLAND": "Finnland",
    "ITALY": "Italien",
    "FRANCE": "Frankreich",
    "UNITED STATES OF AMERICA": "USA",
    "USA": "USA",
    "CANADA": "Kanada",
    "CZECHIA": "Tschechien",
    "CZECH REPUBLIC": "Tschechien",
    "CHINA": "China",
    "PEOPLES REPUBLIC OF CHINA": "China",
    "KAZAKHSTAN": "Kasachstan",
    "ESTONIA": "Estland",
    "SWEDEN": "Schweden",
    "ROMANIA": "Rumänien",
    "UKRAINE": "Ukraine",
    "BULGARIA": "Bulgarien",
    "KOREA": "Südkorea",
    "TURKIYE": "Türkei",
}


@dataclass
class PdfScheduleItem:
    event_date: dt.date
    time_str: str
    kind: str  # "qua" or "comp"
    raw_line: str
    ref_date: Optional[dt.date] = None
    gender: Optional[str] = None
    is_team: Optional[bool] = None
    is_qua_tag: Optional[bool] = None
    used: bool = False


@dataclass
class ResultEntry:
    rank: int
    name: str
    nation: str
    points: str
    distances: list[str] = field(default_factory=list)


@dataclass
class StandingEntry:
    rank: int
    name: str
    nation: str
    points: int
    competitor_id: Optional[str] = None


@dataclass
class RaceEvent:
    race_id: str
    event_id: str
    season: int
    category: str
    place: str
    country: str
    race_date: dt.date
    start_time_local: Optional[str]
    timezone: str
    gender: str  # m, l, a
    discipline_en: str
    is_qualification: bool
    is_team: bool
    cancelled: bool
    result_url: str
    event_url: str
    codex: Optional[str] = None
    time_source: str = "none"
    hill_info: Optional[str] = None
    results_top10: list[ResultEntry] = field(default_factory=list)
    include_standings_gender: Optional[str] = None  # "m" oder "l" für GWC-Block im Kalender

    @property
    def live_url(self) -> str:
        if self.codex:
            return f"{LIVE_BASE_URL}/jp-{self.codex}/results-pda.htm"
        return f"{BASE_URL}/DB/ski-jumping/live.html"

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
            log.warning(
                "Zeitzonenfehler für Race %s (%s %s %s): %s",
                self.race_id, self.race_date, self.start_time_local, self.timezone, exc,
            )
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
    """
    today = today or dt.date.today()
    current_season = today.year + 1 if today.month >= 5 else today.year
    return [current_season, current_season + 1]


def format_person_or_team_name(raw_name: str, is_team: bool = False) -> str:
    clean = " ".join(raw_name.split())
    if not clean:
        return clean

    upper = clean.upper()
    if is_team or upper in TEAM_NAME_DE:
        return TEAM_NAME_DE.get(upper, clean.title())

    # FIS-Format: "NACHNAME Vorname" (z. B. "LANISEK Anze", "SUNDAL Kristoffer Eriksen")
    tokens = clean.split()
    surname_parts: list[str] = []
    given_parts: list[str] = []
    in_surname = True
    for tok in tokens:
        # Ein Nachnamen-Token besteht aus Großbuchstaben (ggf. mit Bindestrich)
        letters = re.sub(r"[^A-Za-zÀ-ÖØ-öø-ÿ]", "", tok)
        if in_surname and letters and letters.isupper():
            surname_parts.append(tok.title())
        else:
            in_surname = False
            given_parts.append(tok)

    if given_parts and surname_parts:
        return " ".join(given_parts + surname_parts)
    return clean.title() if clean.isupper() else clean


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
    reader = PdfReader(io.BytesIO(pdf_bytes))
    full_text = "\n".join((p.extract_text() or "") for p in reader.pages)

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

        tm = time_row_re.match(line)
        if not tm:
            continue

        time_str = tm.group(1)
        if len(time_str) == 4:
            time_str = "0" + time_str
        rest = tm.group(2)
        rest_low = rest.lower()

        # Zuerst explizit auf "Competition start" / "Start Qualification" prüfen,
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
    if not pdf_items:
        return

    def gender_matches(race: RaceEvent, item: PdfScheduleItem) -> bool:
        if item.gender is None:
            return True
        return race.gender == item.gender

    def team_matches(race: RaceEvent, item: PdfScheduleItem) -> bool:
        if item.is_team is None:
            return True
        return race.is_team == item.is_team

    def kind_matches(race: RaceEvent, item: PdfScheduleItem) -> bool:
        return (item.kind == "qua") == race.is_qualification

    def try_match(race: RaceEvent, predicate) -> Optional[PdfScheduleItem]:
        for item in pdf_items:
            if not item.used and predicate(race, item):
                item.used = True
                return item
        return None

    for race in races:
        if race.start_time_local:
            continue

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
        if not hit:
            hit = try_match(
                race,
                lambda r, it: (
                    it.event_date == r.race_date
                    and kind_matches(r, it)
                    and gender_matches(r, it)
                ),
            )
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
            if hit.event_date != race.race_date and abs((hit.event_date - race.race_date).days) == 1:
                race.race_date = hit.event_date
            race.time_source = "fis-pdf"


def parse_event_page(event_id: str, season: int, default_category: str) -> list[RaceEvent]:
    url = f"{BASE_URL}/DB/general/event-details.html?sectorcode=JP&eventid={event_id}&seasoncode={season}"
    page = fetch_text(url)
    soup = BeautifulSoup(page, "html.parser")

    h1 = soup.find("h1")
    place, country = parse_venue_heading(h1.get_text(" ", strip=True) if h1 else f"Event {event_id}")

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

        # 4-stelliger FIS-Codex für den direkten Live-Ticker-Link (z. B. 0010 -> jp-0010)
        codex: Optional[str] = None
        for a in row.select('a[href*="raceid="]'):
            txt = a.get_text(" ", strip=True)
            if re.fullmatch(r"\d{4}", txt):
                codex = txt
                break

        clip = row.select_one(".clip")
        discipline_en = clip.get_text(" ", strip=True) if clip else "Competition"

        gender = "m"
        gender_el = row.select_one('[class*="gender__item_"]')
        if gender_el:
            for cls in gender_el.get("class", []):
                if cls.startswith("gender__item_"):
                    g = cls.replace("gender__item_", "").lower()
                    if g in ("m", "l", "w", "a"):
                        gender = "l" if g == "w" else g

        row_text_low = row.get_text(" ", strip=True).lower()
        cancelled = bool(row.select_one(".status__item_cancelled")) or "cancelled" in row_text_low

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
                codex=codex,
                time_source="fis-db" if re.match(r"^\d{1,2}:\d{2}$", time_str) else "none",
            )
        )

    if not races:
        return []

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


def extract_codex_from_html(page: str) -> Optional[str]:
    m = re.search(r'competitionCodex["\']?\s*:\s*["\']?(\d{1,4})', page, re.I)
    if m:
        return m.group(1).zfill(4)
    m = re.search(r"\bCODEX\b[^0-9]{1,20}(\d{3,4})\b", page, re.I)
    if m:
        return m.group(1).zfill(4)
    return None


def fetch_race_results_top10(race: RaceEvent) -> list[ResultEntry]:
    """Liest die offiziellen Top-10-Ergebnisse eines abgeschlossenen Springens (und rettet ggf. den FIS-Codex)."""
    try:
        page = fetch_text(race.result_url)
    except Exception as exc:
        log.warning("Ergebnisse für Race %s nicht abrufbar: %s", race.race_id, exc)
        return []

    if not race.codex:
        found_codex = extract_codex_from_html(page)
        if found_codex:
            race.codex = found_codex

    soup = BeautifulSoup(page, "html.parser")
    rows = soup.select("#events-info-results a.table-row")
    if not rows:
        return []

    entries: list[ResultEntry] = []
    for row in rows:
        classes = row.get("class") or []
        if "table-row_theme_additional" in classes:
            continue

        rank_el = row.select_one("div.g-lg-1.bold")
        if not rank_el:
            continue
        rank_txt = rank_el.get_text(" ", strip=True)
        if not rank_txt.isdigit():
            continue
        rank = int(rank_txt)
        if rank > 10:
            break

        name_el = row.select_one("div.g-lg.justify-left.bold")
        raw_name = name_el.get_text(" ", strip=True) if name_el else ""
        if not raw_name:
            continue

        nation_el = row.select_one(".country__name-short")
        nation = nation_el.get_text(" ", strip=True) if nation_el else ""

        pts_el = row.select_one("div.blue.bold")
        points = pts_el.get_text(" ", strip=True) if pts_el else ""

        # Sprungweiten (1. & ggf. 2. Durchgang) aus .split-row__item auslesen
        distances: list[str] = []
        if not race.is_team:
            for split_item in row.select(".split-row__item"):
                cols = split_item.select("div.g-lg.g-md.g-sm.justify-right")
                if cols:
                    dist_txt = cols[0].get_text(" ", strip=True)
                    if re.match(r"^\d{2,3}(?:\.\d)?$", dist_txt):
                        distances.append(dist_txt)

        entries.append(
            ResultEntry(
                rank=rank,
                name=format_person_or_team_name(raw_name, is_team=race.is_team),
                nation=nation,
                points=points,
                distances=distances,
            )
        )
        if len(entries) >= 10:
            break

    return entries


def _parse_fis_points_int(raw: str) -> Optional[int]:
    cleaned = re.sub(r"['\u2019,\s]", "", raw.strip())
    if not cleaned:
        return None
    try:
        return int(round(float(cleaned)))
    except ValueError:
        return None


def _parse_cup_standings_rows(soup: BeautifulSoup, is_nations: bool = False) -> list[StandingEntry]:
    rows = soup.select("a.table-row")
    entries: list[StandingEntry] = []
    seen_keys: set[str] = set()

    for row in rows:
        name_el = row.select_one("div.g-lg-4.justify-left.bold")
        if not name_el:
            continue
        raw_name = name_el.get_text(" ", strip=True)
        nation_el = row.select_one(".country__name-short")
        nation = nation_el.get_text(" ", strip=True) if nation_el else ""

        href = str(row.get("href", ""))
        cid_match = re.search(r"competitorid=(\d+)", href)
        competitor_id = None if is_nations else (cid_match.group(1) if cid_match else None)
        dedup_key = competitor_id or f"{raw_name.lower()}|{nation}"
        if dedup_key in seen_keys:
            continue

        num_els = row.select("div.g-lg-8.justify-right.bold")
        if len(num_els) < 2:
            continue
        rank_val = _parse_fis_points_int(num_els[0].get_text(" ", strip=True))
        pts_val = _parse_fis_points_int(num_els[1].get_text(" ", strip=True))
        if rank_val is None or pts_val is None:
            continue

        seen_keys.add(dedup_key)
        display_name = format_person_or_team_name(raw_name, is_team=is_nations)
        entries.append(
            StandingEntry(
                rank=rank_val,
                name=display_name,
                nation=nation,
                points=pts_val,
                competitor_id=competitor_id,
            )
        )
    return entries


def fetch_cup_standings(
    season: int,
    cup_code: str,
    discipline_code: str,
    gender_code: str,
) -> tuple[list[StandingEntry], set[str]]:
    """Liest eine FIS-Cup-Wertung inkl. verfügbarer disciplinecode-Optionen."""
    url = (
        f"{BASE_URL}/DB/ski-jumping/cup-standings.html"
        f"?sectorcode=JP&seasoncode={season}&cupcode={cup_code}&disciplinecode={discipline_code}&gendercode={gender_code}"
    )
    try:
        page = fetch_text(url)
    except Exception as exc:
        log.warning("Cup-Standings (%s/%s/%s, Saison %d) nicht abrufbar: %s", cup_code, discipline_code, gender_code, season, exc)
        return [], set()

    soup = BeautifulSoup(page, "html.parser")
    disc_select = soup.find("select", attrs={"name": "disciplinecode"})
    avail_discs: set[str] = set()
    if disc_select:
        for opt in disc_select.find_all("option"):
            val = str(opt.get("value", "")).strip()
            if val:
                avail_discs.add(val)

    # FIS fällt bei fehlender Saison/Wertung still auf eine andere Saison oder Gesamt-WC zurück!
    # Deshalb die tatsächlich ausgewählten <select>-Optionen prüfen.
    def _selected_val(select_name: str) -> Optional[str]:
        sel = soup.find("select", attrs={"name": select_name})
        if not sel:
            return None
        opt = sel.find("option", attrs={"selected": True})
        return str(opt.get("value", "")).strip() if opt else None

    sel_season = _selected_val("seasoncode")
    sel_cup = _selected_val("cupcode")
    sel_disc = _selected_val("disciplinecode")
    if sel_season and sel_season != str(season):
        return [], avail_discs
    if sel_cup and sel_cup.upper() != cup_code.upper():
        return [], avail_discs
    if discipline_code != "ALL" and sel_disc and sel_disc.upper() != discipline_code.upper():
        return [], avail_discs

    is_nations = cup_code.startswith("NC-")
    return _parse_cup_standings_rows(soup, is_nations=is_nations), avail_discs


def fetch_overall_wc_standings(season: int, gender_code: str) -> list[StandingEntry]:
    """Liest die vollständige FIS-Gesamtweltcup-Liste (gender_code: 'M' oder 'W') inkl. competitor_id."""
    entries, _ = fetch_cup_standings(season, "WC", "ALL", gender_code)
    return entries


def _serialize_standings(entries: list[StandingEntry]) -> list[dict]:
    return [
        {
            "rank": s.rank,
            "name": s.name,
            "nation": s.nation,
            "points": s.points,
            "competitorId": s.competitor_id,
        }
        for s in entries
    ]


def _standings_signature(entries: list[StandingEntry]) -> list[tuple[str, int]]:
    return [(e.name, e.points) for e in entries[:5]]


def fetch_season_all_cups(season: int, now_utc: dt.datetime) -> dict:
    """Lädt alle offiziellen FIS-Wertungen einer Saison (WC, 4H, SF, RAW, NC, GP, COC) für Herren & Damen."""
    cups_out: dict[str, dict[str, list[dict]]] = {"m": {}, "l": {}}
    for g_key, g_code in (("m", "M"), ("l", "W")):
        wc_entries, _ = fetch_cup_standings(season, "WC", "ALL", g_code)
        wc_sig = _standings_signature(wc_entries)
        if wc_entries:
            cups_out[g_key]["WC"] = _serialize_standings(wc_entries)

        # Sub-Cups (Vierschanzentournee 4H, Skiflug-WC SF, RAW AIR) direkt abrufen;
        # falls FIS bei fehlendem Sub-Cup still auf Overall (WC) zurückfällt, anhand der Signatur filtern!
        for sub_code in ("4H", "SF", "RAW"):
            sub_entries, _ = fetch_cup_standings(season, "WC", sub_code, g_code)
            if sub_entries and _standings_signature(sub_entries) != wc_sig:
                cups_out[g_key][sub_code] = _serialize_standings(sub_entries)

        # Nationencup, Sommer Grand Prix & Continental Cup
        for out_key, fis_cup in (("NC", "NC-WC"), ("GP", "GP"), ("COC", "COC")):
            extra_entries, _ = fetch_cup_standings(season, fis_cup, "ALL", g_code)
            if extra_entries:
                cups_out[g_key][out_key] = _serialize_standings(extra_entries)

    return {
        "seasonCode": season,
        "seasonLabel": f"{season - 1}/{str(season)[-2:]}",
        "cups": cups_out,
        "fetchedAt": now_utc.isoformat(),
    }


def sync_multi_season_standings(
    current_season: int,
    standings_dir: Path,
    now_utc: dt.datetime,
    history_years: int = 10,
) -> list[int]:
    """Synchronisiert aktuelle Saison immer frisch + historische Saisons einmalig (werden danach gecacht)."""
    standings_dir.mkdir(parents=True, exist_ok=True)
    target_seasons = [current_season - i for i in range(history_years)]
    to_fetch: list[int] = []
    for s in target_seasons:
        out_path = standings_dir / f"{s}.json"
        if s >= current_season or not out_path.exists():
            to_fetch.append(s)

    if to_fetch:
        log.info("Synchronisiere FIS-Cup-Wertungen (WC/4H/SF/RAW/NC/GP/COC) für Saisons: %s", to_fetch)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            fut_map = {pool.submit(fetch_season_all_cups, s, now_utc): s for s in to_fetch}
            for fut in concurrent.futures.as_completed(fut_map):
                s = fut_map[fut]
                try:
                    payload = fut.result()
                except Exception as exc:
                    log.warning("Fehler bei Saison-Standings %d: %s", s, exc)
                    continue
                if payload["cups"]["m"] or payload["cups"]["l"]:
                    (standings_dir / f"{s}.json").write_text(
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                        encoding="utf-8",
                    )

    available = sorted(
        [int(p.stem) for p in standings_dir.glob("*.json") if p.stem.isdigit()],
        reverse=True,
    )
    (standings_dir / "index.json").write_text(
        json.dumps({"seasons": available, "updatedAt": now_utc.isoformat()}, ensure_ascii=False),
        encoding="utf-8",
    )
    log.info("Multi-Saison-Standings bereit: %d Saisons (%s)", len(available), available)
    return available


def _detect_four_hills(cat_code: str, place: str, month: int, day: int) -> bool:
    if cat_code != "WC":
        return False
    if not re.search(r"oberstdorf|garmisch|innsbruck|bischofshofen", place, re.I):
        return False
    return (month == 12 and day >= 26) or (month == 1 and day <= 8)


def _detect_ski_flying(cat_code: str, place: str, discipline: str) -> bool:
    if cat_code == "SFWC":
        return True
    if re.search(r"flying|skiflug", discipline, re.I):
        return True
    if cat_code == "WC" and re.search(r"planica|vikersund|kulm|mitterndorf|tauplitz|harrachov", place, re.I):
        return True
    return False


def fetch_athlete_career_profile(competitor_id: str, now_utc: dt.datetime) -> Optional[dict]:
    """Lädt das vollständige saisonübergreifende FIS-Karriereprofil eines Athleten."""
    url = (
        f"{BASE_URL}/DB/general/athlete-biography.html"
        f"?sectorcode=JP&competitorid={competitor_id}&type=result&limit=1000"
    )
    try:
        page = fetch_text(url)
    except Exception as exc:
        log.warning("Karriereprofil %s nicht abrufbar: %s", competitor_id, exc)
        return None

    soup = BeautifulSoup(page, "html.parser")
    h1 = soup.select_one("h1.athlete-profile__name")
    if h1:
        for tag in h1.select("button, audio"):
            tag.decompose()
        raw_name = " ".join(h1.get_text(" ", strip=True).split())
        # Nachname am Ende (GROSSBUCHSTABEN) in Title Case umwandeln
        parts = raw_name.split()
        name = " ".join(p.title() if len(p) >= 2 and p.isupper() else p for p in parts)
    else:
        name = f"Athlet #{competitor_id}"

    club_el = soup.select_one(".athlete-profile__team")
    club = club_el.get_text(" ", strip=True) if club_el else None

    country_wrap = soup.select_one(".athlete-profile__country")
    nat_short_el = country_wrap.select_one(".country__name-short") if country_wrap else None
    nat_full_el = country_wrap.select_one(".country__name") if country_wrap else None
    nation = nat_short_el.get_text(" ", strip=True).upper() if nat_short_el else ""
    country_name = nat_full_el.get_text(" ", strip=True) if nat_full_el else None

    def profile_field(field_id: str) -> Optional[str]:
        li = soup.find("li", id=field_id)
        if not li:
            return None
        val_el = li.select_one(".profile-info__value")
        val = val_el.get_text(" ", strip=True) if val_el else ""
        return val or None

    fis_code = profile_field("FIS Code")
    birthdate = profile_field("Birthdate")
    age_txt = profile_field("Age")
    age = int(age_txt) if age_txt and age_txt.isdigit() else None
    status = profile_field("Status")
    skis = profile_field("Skis")

    results_body = soup.find(id="results-body")
    rows = results_body.select("a.table-row") if results_body else []
    results: list[dict] = []
    seasons_set: set[str] = set()

    for row in rows:
        href = str(row.get("href", ""))
        rid_m = re.search(r"raceid=(\d+)", href)
        if not rid_m:
            continue
        race_id = rid_m.group(1)

        date_el = row.select_one("div.g-xs-4.justify-left")
        date_txt = date_el.get_text(" ", strip=True) if date_el else ""
        dm = re.match(r"^(\d{2})-(\d{2})-(\d{4})$", date_txt)
        if not dm:
            continue
        day, month, year = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
        iso_date = f"{year:04d}-{month:02d}-{day:02d}"
        season_code = year + 1 if month >= 7 else year
        season_str = f"{season_code - 1}/{str(season_code)[-2:]}"

        place_el = row.select_one("div.g-md.g-lg.justify-left.hidden-sm-down")
        place = place_el.get_text(" ", strip=True) if place_el else ""

        ctry_el = row.select_one(".country__name-short")
        country = ctry_el.get_text(" ", strip=True).upper() if ctry_el else ""

        cat_code_el = row.select_one("div.hidden-sm-up")
        cat_name_el = row.select_one("div.g-md-5.g-lg-5.justify-left.hidden-sm-down")
        disc_el = row.select_one("div.g-md-3.g-lg-3.justify-left.hidden-sm-down")
        pos_el = row.select_one("div.g-xs-24.g-sm.g-md.g-lg.justify-right")

        cat_code = cat_code_el.get_text(" ", strip=True).upper() if cat_code_el else "OTHER"
        cat_name = cat_name_el.get_text(" ", strip=True) if cat_name_el else cat_code
        discipline = disc_el.get_text(" ", strip=True) if disc_el else "Individual"
        pos_text = pos_el.get_text(" ", strip=True) if pos_el else "—"
        pos_num = int(pos_text) if pos_text.isdigit() else None

        seasons_set.add(season_str)
        results.append(
            {
                "raceId": race_id,
                "date": iso_date,
                "season": season_str,
                "seasonCode": season_code,
                "place": place,
                "country": country,
                "categoryCode": cat_code,
                "categoryName": cat_name,
                "discipline": discipline,
                "position": pos_num,
                "positionText": pos_text or "—",
                "isFourHills": _detect_four_hills(cat_code, place, month, day),
                "isSkiFlying": _detect_ski_flying(cat_code, place, discipline),
                "isTeam": bool(re.search(r"team|mixed", discipline, re.I)),
                "isQualification": bool(re.search(r"qual", discipline, re.I)),
                "fisUrl": href if href.startswith("http") else f"{BASE_URL}{href}",
            }
        )

    return {
        "competitorId": competitor_id,
        "fisCode": fis_code,
        "name": name,
        "nation": nation,
        "countryName": country_name,
        "club": club,
        "birthdate": birthdate,
        "age": age,
        "status": status,
        "skis": skis,
        "fisProfileUrl": f"{BASE_URL}/DB/general/athlete-biography.html?sectorcode=JP&competitorid={competitor_id}&type=result",
        "seasons": sorted(seasons_set, reverse=True),
        "results": results,
        "fetchedAt": now_utc.isoformat(),
    }


def build_championship_medals_json(
    athletes_dir: Path,
    out_file: Path,
    now_utc: dt.datetime,
) -> int:
    """Aggregiert alle WM-, Skiflug-WM- & Olympia-Podestplätze (1.–3.) aus den gespeicherten Athleten-Profilen."""
    cat_labels = {
        "OWG": "Olympische Winterspiele",
        "WSC": "Nordische Ski-WM",
        "SFWC": "Skiflug-WM",
    }
    events_map: dict[str, dict] = {}
    if not athletes_dir.exists():
        return 0

    for p in athletes_dir.glob("*.json"):
        try:
            prof = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        cid = str(prof.get("competitorId", p.stem))
        name = str(prof.get("name", ""))
        nation = str(prof.get("nation", "")).upper()
        for r in prof.get("results", []):
            cat = str(r.get("categoryCode", "")).upper()
            pos = r.get("position")
            if cat not in cat_labels or pos not in (1, 2, 3):
                continue
            if r.get("isQualification"):
                continue
            rid = str(r.get("raceId", ""))
            if not rid:
                continue
            ev = events_map.get(rid)
            if not ev:
                ev = {
                    "raceId": rid,
                    "date": r.get("date", ""),
                    "season": r.get("season", ""),
                    "categoryCode": cat,
                    "categoryLabel": cat_labels[cat],
                    "place": r.get("place", ""),
                    "country": r.get("country", ""),
                    "discipline": r.get("discipline", "Individual"),
                    "fisUrl": r.get("fisUrl", ""),
                    "gold": [],
                    "silver": [],
                    "bronze": [],
                }
                events_map[rid] = ev
            slot = "gold" if pos == 1 else "silver" if pos == 2 else "bronze"
            if not any(x["competitorId"] == cid for x in ev[slot]):
                ev[slot].append({"name": name, "nation": nation, "competitorId": cid})

    events = sorted(events_map.values(), key=lambda e: (e["date"], e["raceId"]), reverse=True)

    # Medaillenspiegel nach Nation (bei Team-Events zählt jede Nation pro Event-Slot 1x)
    nation_counts: dict[str, dict] = {}
    for ev in events:
        for slot in ("gold", "silver", "bronze"):
            seen_nats = {m["nation"] for m in ev[slot] if m["nation"]}
            for nat in seen_nats:
                row = nation_counts.setdefault(nat, {"nation": nat, "gold": 0, "silver": 0, "bronze": 0, "total": 0})
                row[slot] += 1
                row["total"] += 1

    nation_table = sorted(
        nation_counts.values(),
        key=lambda x: (-x["gold"], -x["silver"], -x["bronze"], x["nation"]),
    )

    payload = {
        "events": events,
        "nationTable": nation_table,
        "generatedAt": now_utc.isoformat(),
    }
    out_file.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log.info("Großereignis-Medaillenspiegel gespeichert: %d Events, %d Nationen -> %s", len(events), len(nation_table), out_file)
    return len(events)


def sync_athlete_careers(
    standings: dict[str, list[StandingEntry]],
    athletes_dir: Path,
    now_utc: dt.datetime,
) -> int:
    athletes_dir.mkdir(parents=True, exist_ok=True)
    comp_ids: list[str] = []
    seen: set[str] = set()
    for g in ("m", "l"):
        for s in standings.get(g, []):
            if s.competitor_id and s.competitor_id not in seen:
                seen.add(s.competitor_id)
                comp_ids.append(s.competitor_id)

    if not comp_ids:
        return 0

    log.info("Lade saisonübergreifende FIS-Karriereprofile für %d Weltcup-Athleten...", len(comp_ids))
    written = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        fut_map = {pool.submit(fetch_athlete_career_profile, cid, now_utc): cid for cid in comp_ids}
        for fut in concurrent.futures.as_completed(fut_map):
            cid = fut_map[fut]
            try:
                prof = fut.result()
            except Exception as exc:
                log.warning("Fehler bei Karriereprofil %s: %s", cid, exc)
                continue
            if prof and prof.get("results"):
                (athletes_dir / f"{cid}.json").write_text(
                    json.dumps(prof, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
                written += 1

    log.info("Karriereprofile gespeichert: %d / %d in %s", written, len(comp_ids), athletes_dir)
    return written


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
    """Spoilerfreier Termin-Titel (Ergebnisse stehen nur in der Beschreibung)."""
    meta = CATEGORY_META.get(race.category, {"short": race.category, "emoji": "🎿"})
    gender_de = GENDER_LABEL.get(race.gender, "")
    disc_de = translate_discipline(race.discipline_en, race.gender)
    prefix = "[ABGESAGT] " if race.cancelled else ""
    return f"{prefix}{meta['emoji']} {meta['short']} {gender_de}: {race.place} – {disc_de}"


def format_description(race: RaceEvent, standings: dict[str, list[StandingEntry]]) -> str:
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

    # Offizielles Endergebnis (Top 10) – spoilerfrei erst beim Öffnen sichtbar
    if race.results_top10:
        lines.append("")
        lines.append("🏁 Offizielles Ergebnis (Top 10):")
        for e in race.results_top10:
            medal = {1: "🥇 ", 2: "🥈 ", 3: "🥉 "}.get(e.rank, f"{e.rank}. ")
            dist_part = f" · {' / '.join(d + 'm' for d in e.distances)}" if e.distances else ""
            pts_part = f" · {e.points} Pkt." if e.points else ""
            nat_part = f" ({e.nation})" if e.nation and not race.is_team else ""
            lines.append(f"{medal}{e.name}{nat_part}{dist_part}{pts_part}")
    elif not race.cancelled:
        lines.append("")
        lines.append(f"🔴 FIS Live-Ticker: {race.live_url}")

    # Aktueller Gesamtweltcup (Top 10) beim jeweils neuesten abgeschlossenen & nächsten anstehenden WC
    if race.include_standings_gender and standings.get(race.include_standings_gender):
        g_label = GENDER_LABEL.get(race.include_standings_gender, "")
        lines.append("")
        lines.append(f"🏆 Aktueller Gesamtweltcup {g_label} (Top 10):")
        for s in standings[race.include_standings_gender][:10]:
            lines.append(f"{s.rank}. {s.name} ({s.nation}) – {s.points} Pkt.")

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
    encoded = line.encode("utf-8")
    if len(encoded) <= 75:
        return line
    out: list[str] = []
    cur = ""
    cur_bytes = 0
    for ch in line:
        ch_len = len(ch.encode("utf-8"))
        if cur_bytes + ch_len > 75:
            out.append(cur)
            cur = " " + ch
            cur_bytes = 1 + ch_len
        else:
            cur += ch
            cur_bytes += ch_len
    if cur:
        out.append(cur)
    return "\r\n".join(out)


def build_ics(
    races: list[RaceEvent],
    standings: dict[str, list[StandingEntry]],
    cal_name: str,
    cal_desc: str,
    generated_utc: dt.datetime,
) -> str:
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
        description = format_description(race, standings)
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
        lines.append(f"URL:{race.result_url if race.results_top10 else race.live_url}")
        lines.append(f"STATUS:{status}")
        lines.append("TRANSP:TRANSPARENT")
        lines.append(f"CATEGORIES:Skispringen,{CATEGORY_META.get(race.category, {}).get('name', race.category)}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(fold_ics_line(l) for l in lines) + "\r\n"


def render_standings_table(entries: list[StandingEntry], empty_msg: str) -> str:
    if not entries:
        return f'<tr><td colspan="4">{html.escape(empty_msg)}</td></tr>'
    rows = []
    for s in entries:
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(s.rank, f"{s.rank}.")
        rows.append(
            f"<tr>"
            f"<td class=\"num\">{medal}</td>"
            f"<td><strong>{html.escape(s.name)}</strong></td>"
            f"<td><span class=\"nat\">{html.escape(s.nation)}</span></td>"
            f"<td class=\"num\"><strong>{s.points}</strong></td>"
            f"</tr>"
        )
    return "\n".join(rows)


def build_landing_page(
    races: list[RaceEvent],
    standings: dict[str, list[StandingEntry]],
    generated_utc: dt.datetime,
    seasons: list[int],
) -> str:
    berlin_tz = ZoneInfo("Europe/Berlin")
    gen_local = generated_utc.astimezone(berlin_tz).strftime("%d.%m.%Y, %H:%M Uhr MEZ/MESZ")
    today_local = generated_utc.astimezone(berlin_tz).date()

    sorted_all = sorted(races, key=lambda x: (x.race_date, x.start_time_local or "99:99"))
    upcoming = [r for r in sorted_all if r.race_date >= today_local and not r.cancelled and not r.results_top10]
    finished = [r for r in reversed(sorted_all) if r.results_top10 and not r.is_qualification]

    with_times = sum(1 for r in races if r.start_time_local)
    with_results = sum(1 for r in races if r.results_top10)

    # Nächste Termine inkl. Live-Ticker-Link
    upcoming_rows = []
    for r in upcoming[:15]:
        if r.start_utc:
            dt_de = r.start_utc.astimezone(berlin_tz)
            when = dt_de.strftime("%d.%m.%Y · %H:%M Uhr")
            badge = '<span class="badge ok">Bestätigt</span>'
        else:
            when = r.race_date.strftime("%d.%m.%Y · Ganztägig")
            badge = '<span class="badge pending">Uhrzeit folgt</span>'

        live_btn = (
            f'<a class="mini-link" href="{html.escape(r.live_url)}" target="_blank" rel="noopener">🔴 Live</a>'
            if r.codex
            else f'<a class="mini-link" href="{html.escape(r.event_url)}" target="_blank" rel="noopener">Info</a>'
        )
        upcoming_rows.append(
            f"<tr>"
            f"<td>{html.escape(when)}</td>"
            f"<td><a href=\"{html.escape(r.result_url)}\" target=\"_blank\" rel=\"noopener\">"
            f"{html.escape(format_summary(r))}</a></td>"
            f"<td>{badge}</td>"
            f"<td>{live_btn}</td>"
            f"</tr>"
        )
    upcoming_table = "\n".join(upcoming_rows) if upcoming_rows else (
        '<tr><td colspan="4">Aktuell stehen keine weiteren Springen an – die nächste Saison wird automatisch geladen.</td></tr>'
    )

    # Letzte Ergebnisse (einklappbare Top 10 gegen Spoiler!)
    result_cards = []
    for r in finished[:8]:
        date_str = r.race_date.strftime("%d.%m.%Y")
        podium_rows = []
        for e in r.results_top10:
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(e.rank, f"{e.rank}.")
            dist_str = " / ".join(d + "m" for d in e.distances) if e.distances else "–"
            nat_html = f' <span class="nat">{html.escape(e.nation)}</span>' if e.nation and not r.is_team else ""
            podium_rows.append(
                f"<tr>"
                f"<td class=\"num\">{medal}</td>"
                f"<td>{html.escape(e.name)}{nat_html}</td>"
                f"<td class=\"muted\">{html.escape(dist_str)}</td>"
                f"<td class=\"num\"><strong>{html.escape(e.points)}</strong></td>"
                f"</tr>"
            )
        result_cards.append(
            f"""<details class="res-card">
  <summary>
    <span class="res-date">{html.escape(date_str)}</span>
    <span class="res-title">{html.escape(format_summary(r))}</span>
    <span class="badge ok">Top 10 anzeigen</span>
  </summary>
  <div class="res-body">
    <table>
      <thead><tr><th>#</th><th>Athlet / Team</th><th>Weiten</th><th class="num">Punkte</th></tr></thead>
      <tbody>{''.join(podium_rows)}</tbody>
    </table>
    <p class="res-foot"><a href="{html.escape(r.result_url)}" target="_blank" rel="noopener">Komplettes Ergebnis auf fis-ski.com →</a></p>
  </div>
</details>"""
        )
    results_section = "\n".join(result_cards) if result_cards else (
        '<p class="muted">Noch keine abgeschlossenen Wettkämpfe in der aktuellen Saison.</p>'
    )

    men_gwc_html = render_standings_table(standings.get("m", [])[:10], "Noch kein Gesamtweltcup-Stand verfügbar.")
    women_gwc_html = render_standings_table(standings.get("l", [])[:10], "Noch kein Gesamtweltcup-Stand verfügbar.")

    seasons_str = ", ".join(f"{s - 1}/{str(s)[-2:]}" for s in seasons)

    return f"""<!DOCTYPE html>
<html lang="de">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>FIS Skispringen – Live-Kalender &amp; Gesamtweltcup</title>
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
    .wrap {{ max-width: 980px; margin: 0 auto; }}
    h1 {{ margin: 0 0 .4rem; font-size: 1.9rem; }}
    h2 {{ margin: 2rem 0 .85rem; font-size: 1.3rem; }}
    .sub {{ color: var(--muted); margin: 0 0 1.6rem; }}
    .muted {{ color: var(--muted); }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 1rem;
      margin-bottom: 1.5rem;
    }}
    .two-col {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
      gap: 1.2rem;
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 1.15rem;
    }}
    .card h3 {{ margin: 0 0 .35rem; font-size: 1.05rem; }}
    .card p {{ margin: 0 0 1rem; color: var(--muted); font-size: .88rem; }}
    .btns {{ display: flex; flex-wrap: wrap; gap: .5rem; }}
    a.btn, button.btn {{
      display: inline-block;
      background: var(--accent);
      color: #082f49;
      font-weight: 600;
      text-decoration: none;
      border: none;
      border-radius: 8px;
      padding: .48rem .85rem;
      font-size: .86rem;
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
      display: flex; flex-wrap: wrap; gap: 1.3rem;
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
      text-align: left; padding: .65rem .8rem;
      border-bottom: 1px solid var(--border); font-size: .9rem;
    }}
    th {{ color: var(--muted); font-weight: 600; font-size: .78rem; text-transform: uppercase; }}
    tr:last-child td {{ border-bottom: none; }}
    td.num, th.num {{ text-align: right; white-space: nowrap; }}
    td a {{ color: var(--text); text-decoration: none; }}
    td a:hover {{ color: var(--accent); text-decoration: underline; }}
    .nat {{
      display: inline-block; font-size: .76rem; color: var(--muted);
      background: rgba(148,163,184,.14); padding: .08rem .42rem;
      border-radius: 5px; font-weight: 600;
    }}
    .badge {{
      display: inline-block; padding: .15rem .55rem; border-radius: 999px;
      font-size: .76rem; font-weight: 600; white-space: nowrap;
    }}
    .badge.ok {{ background: rgba(34,197,94,.18); color: #86efac; }}
    .badge.pending {{ background: rgba(245,158,11,.18); color: #fcd34d; }}
    .mini-link {{
      color: var(--accent); font-weight: 600; font-size: .84rem;
      text-decoration: none; white-space: nowrap;
    }}
    .mini-link:hover {{ text-decoration: underline; }}
    details.res-card {{
      background: var(--card); border: 1px solid var(--border);
      border-radius: 12px; margin-bottom: .7rem; overflow: hidden;
    }}
    details.res-card summary {{
      list-style: none; cursor: pointer;
      display: flex; flex-wrap: wrap; align-items: center; gap: .7rem;
      padding: .85rem 1rem;
    }}
    details.res-card summary::-webkit-details-marker {{ display: none; }}
    .res-date {{ color: var(--muted); font-size: .86rem; min-width: 82px; }}
    .res-title {{ font-weight: 600; flex: 1; }}
    .res-body {{ padding: 0 1rem 1rem; }}
    .res-body table {{ border-radius: 8px; }}
    .res-foot {{ margin: .6rem 0 0; font-size: .85rem; }}
    .res-foot a {{ color: var(--accent); text-decoration: none; }}
    footer {{ margin-top: 2.2rem; color: var(--muted); font-size: .85rem; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>🎿 FIS Skispringen – Live-Kalender &amp; Ergebnisse</h1>
    <p class="sub">Weltcup, Nordische Ski-WM, Skiflug-WM &amp; Olympia – mit automatischen Startzeiten, Live-Ticker-Links, spoilerfreien Top-10-Ergebnissen &amp; Gesamtweltcup.</p>

    <div class="stats">
      <div><strong>{len(races)}</strong> Termine</div>
      <div><strong>{with_times}</strong> mit Startzeit</div>
      <div><strong>{with_results}</strong> mit Ergebnis</div>
      <div>Saisons: <strong>{html.escape(seasons_str)}</strong></div>
      <div>Stand: <strong>{html.escape(gen_local)}</strong></div>
    </div>

    <div class="grid">
      <div class="card">
        <h3>Komplett-Kalender</h3>
        <p>Alle Weltcups, WMs, Skiflug-WMs &amp; Olympia (Herren, Damen, Mixed + Quali).</p>
        <div class="btns">
          <a class="btn sub-link" data-file="skispringen.ics" href="skispringen.ics">Abonnieren</a>
          <button class="btn secondary copy-btn" data-file="skispringen.ics">URL kopieren</button>
        </div>
      </div>

      <div class="card">
        <h3>Ohne Qualifikationen</h3>
        <p>Nur Hauptwettkämpfe (Herren, Damen &amp; Mixed).</p>
        <div class="btns">
          <a class="btn sub-link" data-file="skispringen-ohne-quali.ics" href="skispringen-ohne-quali.ics">Abonnieren</a>
          <button class="btn secondary copy-btn" data-file="skispringen-ohne-quali.ics">URL kopieren</button>
        </div>
      </div>

      <div class="card">
        <h3>Nur Herren (+ Mixed)</h3>
        <p>Herren-Wettkämpfe &amp; Qualifikationen inkl. Mixed-Team.</p>
        <div class="btns">
          <a class="btn sub-link" data-file="skispringen-herren.ics" href="skispringen-herren.ics">Abonnieren</a>
          <button class="btn secondary copy-btn" data-file="skispringen-herren.ics">URL kopieren</button>
        </div>
      </div>

      <div class="card">
        <h3>Nur Damen (+ Mixed)</h3>
        <p>Damen-Wettkämpfe &amp; Qualifikationen inkl. Mixed-Team.</p>
        <div class="btns">
          <a class="btn sub-link" data-file="skispringen-damen.ics" href="skispringen-damen.ics">Abonnieren</a>
          <button class="btn secondary copy-btn" data-file="skispringen-damen.ics">URL kopieren</button>
        </div>
      </div>
    </div>

    <h2>🏆 Gesamtweltcup – Top 10</h2>
    <div class="two-col">
      <div>
        <h3 style="margin:0 0 .5rem;font-size:1rem;color:var(--muted)">Herren</h3>
        <table>
          <thead><tr><th class="num">#</th><th>Athlet</th><th>Nation</th><th class="num">Punkte</th></tr></thead>
          <tbody>{men_gwc_html}</tbody>
        </table>
      </div>
      <div>
        <h3 style="margin:0 0 .5rem;font-size:1rem;color:var(--muted)">Damen</h3>
        <table>
          <thead><tr><th class="num">#</th><th>Athletin</th><th>Nation</th><th class="num">Punkte</th></tr></thead>
          <tbody>{women_gwc_html}</tbody>
        </table>
      </div>
    </div>

    <h2>📅 Nächste Termine (MEZ/MESZ)</h2>
    <table>
      <thead>
        <tr><th>Zeit (DE)</th><th>Wettbewerb</th><th>Status</th><th>Ticker</th></tr>
      </thead>
      <tbody>
        {upcoming_table}
      </tbody>
    </table>

    <h2>🏁 Letzte Wettkampf-Ergebnisse (Klick zum Aufklappen – Spoiler-Schutz)</h2>
    {results_section}

    <footer>
      Tipp für Google Kalender: „URL kopieren“ → Google Kalender im Browser öffnen → links neben „Weitere Kalender“ auf <strong>+</strong> → <strong>Per URL</strong> → Link einfügen.<br />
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
                if eid not in seen_event_ids or seen_event_ids[eid] == "WC":
                    seen_event_ids[eid] = category

        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {
                pool.submit(parse_event_page, eid, season, cat): eid
                for eid, cat in sorted(seen_event_ids.items())
            }
            for fut in concurrent.futures.as_completed(futures):
                eid = futures[fut]
                try:
                    races = fut.result()
                except Exception as exc:
                    log.warning("Fehler bei Event %s (Saison %d): %s", eid, season, exc)
                    continue
                for r in races:
                    if r.race_id not in all_races:
                        all_races[r.race_id] = r

    return list(all_races.values())


def enrich_results_and_standings(
    races: list[RaceEvent],
    current_season: int,
    today_utc: dt.date,
) -> dict[str, list[StandingEntry]]:
    # 1. Endergebnisse (Top 10) für alle bereits vergangenen/heutigen nicht-abgesagten Rennen laden
    candidates = [r for r in races if r.race_date <= today_utc and not r.cancelled]
    log.info("Lade offizielle Top-10-Ergebnisse für %d vergangene/heutige Termine...", len(candidates))

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        fut_map = {pool.submit(fetch_race_results_top10, r): r for r in candidates}
        for fut in concurrent.futures.as_completed(fut_map):
            race = fut_map[fut]
            try:
                race.results_top10 = fut.result()
            except Exception as exc:
                log.warning("Fehler beim Laden der Ergebnisse für Race %s: %s", race.race_id, exc)

    # 2. Gesamtweltcup Top 10 (Herren & Damen) laden
    standings: dict[str, list[StandingEntry]] = {
        "m": fetch_overall_wc_standings(current_season, "M"),
        "l": fetch_overall_wc_standings(current_season, "W"),
    }
    log.info(
        "Gesamtweltcup Saison %d geladen: %d Herren, %d Damen",
        current_season, len(standings["m"]), len(standings["l"]),
    )

    # 3. Gesamtweltcup-Block im Kalender beim jeweils letzten abgeschlossenen und
    #    nächsten anstehenden WC-Wettkampf (Herren & Damen) anhängen
    sorted_races = sorted(races, key=lambda r: (r.race_date, r.start_time_local or "99:99"))
    for g in ("m", "l"):
        wc_races = [
            r for r in sorted_races
            if r.category == "WC" and not r.is_qualification and not r.is_team and r.gender == g and not r.cancelled
        ]
        finished_wc = [r for r in wc_races if r.results_top10]
        upcoming_wc = [r for r in wc_races if not r.results_top10 and r.race_date >= today_utc]
        if finished_wc:
            finished_wc[-1].include_standings_gender = g
        if upcoming_wc:
            upcoming_wc[0].include_standings_gender = g

    return standings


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

    # Bereits bekannte Codices aus früherem status.json bewahren (FIS blendet den Codex auf event-details.html oft aus, sobald das Event läuft/beendet ist)
    prev_status_path = out_dir / "status.json"
    if prev_status_path.exists():
        try:
            prev_data = json.loads(prev_status_path.read_text(encoding="utf-8"))
            prev_codex = {
                str(item.get("race_id")): str(item.get("codex")).zfill(4)
                for item in prev_data.get("schedule", [])
                if item.get("race_id") and item.get("codex")
            }
            for r in races:
                if not r.codex and r.race_id in prev_codex:
                    r.codex = prev_codex[r.race_id]
        except Exception:
            pass

    standings = enrich_results_and_standings(races, seasons[0], now_utc.date())

    # Für anstehende/heutige Termine (±3 Tage) ohne Codex diesen gezielt aus der FIS-Race-Seite nachladen
    missing_near = [
        r for r in races
        if not r.codex and not r.cancelled and abs((r.race_date - now_utc.date()).days) <= 3
    ]
    if missing_near:
        log.info("Löse fehlende FIS-Codices für %d nahe Termine auf...", len(missing_near))
        def _resolve_one(r: RaceEvent) -> None:
            try:
                r.codex = extract_codex_from_html(fetch_text(r.result_url))
            except Exception:
                pass
        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            list(pool.map(_resolve_one, missing_near))
    sync_multi_season_standings(seasons[0], out_dir / "standings", now_utc, history_years=10)
    sync_athlete_careers(standings, out_dir / "athletes", now_utc)
    build_championship_medals_json(out_dir / "athletes", out_dir / "medals.json", now_utc)

    with_db = sum(1 for r in races if r.time_source == "fis-db")
    with_pdf = sum(1 for r in races if r.time_source == "fis-pdf")
    all_day = sum(1 for r in races if r.time_source == "none")
    with_res = sum(1 for r in races if r.results_top10)
    with_codex = sum(1 for r in races if r.codex)
    log.info(
        "Gesamt: %d Termine | %d FIS-DB-Zeit | %d PDF-Zeit | %d ganztägig | %d mit Top-10-Ergebnis | %d mit Live-Codex",
        len(races), with_db, with_pdf, all_day, with_res, with_codex,
    )

    feeds = [
        (
            "skispringen.ics",
            "FIS Skispringen (WC, WM & Olympia)",
            "Weltcup, Nordische Ski-WM, Skiflug-WM & Olympische Winterspiele – Herren, Damen & Mixed inkl. Qualifikationen, Top-10-Ergebnissen & Gesamtweltcup.",
            races,
        ),
        (
            "skispringen-ohne-quali.ics",
            "FIS Skispringen – Nur Wettkämpfe",
            "Weltcup, WM, Skiflug-WM & Olympia – Herren, Damen & Mixed ohne Qualifikationen, inkl. Top-10-Ergebnissen & Gesamtweltcup.",
            [r for r in races if not r.is_qualification],
        ),
        (
            "skispringen-herren.ics",
            "FIS Skispringen – Herren & Mixed",
            "Weltcup, WM, Skiflug-WM & Olympia – Herren inkl. Mixed-Team, Qualifikationen, Ergebnissen & Gesamtweltcup.",
            [r for r in races if r.gender in ("m", "a")],
        ),
        (
            "skispringen-damen.ics",
            "FIS Skispringen – Damen & Mixed",
            "Weltcup, WM, Skiflug-WM & Olympia – Damen inkl. Mixed-Team, Qualifikationen, Ergebnissen & Gesamtweltcup.",
            [r for r in races if r.gender in ("l", "a")],
        ),
    ]

    for filename, name, desc, subset in feeds:
        ics_content = build_ics(subset, standings, name, desc, now_utc)
        (out_dir / filename).write_text(ics_content, encoding="utf-8", newline="")
        log.info("Geschrieben: %s (%d Termine)", out_dir / filename, len(subset))

    landing = build_landing_page(races, standings, now_utc, seasons)
    (out_dir / "index.html").write_text(landing, encoding="utf-8")

    sorted_schedule = sorted(
        races,
        key=lambda r: (r.race_date, r.start_time_local or "99:99", int(r.race_id) if r.race_id.isdigit() else 0),
    )

    summary_json = {
        "generated_utc": now_utc.isoformat(),
        "seasons": seasons,
        "total_events": len(races),
        "timed_from_fis_db": with_db,
        "timed_from_fis_pdf": with_pdf,
        "all_day_pending": all_day,
        "events_with_results": with_res,
        "events_with_live_codex": with_codex,
        "standings_overall_wc": {
            "men": [
                {
                    "rank": s.rank,
                    "name": s.name,
                    "nation": s.nation,
                    "points": s.points,
                    "competitorId": s.competitor_id,
                }
                for s in standings.get("m", [])
            ],
            "women": [
                {
                    "rank": s.rank,
                    "name": s.name,
                    "nation": s.nation,
                    "points": s.points,
                    "competitorId": s.competitor_id,
                }
                for s in standings.get("l", [])
            ],
        },
        "schedule": [
            {
                "race_id": r.race_id,
                "codex": r.codex,
                "category": r.category,
                "place": r.place,
                "country": r.country,
                "date": r.race_date.isoformat(),
                "start_utc": r.start_utc.isoformat() if r.start_utc else None,
                "gender": r.gender,
                "discipline": translate_discipline(r.discipline_en, r.gender),
                "is_qualification": r.is_qualification,
                "is_team": r.is_team,
                "cancelled": r.cancelled,
                "hill_info": r.hill_info,
                "has_results": bool(r.results_top10),
            }
            for r in sorted_schedule
            if not r.cancelled
        ],
    }
    (out_dir / "status.json").write_text(json.dumps(summary_json, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info("Fertig! Landing-Page: %s", out_dir / "index.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
