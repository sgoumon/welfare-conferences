#!/usr/bin/env python3
"""Builds the conference directory.

Reads conferences.yaml (hand-checked starting list) and sources.yaml (settings and automatic
sources), collects events from the automatic sources, removes duplicates and writes:

  docs/conferences.json  – public page data (starting list + sources without `trial: true`)
  docs/trial.json        – review page data (trial sources + things that need your attention)
  docs/conferences.ics   – calendar feed of the public list

If a source fails, its events from the previous run are kept. Events found by a source are also
kept after they disappear from the source page, so they move into the archive.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(os.environ.get("CONF_ROOT", Path(__file__).resolve().parent.parent))
DOCS = ROOT / "docs"
TODAY = dt.date.fromisoformat(os.environ["CONF_TODAY"]) if os.environ.get("CONF_TODAY") else dt.date.today()

# --------------------------------------------------------------------------- dates

MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
MON = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
       r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
D = r"(\d{1,2})"
Y = r"(\d{4})"
S = r"\s*(?:-|to|until)\s*"
PATTERNS = [
    ("dmy-dmy", rf"\b{D}\s+{MON},?\s+{Y}{S}{D}\s+{MON},?\s+{Y}\b"),
    ("dm-dmy", rf"\b{D}\s+{MON}{S}{D}\s+{MON},?\s+{Y}\b"),
    ("d-dmy", rf"\b{D}{S}{D}\s+{MON},?\s+{Y}\b"),
    ("mdy-mdy", rf"\b{MON}\s+{D},?\s+{Y}{S}{MON}\s+{D},?\s+{Y}\b"),
    ("md-mdy", rf"\b{MON}\s+{D}{S}{MON}\s+{D},?\s+{Y}\b"),
    ("md-dy", rf"\b{MON}\s+{D}{S}{D},?\s+{Y}\b"),
    ("dmy", rf"\b{D}\s+{MON},?\s+{Y}\b"),
    ("mdy", rf"\b{MON}\s+{D},?\s+{Y}\b"),
    ("dd/mm/yyyy", r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b"),
    ("dd.mm.yyyy", r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b"),
    ("iso", r"\b(\d{4})-(\d{2})-(\d{2})\b"),
]
COMPILED = [(name, re.compile(rx, re.I)) for name, rx in PATTERNS]
WEEKDAYS = r"\b(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|nesday|rsday|urday)?\b,?"


def normalise_text(text: str) -> str:
    text = text.replace("\u2013", "-").replace("\u2014", "-").replace("\u2012", "-").replace("\xa0", " ")
    text = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", text, flags=re.I)
    text = re.sub(WEEKDAYS, " ", text, flags=re.I)
    text = re.sub(r"(\d)\s+of\s+(?=[A-Za-z])", r"\1 ", text)          # "22nd of January"
    return re.sub(r"[ \t]+", " ", text)


def _month(word: str) -> int:
    return MONTHS[word[:3].lower()]


def _date(y, m, d):
    try:
        return dt.date(int(y), int(m), int(d))
    except ValueError:
        return None


def _build(name, g):
    if name == "dmy-dmy":
        return _date(g[2], _month(g[1]), g[0]), _date(g[5], _month(g[4]), g[3])
    if name == "dm-dmy":
        end = _date(g[4], _month(g[3]), g[2])
        start = _date(g[4], _month(g[1]), g[0])
        if start and end and start > end:          # 28 Dec - 2 Jan 2027
            start = _date(int(g[4]) - 1, _month(g[1]), g[0])
        return start, end
    if name == "d-dmy":
        return _date(g[3], _month(g[2]), g[0]), _date(g[3], _month(g[2]), g[1])
    if name == "mdy-mdy":
        return _date(g[2], _month(g[0]), g[1]), _date(g[5], _month(g[3]), g[4])
    if name == "md-mdy":
        end = _date(g[4], _month(g[2]), g[3])
        start = _date(g[4], _month(g[0]), g[1])
        if start and end and start > end:
            start = _date(int(g[4]) - 1, _month(g[0]), g[1])
        return start, end
    if name == "md-dy":
        return _date(g[3], _month(g[0]), g[1]), _date(g[3], _month(g[0]), g[2])
    if name == "dmy":
        d = _date(g[2], _month(g[1]), g[0])
        return d, d
    if name == "mdy":
        d = _date(g[2], _month(g[0]), g[1])
        return d, d
    if name in ("dd/mm/yyyy", "dd.mm.yyyy"):
        d = _date(g[2], g[1], g[0])
        return d, d
    if name == "iso":
        d = _date(g[0], g[1], g[2])
        return d, d
    return None, None


def find_dates(text: str):
    """Return (start, end, span) for the first date or date range in text, or None."""
    text = normalise_text(text)
    best = None
    for name, rx in COMPILED:
        m = rx.search(text)
        if not m:
            continue
        start, end = _build(name, m.groups())
        if not start or not end or end < start or (end - start).days > 31:
            continue
        key = (m.start(), -(m.end() - m.start()))
        if best is None or key < best[0]:
            best = (key, start, end, (m.start(), m.end()), text)
    if not best:
        return None
    _, start, end, span, norm = best
    return start, end, span, norm


def parse_iso(value):
    if value in (None, ""):
        return None
    if isinstance(value, dt.date):
        return value
    value = str(value).strip()
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError:
        found = find_dates(value)
        return found[0] if found else None


# --------------------------------------------------------------------------- helpers

REGIONS = {
    "Europe": ["United Kingdom", "Ireland", "France", "Germany", "Italy", "Spain", "Portugal", "Netherlands",
               "Belgium", "Luxembourg", "Switzerland", "Austria", "Denmark", "Sweden", "Norway", "Finland",
               "Iceland", "Poland", "Czech Republic", "Slovakia", "Slovenia", "Croatia", "Hungary", "Romania",
               "Bulgaria", "Greece", "Estonia", "Latvia", "Lithuania", "Serbia", "North Macedonia",
               "Bosnia and Herzegovina", "Albania", "Montenegro", "Cyprus", "Malta", "Ukraine", "Turkey"],
    "North America": ["United States", "Canada"],
    "Latin America": ["Mexico", "Brazil", "Argentina", "Chile", "Colombia", "Peru", "Uruguay", "Paraguay",
                      "Ecuador", "Bolivia", "Venezuela", "Costa Rica", "Panama", "Cuba", "Guatemala"],
    "Asia": ["India", "China", "Japan", "South Korea", "Taiwan", "Thailand", "Vietnam", "Indonesia",
             "Malaysia", "Singapore", "Philippines", "Pakistan", "Bangladesh", "Nepal", "Sri Lanka", "Israel",
             "United Arab Emirates", "Saudi Arabia", "Qatar", "Iran"],
    "Africa": ["South Africa", "Kenya", "Nigeria", "Ghana", "Egypt", "Morocco", "Ethiopia", "Tanzania",
               "Uganda", "Cameroon", "Senegal", "Tunisia", "Zimbabwe", "Rwanda"],
    "Oceania": ["Australia", "New Zealand", "Fiji"],
}
COUNTRY_REGION = {c.lower(): region for region, names in REGIONS.items() for c in names}
# name as written -> country (short codes are matched case-sensitively)
COUNTRY_ALIASES = {c: c for names in REGIONS.values() for c in names}
COUNTRY_ALIASES.update({
    "UK": "United Kingdom", "England": "United Kingdom", "Scotland": "United Kingdom", "Wales": "United Kingdom",
    "Northern Ireland": "United Kingdom", "Great Britain": "United Kingdom", "USA": "United States",
    "U.S.A.": "United States", "US": "United States", "Czechia": "Czech Republic", "Korea": "South Korea",
    "Republic of Korea": "South Korea", "Türkiye": "Turkey", "Aotearoa New Zealand": "New Zealand",
    "The Netherlands": "Netherlands", "Holland": "Netherlands", "Deutschland": "Germany", "Schweiz": "Switzerland",
    "Suisse": "Switzerland", "Österreich": "Austria", "España": "Spain", "Brasil": "Brazil", "México": "Mexico",
    "UAE": "United Arab Emirates",
})
_ALIAS_ORDER = sorted(COUNTRY_ALIASES, key=len, reverse=True)

US_STATES = ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
             "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC").split()
CA_PROVINCES = "AB BC MB NB NL NS ON PE QC SK".split()


def guess_country(place: str) -> str:
    if not place or re.fullmatch(r"\W*(online|virtual)\W*", place, re.I):
        return ""
    for alias in _ALIAS_ORDER:
        flags = 0 if len(alias) <= 3 or alias.isupper() else re.I
        if re.search(rf"(?<![\w.]){re.escape(alias)}(?![\w])", place, flags):
            return COUNTRY_ALIASES[alias]
    tail = re.split(r"[,\s]+", place.strip(" .)"))[-1].strip(".")
    if tail in US_STATES:
        return "United States"
    if tail in CA_PROVINCES:
        return "Canada"
    return ""


def region_for(country: str, fmt: str) -> str:
    if fmt == "online" and not country:
        return "Online"
    return COUNTRY_REGION.get((country or "").lower(), "")


def keyword_regex(words):
    parts = []
    for w in words:
        w = str(w).strip()
        if not w:
            continue
        if w.endswith("*"):
            parts.append(r"\b" + re.escape(w[:-1]) + r"\w*")
        else:
            parts.append(r"\b" + re.escape(w) + r"\b")
    return re.compile("|".join(parts), re.I) if parts else None


def slug_title(title: str) -> str:
    t = normalise_text(title).lower()
    t = re.sub(r"\b(19|20)\d{2}\b", " ", t)
    t = re.sub(r"\b\d+(st|nd|rd|th)?\b", " ", t)
    t = re.sub(r"\b(the|of|on|and|for|in|a|an|annual|international|conference|congress|meeting|"
               r"symposium|edition)\b", " ", t)
    return re.sub(r"[^a-z]+", " ", t).strip()


def make_id(title: str, start) -> str:
    base = f"{slug_title(title)}|{start or ''}"
    return hashlib.sha1(base.encode()).hexdigest()[:10]


def tokens(title: str) -> set:
    return {w for w in slug_title(title).split() if len(w) > 2}


def same_event(a: dict, b: dict) -> bool:
    if not a.get("start") or not b.get("start"):
        return False
    sa, sb = dt.date.fromisoformat(a["start"]), dt.date.fromisoformat(b["start"])
    if abs((sa - sb).days) > 7:
        return False
    ta, tb = tokens(a["name"]), tokens(b["name"])
    if not ta or not tb:
        return False
    overlap = len(ta & tb) / min(len(ta), len(tb))
    if overlap >= 0.6:
        return True
    if a["start"] == b["start"] and a.get("end") == b.get("end") and overlap >= 0.3:
        return True
    return False


def detect_format(text: str) -> str:
    if re.search(r"\bhybrid\b|and online|\+ ?online|& online", text, re.I):
        return "hybrid"
    if re.search(r"\bonline\b|\bvirtual\b|\bwebinar\b", text, re.I):
        return "online"
    return "in person"


# --------------------------------------------------------------------------- fetching

class Fetcher:
    def __init__(self, settings):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = settings.get("user_agent", "AWS-Toolbox-Conferences/1.0")
        self.delay = float(settings.get("request_delay_seconds", 1.5))
        self.last = 0.0

    def get(self, url, timeout=30):
        if not hasattr(self, "cache"):
            self.cache = {}
        if url in self.cache:
            return self.cache[url]
        wait = self.delay - (time.time() - self.last)
        if wait > 0:
            time.sleep(wait)
        self.last = time.time()
        r = self.session.get(url, timeout=timeout)
        r.raise_for_status()
        if not r.encoding or r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        self.cache[url] = r.text
        return r.text

    def check(self, url):
        try:
            r = self.session.head(url, timeout=20, allow_redirects=True)
            if r.status_code in (403, 405, 501) or r.status_code >= 400:
                r = self.session.get(url, timeout=20, allow_redirects=True, stream=True)
                r.close()
            return r.status_code
        except requests.RequestException as e:
            return type(e).__name__


# --------------------------------------------------------------------------- parsers

BLOCK_TAGS = ["p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "td", "th", "dt", "dd", "div", "blockquote"]
EVENT_WORDS = re.compile(r"\b(conference|congress|symposium|meeting|summit|forum|workshop|colloquium|"
                         r"tagung|jahrestagung|days|expo)\b", re.I)


def page_lines(html: str, base_url: str, container: str | None = None):
    """Text lines in document order, one per leaf block element, with their links."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "form", "iframe", "svg"]):
        tag.decompose()
    root = None
    if container:
        root = soup.select_one(container)
    if root is None:
        root = (soup.select_one(".entry-content") or soup.select_one("article") or soup.select_one("main")
                or soup.select_one("#content") or soup.body or soup)
    BR = "\u2028"                                      # marks <br>; newlines in the HTML source are just spaces
    for br in root.find_all("br"):
        br.replace_with(BR)
    lines = []
    for el in root.find_all(BLOCK_TAGS):
        if el.find(BLOCK_TAGS):
            # Only use leaf blocks, but keep text that sits directly in a container (e.g. <div>text<br>)
            direct = "".join(t for t in el.find_all(string=True, recursive=False)).strip()
            if not direct:
                continue
        raw = el.get_text()
        parts = raw.split(BR) if BR in raw else [el.get_text(" ", strip=True)]
        links = []
        for a in el.find_all("a", href=True):
            href = a["href"].strip()
            if href.startswith(("mailto:", "tel:", "javascript:", "#")):
                continue
            links.append((urljoin(base_url, href), a.get_text(" ", strip=True)))
        bold_texts = [b.get_text(" ", strip=True) for b in el.find_all(["strong", "b"])]
        heading = el.name in ("h1", "h2", "h3", "h4", "h5", "h6")
        parts = [re.sub(r"\s+", " ", p).strip() for p in parts]
        parts = [p for p in parts if p]
        part_links = [[] for _ in parts]
        for href, text in links:                       # attach each link to the line that shows it
            idx = next((i for i, p in enumerate(parts) if text and text in p), len(parts) - 1)
            if parts:
                part_links[idx].append((href, text))
        for i, part in enumerate(parts):
            bold = heading or any(b and (b in part or part in b) for b in bold_texts)
            lines.append({"text": part, "links": part_links[i], "bold": bold, "heading": heading})
    return lines


def date_at_start(text: str):
    found = find_dates(text)
    if not found:
        return None
    start, end, span, norm = found
    if span[0] > 3:
        return None
    rest = norm[span[1]:].strip(" -–:,|")
    return start, end, rest


def looks_like_place(text: str) -> bool:
    if len(text) > 70 or EVENT_WORDS.search(text):
        return False
    if re.search(r"\bonline\b|\bvirtual\b", text, re.I):
        return True
    return bool(guess_country(text)) or "," in text


def parse_blocks(html: str, base_url: str, source: dict):
    """Pages where each event starts with a line beginning with a date (AWRN, Purdue, EthoGes)."""
    lines = page_lines(html, base_url, source.get("container"))
    events, current, previous = [], None, None
    host = urlparse(base_url).netloc
    title_first = bool(source.get("title_first"))     # title line comes before the date line
    for line in lines:
        hit = date_at_start(line["text"])
        if hit:
            pre = []
            if title_first and previous is not None and not date_at_start(previous["text"]):
                pre = [previous]
                if current and current["lines"] and current["lines"][-1] is previous:
                    current["lines"].pop()
            if current:
                events.append(current)
            start, end, rest = hit
            current = {"start": start, "end": end, "place": rest if rest and len(rest) < 80 else "",
                       "lines": pre, "links": list(line["links"]) + [l for p in pre for l in p["links"]]}
            previous = line
            continue
        previous = line
        if line.get("heading") and current is not None:   # a heading (e.g. "Previous", "2027") ends an event
            events.append(current)
            current = None
            continue
        if current is None:
            continue
        if len(current["lines"]) >= 8:
            continue
        current["lines"].append(line)
        current["links"].extend(line["links"])
    if current:
        events.append(current)

    out = []
    for ev in events:
        texts = [l for l in ev["lines"] if len(l["text"]) <= 200]
        title = ""
        for l in texts:                                  # 1) bold line
            if l["bold"] and not looks_like_place(l["text"]) and not l["text"].lower().startswith("link to"):
                title = l["text"]
                break
        if not title:                                    # 2) line that names an event
            for l in texts:
                if EVENT_WORDS.search(l["text"]) and not l["text"].lower().startswith("link to"):
                    title = l["text"]
                    break
        if not title and texts:
            title = texts[0]["text"]
        title = re.sub(r"^(conference|event)\s*:\s*", "", title, flags=re.I).strip()
        if not title:
            continue
        place = ev["place"]
        if not place:
            for l in texts:
                if l["text"] != title and looks_like_place(l["text"]) and not l["links"]:
                    place = l["text"]
        url = ""
        external = [h for h, _ in ev["links"] if urlparse(h).netloc and urlparse(h).netloc != host]
        if external:
            url = external[0]
        elif ev["links"]:
            url = ev["links"][0][0]
        context = " ".join([place] + [l["text"] for l in texts[:4]])
        out.append({"name": title, "start": ev["start"], "end": ev["end"], "place": place,
                    "url": url, "format": detect_format(place or context)})
    return out


def parse_list_items(html: str, base_url: str, source: dict):
    """Pages listing events as list items like 'Title, City, 17-19 February 2027' (Norecopa)."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer"]):
        tag.decompose()
    root = (soup.select_one(source["container"]) if source.get("container") else None) or \
        soup.select_one("main") or soup.select_one("article") or soup.body or soup
    include = keyword_regex(source.get("include_words", []))
    out = []
    for li in root.find_all("li"):
        if li.find("li"):
            continue
        text = re.sub(r"\s+", " ", li.get_text(" ", strip=True))
        found = find_dates(text)
        if not found:
            continue
        start, end, span, norm = found
        before = norm[:span[0]].strip(" ,;-")
        if not before:
            continue
        title, place = before, ""
        if "," in before:
            head, tail = before.rsplit(",", 1)
            if len(tail.strip()) <= 40 and not EVENT_WORDS.search(tail):
                title, place = head.strip(), tail.strip()
        if include and not include.search(title):
            continue
        a = li.find("a", href=True)
        url = urljoin(base_url, a["href"]) if a else ""
        out.append({"name": title, "start": start, "end": end, "place": place, "url": url,
                    "format": detect_format(text)})
    return out


LABEL = re.compile(r"^\s*(conference|event|location|venue|place|dates?|when|abstracts?[\w ]*|website|web|link|url)\s*:\s*(.*)$", re.I)


def parse_labelled(html: str, base_url: str, source: dict):
    """Entries written as 'Conference: name / Location: … / Date: … / Abstract …: … / Website: …' (LIFT)."""
    lines = page_lines(html, base_url, source.get("container"))
    entries, cur = [], None
    for line in lines:
        m = LABEL.match(line["text"])
        if not m:
            continue
        label, value = m.group(1).lower(), m.group(2).strip()
        if label in ("conference", "event"):
            cur = {"name": value, "links": list(line["links"])}
            entries.append(cur)
            continue
        if cur is None:
            continue
        cur.setdefault(label, value)
        cur["links"].extend(line["links"])
        if label in ("website", "web", "link", "url") and line["links"]:
            cur["url"] = line["links"][0][0]
    out = []
    for e in entries:
        found = find_dates(e.get("date") or e.get("dates") or e.get("when") or "")
        if not e.get("name") or not found:
            continue
        place = e.get("location") or e.get("venue") or e.get("place") or ""
        if re.fullmatch(r"\W*tb[ca]\W*", place, re.I):
            place = ""
        abstract = ""
        for k, v in e.items():
            if k.startswith("abstract"):
                hit = find_dates(v)
                if hit and hit[0] == hit[1]:
                    abstract = hit[0]
        url = e.get("url") or (e["links"][0][0] if e["links"] else "")
        out.append({"name": e["name"], "start": found[0], "end": found[1], "place": place, "url": url,
                    "format": detect_format(place), "abstract_deadline": abstract})
    return out


def parse_sheet_csv(text: str, base_url: str, source: dict):
    cols = source.get("columns", {})
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        get = lambda key: (row.get(cols.get(key, ""), "") or "").strip()
        name = get("name")
        start = parse_iso(get("start"))
        if not name or not start:
            continue
        end = parse_iso(get("end")) or start
        country = get("country")
        out.append({"name": name, "start": start, "end": end if end >= start else start,
                    "place": get("city"), "country": country, "url": get("url"),
                    "format": (get("format") or "in person").lower(),
                    "organiser": get("organiser"),
                    "abstract_deadline": (parse_iso(get("abstract_deadline")) or ""),
                    "approved": get("approved").lower() in ("yes", "y", "ja", "oui", "x", "true")})
    return out


PARSERS = {"labelled": parse_labelled, "blocks": parse_blocks, "list_items": parse_list_items, "sheet_csv": parse_sheet_csv}


# --------------------------------------------------------------------------- building records

ANIMAL_LABELS: list = []      # filled from sources.yaml (animals:)
THEME_LABELS: list = []       # filled from sources.yaml (themes:)
ALL_SPECIES = "All species"
GENERAL = "General welfare science"


def split_tags(labels) -> tuple:
    """Sort a mixed tag list into (animals, themes), adding the defaults when a group is empty."""
    animals = [t for t in labels if t in ANIMAL_LABELS]
    themes = [t for t in labels if t not in ANIMAL_LABELS and t != ALL_SPECIES]
    return animals or [ALL_SPECIES], themes or [GENERAL]


def assign_tags(name: str, tag_rx: dict, defaults) -> tuple:
    found = [t for t, rx in tag_rx.items() if rx and rx.search(name)]
    for t in defaults or []:
        if t not in found:
            found.append(t)
    return split_tags(found)


def split_place(place: str):
    """'Glasgow (UK)' -> ('Glasgow', 'United Kingdom'); 'Phoenix, AZ' -> ('Phoenix, AZ', 'United States')."""
    place = (place or "").strip()
    if not place or re.fullmatch(r"(online|virtual)( \(.*\))?", place, re.I):
        return "", ""
    place = re.sub(r"\s*(?:and|&|\+)\s*online\s*$", "", place, flags=re.I)
    country = guess_country(place)
    city = place
    m = re.match(r"^(.*?)\s*\(([^)]*)\)\s*$", place)
    if m and guess_country(m.group(2)):
        city = m.group(1)
    elif country:
        parts = [p.strip() for p in place.split(",")]
        if len(parts) > 1 and guess_country(parts[-1]) == country and parts[-1].upper() not in US_STATES \
                and parts[-1].upper() not in CA_PROVINCES:
            city = ", ".join(parts[:-1])
    city = re.sub(r"\b(and )?online\b", "", city, flags=re.I).strip(" ,&+")
    return city, country


def iso(value) -> str:
    d = parse_iso(value)
    return d.isoformat() if d else ""


def curated_records(conf: dict) -> list:
    out = []
    for c in conf.get("conferences", []) or []:
        start, end = parse_iso(c.get("start")), parse_iso(c.get("end"))
        if start and not end:
            end = start
        fmt = (c.get("format") or "in person").lower()
        rec = {
            "name": str(c["name"]).strip(),
            "series": c.get("series", ""),
            "organiser": c.get("organiser", ""),
            "start": start.isoformat() if start else "",
            "end": end.isoformat() if end else "",
            "year": int(c.get("year") or (start.year if start else 0)) or None,
            "city": c.get("city", ""),
            "country": c.get("country", ""),
            "format": fmt,
            "url": c.get("url", ""),
            "abstract_deadline": iso(c.get("abstract_deadline")),
            "registration_deadline": iso(c.get("registration_deadline")),
            "abstracts_closed": bool(c.get("abstracts_closed")),
            "topics": list(c.get("topics") or []),
            "notes": c.get("notes", ""),
            "verify": bool(c.get("verify")),
            "source": "Starting list",
            "origin": "curated",
        }
        rec["animals"], rec["themes"] = split_tags(rec["topics"])
        rec["topics"] = rec["animals"] + rec["themes"]
        rec["region"] = region_for(rec["country"], fmt)
        rec["id"] = make_id(rec["name"], rec["start"] or rec["year"])
        out.append(rec)
    return out


def auto_record(raw: dict, source: dict, tag_rx: dict) -> dict:
    city, country = split_place(raw.get("place", ""))
    country = raw.get("country") or country
    fmt = raw.get("format") or "in person"
    if fmt == "online" and city:
        fmt = "hybrid"
    rec = {
        "name": raw["name"],
        "series": "",
        "organiser": raw.get("organiser", ""),
        "start": raw["start"].isoformat(),
        "end": (raw.get("end") or raw["start"]).isoformat(),
        "year": raw["start"].year,
        "city": city,
        "country": country,
        "format": fmt,
        "url": raw.get("url", ""),
        "abstract_deadline": raw["abstract_deadline"].isoformat() if raw.get("abstract_deadline") else "",
        "registration_deadline": "",
        "topics": [],
        "notes": "",
        "verify": False,
        "source": source["name"],
        "source_url": source.get("home") or source.get("url", ""),
        "origin": "auto",
    }
    rec["animals"], rec["themes"] = assign_tags(raw["name"], tag_rx, source.get("default_topics"))
    rec["topics"] = rec["animals"] + rec["themes"]
    rec["region"] = region_for(country, fmt)
    rec["id"] = make_id(rec["name"], rec["start"])
    if raw.get("approved"):
        rec["approved"] = True
    return rec


def keep_by_age(rec: dict, archive_years: int) -> bool:
    if not rec.get("end"):
        return (rec.get("year") or TODAY.year) >= TODAY.year - archive_years
    return dt.date.fromisoformat(rec["end"]) >= TODAY.replace(year=TODAY.year - archive_years)


def load_previous(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def merge(records: list, extra: list) -> list:
    """Add extra records unless they duplicate one already in records (first one wins)."""
    for rec in extra:
        dup = next((r for r in records if r["id"] == rec["id"] or same_event(r, rec)), None)
        if dup:
            if rec["source"] != dup["source"]:
                also = dup.setdefault("also_listed_by", [])
                if rec["source"] not in also:
                    also.append(rec["source"])
            for key in ("url", "city", "country", "abstract_deadline"):
                if not dup.get(key) and rec.get(key):
                    dup[key] = rec[key]
            continue
        records.append(rec)
    return records


def sort_key(rec):
    return (rec["start"] or f"{rec.get('year') or 9999}-12-31", rec["name"].lower())


# --------------------------------------------------------------------------- calendar

def ics_escape(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def ics_fold(line: str) -> str:
    out, raw = [], line.encode("utf-8")
    while len(raw) > 74:
        cut = 74
        while (raw[cut] & 0xC0) == 0x80:
            cut -= 1
        out.append(raw[:cut].decode("utf-8"))
        raw = raw[cut:]
    out.append(raw.decode("utf-8"))
    return "\r\n ".join(out)


def build_ics(records: list) -> str:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//AWS Toolbox//Animal welfare conferences//EN",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH", "X-WR-CALNAME:Animal welfare science conferences"]
    for r in records:
        if not r.get("start"):
            continue
        start = dt.date.fromisoformat(r["start"])
        end = dt.date.fromisoformat(r["end"] or r["start"]) + dt.timedelta(days=1)
        place = ", ".join(x for x in [r.get("city"), r.get("country")] if x) or r.get("format", "").capitalize()
        desc = "\n".join(x for x in [
            r.get("organiser"),
            f"Abstract deadline: {r['abstract_deadline']}" if r.get("abstract_deadline") else "",
            r.get("notes"), r.get("url")] if x)
        lines += ["BEGIN:VEVENT", f"UID:{r['id']}@aws-toolbox-conferences", f"DTSTAMP:{stamp}",
                  f"DTSTART;VALUE=DATE:{start:%Y%m%d}", f"DTEND;VALUE=DATE:{end:%Y%m%d}",
                  ics_fold("SUMMARY:" + ics_escape(r["name"])), ics_fold("LOCATION:" + ics_escape(place)),
                  ics_fold("DESCRIPTION:" + ics_escape(desc))]
        if r.get("url"):
            lines.append(ics_fold("URL:" + r["url"]))
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


# --------------------------------------------------------------------------- attention list

def attention_items(curated: list, fetcher: Fetcher | None, check_links: bool) -> list:
    items = []
    by_series = {}
    for r in curated:
        if r.get("series"):
            by_series.setdefault(r["series"], []).append(r)
    for series, recs in sorted(by_series.items()):
        latest = max(recs, key=lambda r: r["end"] or f"{r.get('year') or 0}-12-31")
        last_day = latest["end"] or f"{latest.get('year') or 0}-12-31"
        if last_day < TODAY.isoformat():
            items.append({"type": "next edition", "name": series,
                          "detail": f"Latest listed edition ended {last_day}. Add the next one to conferences.yaml when it is announced.",
                          "url": latest.get("url", "")})
    for r in curated:
        if r.get("end") and r["end"] < TODAY.isoformat():
            continue
        if r.get("verify"):
            items.append({"type": "check details", "name": r["name"],
                          "detail": "Details come from a secondary source. Check them on the official site, then "
                                    "delete `verify: true` in conferences.yaml.", "url": r.get("url", "")})
        if not r.get("start"):
            items.append({"type": "dates missing", "name": r["name"],
                          "detail": "Dates not announced yet in conferences.yaml.", "url": r.get("url", "")})
        if r.get("abstract_deadline") and r["abstract_deadline"] >= TODAY.isoformat():
            days = (dt.date.fromisoformat(r["abstract_deadline"]) - TODAY).days
            if days <= 14:
                items.append({"type": "deadline soon", "name": r["name"],
                              "detail": f"Abstract deadline in {days} day(s) ({r['abstract_deadline']}).",
                              "url": r.get("url", "")})
    if check_links and fetcher:
        seen = set()
        for r in curated:
            url = r.get("url")
            if not url or url in seen or (r.get("end") and r["end"] < TODAY.isoformat()):
                continue
            seen.add(url)
            status = fetcher.check(url)
            if not (isinstance(status, int) and status < 400):
                note = " (site may block automated checks; open it to confirm)" if status in (401, 403, 429) else ""
                items.append({"type": "link problem", "name": r["name"],
                              "detail": f"Link returned {status}{note}.", "url": url})
    order = {"link problem": 0, "deadline soon": 1, "dates missing": 2, "check details": 3, "next edition": 4}
    return sorted(items, key=lambda a: order.get(a["type"], 9))


# --------------------------------------------------------------------------- deadline hints

HINT_TOPIC = re.compile(r"\b(abstracts?|submissions?|call for (?:papers|abstracts|contributions|posters)|posters?)\b", re.I)
HINT_CLOSE = re.compile(r"\b(deadline|due|close[sd]?|closing|until|by|latest|ends?)\b", re.I)
HINT_OPEN_ONLY = re.compile(r"\bopen(s|ing)?\b", re.I)
HINT_LINK = re.compile(r"abstract|call|submission|deadline|important.?dates|key.?dates|dates", re.I)


def all_dates(text: str):
    out, rest = [], text
    while True:
        found = find_dates(rest)
        if not found:
            return out
        start, end, span, norm = found
        out.append((start, end))
        rest = norm[span[1]:]


def deadline_hints_in(lines: list, conf_start) -> list:
    """Lines that name an abstract deadline in the future (before the conference)."""
    hints = []
    texts = [l["text"] for l in lines]
    for i, text in enumerate(texts):
        # a label line ("Abstract submission:") followed by a value line ("Deadline: 15 Feb 2027")
        if HINT_TOPIC.search(text):
            context = text
        elif (i and HINT_TOPIC.search(texts[i - 1]) and len(texts[i - 1]) < 80 and not all_dates(texts[i - 1])
              and not re.search(r"registration|early.?bird|fee", text, re.I)):
            context = texts[i - 1] + " " + text           # label cell, then value cell
        else:
            context = ""
        if not context or len(context) > 400:
            continue
        if not HINT_CLOSE.search(context) and HINT_OPEN_ONLY.search(context):
            continue
        if not HINT_CLOSE.search(context):
            continue
        for start, _ in all_dates(text):
            if TODAY <= start and (not conf_start or start < conf_start):
                hints.append((start, text[:160]))
                break
    return hints


def find_deadline_hint(fetcher: Fetcher, url: str, conf_start):
    """Look on the conference page, and on up to 3 linked pages about abstracts/dates, for a deadline."""
    html = fetcher.get(url)
    lines = page_lines(html, url)
    hints = deadline_hints_in(lines, conf_start)
    if not hints:
        host = urlparse(url).netloc
        soup = BeautifulSoup(html, "html.parser")
        seen, follow = {url}, []
        for a in soup.find_all("a", href=True):
            href = urljoin(url, a["href"].split("#")[0])
            label = a.get_text(" ", strip=True) + " " + href
            if urlparse(href).netloc == host and href not in seen and HINT_LINK.search(label):
                seen.add(href)
                follow.append(href)
        for link in follow[:3]:
            try:
                hints = deadline_hints_in(page_lines(fetcher.get(link), link), conf_start)
            except Exception:
                continue
            if hints:
                return hints[0][0], hints[0][1], link
        return None
    return hints[0][0], hints[0][1], url


def deadline_hint_items(conf: dict, curated: list, fetcher: Fetcher) -> list:
    raw = {str(c["name"]).strip(): c for c in conf.get("conferences", []) or []}
    items = []
    for r in curated:
        if r.get("abstract_deadline") or not r.get("url") or not r.get("start") or r["start"] < TODAY.isoformat():
            continue
        if raw.get(r["name"], {}).get("deadline_check") is False:
            continue
        try:
            hit = find_deadline_hint(fetcher, r["url"], dt.date.fromisoformat(r["start"]))
        except Exception as exc:
            print(f"[deadline check] {r['name'][:50]}: {type(exc).__name__}", file=sys.stderr)
            continue
        if hit:
            date, text, where = hit
            items.append({"type": "possible deadline", "name": r["name"],
                          "detail": f"The website seems to give an abstract deadline of {date:%d %b %Y} "
                                    f"(\u201c{text}\u201d). If right, add `abstract_deadline: {date.isoformat()}` "
                                    f"in conferences.yaml; if wrong, add `deadline_check: false` there.",
                          "url": where})
    print(f"[deadline check] {len(items)} possible deadline(s) found")
    return items


# --------------------------------------------------------------------------- change detector

MONTH_NAMES = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def page_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return normalise_text(soup.get_text(" ", strip=True)).replace("\u2028", " ")


def date_on_page(date: dt.date, text: str) -> bool:
    """True if the day and month of `date` appear together, e.g. '7 June', 'June 7', '7-10 June', '07.06.2027'."""
    day, mon = date.day, MONTH_NAMES[date.month - 1]
    patterns = [
        rf"(?<!\d){day}\.?(?:\s*(?:-|to|until|and|&)\s*\d{{1,2}}\.?)?\s+(?:of\s+)?{mon}",   # 7 June / 7-10 June
        rf"\b{mon}[a-z]*\.?\s+{day}(?!\d)",                                                  # June 7
        rf"(?<!\d)0?{day}[./]0?{date.month}[./](?:{date.year}|{date.year % 100})(?!\d)",       # 07.06.2027
        rf"\b{date.year}-{date.month:02d}-{date.day:02d}\b",                                   # 2027-06-07
    ]
    return any(re.search(p, text, re.I) for p in patterns)


def site_texts(fetcher: Fetcher, url: str) -> list:
    """Text of the conference page plus up to 3 linked pages about dates, abstracts or registration."""
    html = fetcher.get(url)
    texts = [page_text(html)]
    host = urlparse(url).netloc
    soup = BeautifulSoup(html, "html.parser")
    seen, follow = {url}, []
    for a in soup.find_all("a", href=True):
        href = urljoin(url, a["href"].split("#")[0])
        label = a.get_text(" ", strip=True) + " " + href
        if urlparse(href).netloc == host and href not in seen and \
                re.search(r"abstract|call|submission|deadline|dates|registration|programme|program", label, re.I):
            seen.add(href)
            follow.append(href)
    for link in follow[:3]:
        try:
            texts.append(page_text(fetcher.get(link)))
        except Exception:
            continue
    return texts


def change_items(conf: dict, curated: list, fetcher: Fetcher) -> list:
    """Flag listed dates and deadlines that can no longer be found on the conference's own website."""
    raw = {str(c["name"]).strip(): c for c in conf.get("conferences", []) or []}
    items, checked = [], 0
    for r in curated:
        if not r.get("url") or not r.get("start") or r["end"] < TODAY.isoformat():
            continue
        if raw.get(r["name"], {}).get("change_check") is False:
            continue
        try:
            text = " ".join(site_texts(fetcher, r["url"]))
        except Exception:
            continue                                   # unreachable sites are reported by the link check
        checked += 1
        missing = []
        start, end = dt.date.fromisoformat(r["start"]), dt.date.fromisoformat(r["end"])
        if not date_on_page(start, text):              # the start day is enough: ranges are written in many ways
            missing.append(f"start date {start:%d %b %Y}")
        for key, label in (("abstract_deadline", "abstract deadline"), ("registration_deadline", "registration deadline")):
            if r.get(key) and r[key] >= TODAY.isoformat():
                d = dt.date.fromisoformat(r[key])
                if not date_on_page(d, text):
                    missing.append(f"{label} {d:%d %b %Y}")
        if missing:
            items.append({"type": "possible change", "name": r["name"],
                          "detail": "Could not find the " + " and the ".join(missing) + " on the website. They may "
                                    "have changed, or the site writes them differently. Check, then update "
                                    "conferences.yaml (or add `change_check: false` to stop this warning).",
                          "url": r["url"]})
    print(f"[change check] {checked} websites read, {len(items)} possible change(s)")
    return items


# --------------------------------------------------------------------------- weekly reminder

def write_notice(trial_list: list, attention: list, statuses: list, settings: dict) -> None:
    """Write review_notice.md if something needs a look; the workflow turns it into a GitHub issue."""
    path = ROOT / "review_notice.md"
    if path.exists():
        path.unlink()
    new_events = [r for r in trial_list if r.get("first_seen") == TODAY.isoformat()]
    urgent = [a for a in attention if a["type"] in ("possible change", "possible deadline", "link problem", "deadline soon")]
    broken = [s for s in statuses if s["status"] != "ok"]
    if not (new_events or urgent or broken):
        return
    site = settings.get("site_url", "").rstrip("/")
    lines = [f"Weekly check of {TODAY:%d %b %Y}.", ""]
    if site:
        lines += [f"**Review page:** {site}/?data=trial.json", ""]
    if new_events:
        lines += [f"### {len(new_events)} new conference(s) on the review list", ""]
        for r in new_events[:40]:
            place = ", ".join(x for x in [r.get("city"), r.get("country")] if x) or r.get("format", "")
            lines.append(f"- {r['start']} – [{r['name']}]({r.get('url') or r.get('source_url', '')}) – {place} "
                         f"(from {r['source']})")
        if len(new_events) > 40:
            lines.append(f"- … and {len(new_events) - 40} more on the review page")
        lines.append("")
    if urgent:
        lines += ["### Needs attention", ""]
        lines += [f"- **{a['type']}:** {a['name']} – {a['detail']}" for a in urgent]
        lines.append("")
    if broken:
        lines += ["### Sources with problems", ""]
        lines += [f"- **{s['name']}:** {s['status']}" for s in broken]
        lines.append("")
    lines.append("Close this issue when you have dealt with it. Next week's check opens a new one if needed.")
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"Reminder written: {len(new_events)} new, {len(urgent)} urgent, {len(broken)} source problem(s)")


# --------------------------------------------------------------------------- main

def main() -> int:
    conf = yaml.safe_load((ROOT / "conferences.yaml").read_text(encoding="utf-8")) or {}
    cfg = yaml.safe_load((ROOT / "sources.yaml").read_text(encoding="utf-8")) or {}
    settings = cfg.get("settings", {}) or {}
    archive_years = int(settings.get("archive_years", 3))
    animals_cfg = cfg.get("animals") or {}
    themes_cfg = cfg.get("themes") or cfg.get("topics") or {}
    ANIMAL_LABELS[:] = list(animals_cfg)
    THEME_LABELS[:] = list(themes_cfg)
    tag_rx = {t: keyword_regex(words) for t, words in {**animals_cfg, **themes_cfg}.items()}
    keyword_rx = keyword_regex(cfg.get("keywords") or [])
    exclude_rx = keyword_regex(cfg.get("exclude_keywords") or [])
    hide = {str(h).strip().lower() for h in (cfg.get("hide") or [])}

    previous_public = load_previous(DOCS / "conferences.json")
    previous_trial = load_previous(DOCS / "trial.json")
    previous_by_source = {}
    for item in (previous_public.get("conferences", []) + previous_trial.get("conferences", [])):
        if item.get("origin") == "auto":
            previous_by_source.setdefault(item["source"], {})[item["id"]] = item

    fetcher = Fetcher(settings)
    curated = curated_records(conf)
    public, trial, statuses = [], [], []

    for source in cfg.get("sources", []) or []:
        name = source["name"]
        if source.get("enabled", True) is False or not source.get("url"):
            continue
        status, found = "ok", []
        try:
            raw_text = fetcher.get(source["url"])
            raws = PARSERS[source["kind"]](raw_text, source["url"], source)
            for raw in raws:
                if exclude_rx and exclude_rx.search(raw["name"]):
                    continue
                if source.get("filter") == "topic" and keyword_rx and not keyword_rx.search(raw["name"]):
                    continue
                rec = auto_record(raw, source, tag_rx)
                if rec["id"] in hide or rec["name"].lower() in hide:
                    continue
                found.append(rec)
            print(f"[{name}] {len(raws)} events read, {len(found)} kept")
            if not raws:
                status = "no events found (page layout may have changed)"
        except Exception as exc:                       # keep yesterday's events for this source
            status = f"failed: {type(exc).__name__}: {exc}"[:200]
            print(f"[{name}] {status}", file=sys.stderr)
        # keep events seen before (archive), current run overrides
        kept = dict(previous_by_source.get(name, {}))
        for old in kept.values():                      # re-tag, in case the tag lists changed
            old["animals"], old["themes"] = assign_tags(old["name"], tag_rx, source.get("default_topics"))
            old["topics"] = old["animals"] + old["themes"]
        for rec in found:
            old = kept.get(rec["id"])
            if old and old.get("first_seen"):
                rec["first_seen"] = old["first_seen"]
            rec.setdefault("first_seen", TODAY.isoformat())
            kept[rec["id"]] = rec
        recs = [r for r in kept.values() if keep_by_age(r, archive_years)
                and r["id"] not in hide and r["name"].lower() not in hide
                and not (exclude_rx and exclude_rx.search(r["name"]))]
        statuses.append({"name": name, "home": source.get("home") or source["url"], "status": status,
                         "count": len(recs), "trial": bool(source.get("trial"))})
        for rec in recs:
            is_public = not source.get("trial") and (source["kind"] != "sheet_csv" or rec.get("approved"))
            (public if is_public else trial).append(rec)

    curated = [r for r in curated if keep_by_age(r, archive_years)]
    public_list = merge(list(curated), sorted(public, key=sort_key))
    # Trial items that duplicate a public item are dropped from the review list (already covered)
    trial_list = []
    for rec in sorted(trial, key=sort_key):
        if any(rec["id"] == p["id"] or same_event(p, rec) for p in public_list):
            continue
        merge(trial_list, [rec])
    public_list.sort(key=sort_key)
    trial_list.sort(key=sort_key)

    meta = {
        "updated": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "today": TODAY.isoformat(),
        "update_frequency": settings.get("update_frequency", "weekly"),
        "submit_url": settings.get("submit_url", ""),
        "animal_labels": ANIMAL_LABELS,
        "theme_labels": THEME_LABELS,
        "sources": [{"name": "Starting list", "home": "", "status": "ok", "count": len(curated), "trial": False}]
                   + statuses,
    }
    DOCS.mkdir(exist_ok=True)
    (DOCS / "conferences.json").write_text(
        json.dumps({**meta, "conferences": public_list}, ensure_ascii=False, indent=1), encoding="utf-8")
    attention = attention_items(curated, fetcher, bool(settings.get("check_links", True)))
    if settings.get("look_for_deadlines", True):
        attention = deadline_hint_items(conf, curated, fetcher) + attention
    if settings.get("check_for_changes", True):
        attention = change_items(conf, curated, fetcher) + attention
    (DOCS / "trial.json").write_text(
        json.dumps({**meta, "conferences": trial_list, "attention": attention}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    (DOCS / "conferences.ics").write_text(build_ics(public_list), encoding="utf-8", newline="")
    write_notice(trial_list, attention, statuses, settings)
    print(f"Public: {len(public_list)} conferences; review list: {len(trial_list)}; attention: {len(attention)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
