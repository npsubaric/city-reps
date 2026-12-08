"""Proof of concept: find food and drink specials for West Town bars and restaurants.

Can a pipeline fill the specials site before any business signs up? This script
answers that for a small sample, end to end:

  1. City of Chicago business licenses -> places in West Town that serve alcohol
  2. Google Places API -> each place's website and its happy hour times
  3. The place's own website -> homepage plus any specials / happy hour pages
  4. Claude -> turns that page text into structured specials (item, price, days, times)

Nothing is written to Supabase. Results land in specials_poc/output/ as CSVs plus
a short summary, so we can judge how good the data is before building more.

Run from the repo root (needs GOOGLE_PLACES_API_KEY and ANTHROPIC_API_KEY):
    python specials_poc/find_specials.py --limit 20
"""
import argparse
import csv
import json
import os
import re
import sys
import time
from datetime import date
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

LICENSES_URL = "https://data.cityofchicago.org/resource/r5kz-chrr.json"
PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
OUT_DIR = Path(__file__).parent / "output"

# West Town's two main ZIP codes: 60622 (Wicker Park, Ukrainian Village, East
# Village) and 60642 (Noble Square, River West edge).
ZIP_CODES = ("60622", "60642")
# Licenses that mean a place serves alcohol: bars ("Tavern") and restaurants
# with a liquor license ("Consumption on Premises - Incidental Activity").
LICENSE_TYPES = ("Tavern", "Consumption on Premises - Incidental Activity")

# Words in a link's text or address that suggest a page lists deals
SPECIALS_WORDS = ("happy hour", "happy-hour", "happyhour", "special", "deal",
                  "promo", "event", "drink", "menu", "brunch", "weekly")
MAX_EXTRA_PAGES = 4          # pages fetched per site besides the homepage
MAX_TEXT_PER_PLACE = 15000   # characters of page text sent to Claude
USER_AGENT = "SpecialsPOC/0.1 (research prototype; contact via github.com/npsubaric)"
MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


# ---------- 1. City licenses ----------

def fetch_licensed_places(limit):
    """Active liquor-licensed places in West Town, one row per place."""
    types = ", ".join(f"'{t}'" for t in LICENSE_TYPES)
    zips = ", ".join(f"'{z}'" for z in ZIP_CODES)
    where = (f"license_description in ({types}) and zip_code in ({zips}) "
             f"and expiration_date >= '{date.today()}'")
    params = {"$where": where, "$order": "doing_business_as_name", "$limit": 5000}
    rows = requests.get(LICENSES_URL, params=params, timeout=120).json()
    return dedupe_places(rows)[:limit]


def dedupe_places(rows):
    """A place can hold several licenses; keep one row per name + address."""
    seen, places = set(), []
    for r in rows:
        name = (r.get("doing_business_as_name") or "").strip()
        address = (r.get("address") or "").strip()
        key = (name.upper(), address.upper())
        if not name or key in seen:
            continue
        seen.add(key)
        places.append({
            "name": name,
            "address": address,
            "zip_code": r.get("zip_code"),
            "license_type": r.get("license_description"),
            "latitude": float(r["latitude"]) if r.get("latitude") else None,
            "longitude": float(r["longitude"]) if r.get("longitude") else None,
        })
    return places


# ---------- 2. Google Places ----------

def look_up_place(place, api_key):
    """Find the place on Google: its website and happy hour times, if listed."""
    body = {"textQuery": f"{place['name']}, {place['address']}, Chicago, IL", "pageSize": 1}
    if place["latitude"] and place["longitude"]:
        body["locationBias"] = {"circle": {
            "center": {"latitude": place["latitude"], "longitude": place["longitude"]},
            "radius": 250.0}}
    headers = {
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": ("places.id,places.displayName,places.formattedAddress,"
                             "places.websiteUri,places.regularSecondaryOpeningHours"),
    }
    response = requests.post(PLACES_URL, json=body, headers=headers, timeout=30)
    response.raise_for_status()
    results = response.json().get("places", [])
    if not results:
        return {"google_name": "", "website": "", "happy_hour": ""}
    p = results[0]
    return {
        "google_name": p.get("displayName", {}).get("text", ""),
        "website": p.get("websiteUri", ""),
        "happy_hour": happy_hour_text(p.get("regularSecondaryOpeningHours", [])),
    }


def happy_hour_text(secondary_hours):
    """Google's HAPPY_HOUR hours as one readable line, or '' if none."""
    for hours in secondary_hours:
        if hours.get("secondaryHoursType") == "HAPPY_HOUR":
            return "; ".join(hours.get("weekdayDescriptions", []))
    return ""


# ---------- 3. The place's website ----------

def allowed_by_robots(url, session):
    """Respect the site's robots.txt. If it can't be read, assume allowed."""
    root = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    parser = RobotFileParser()
    try:
        r = session.get(root + "/robots.txt", timeout=15)
        if r.status_code >= 400:
            return True
        parser.parse(r.text.splitlines())
        return parser.can_fetch(USER_AGENT, url)
    except requests.RequestException:
        return True


def page_text(html):
    """Visible text of a page, scripts and navigation chrome removed."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text)


def specials_links(html, base_url):
    """Links on the same site that look like specials, happy hour or menu pages.

    Pages whose link mentions happy hour or specials come first, menus last.
    """
    soup = BeautifulSoup(html, "html.parser")
    site = urlparse(base_url).netloc.removeprefix("www.")
    scored = {}
    for a in soup.find_all("a", href=True):
        url = urljoin(base_url, a["href"]).split("#")[0]
        if urlparse(url).netloc.removeprefix("www.") != site or url.rstrip("/") == base_url.rstrip("/"):
            continue
        if url.lower().endswith((".pdf", ".jpg", ".jpeg", ".png")):
            continue
        label = f"{a.get_text(' ', strip=True)} {url}".lower()
        score = sum(3 if w in ("happy hour", "happy-hour", "happyhour", "special", "deal") else 1
                    for w in SPECIALS_WORDS if w in label)
        if score:
            scored[url] = max(score, scored.get(url, 0))
    return [u for u, _ in sorted(scored.items(), key=lambda kv: -kv[1])][:MAX_EXTRA_PAGES]


def gather_site_text(website, session):
    """Homepage plus likely specials pages, as (pages_checked, combined_text)."""
    if not website or not allowed_by_robots(website, session):
        return [], ""
    pages, chunks = [], []
    try:
        home = session.get(website, timeout=20)
        home.raise_for_status()
    except requests.RequestException:
        return [], ""
    pages.append(website)
    chunks.append(f"[PAGE {website}]\n{page_text(home.text)}")
    for url in specials_links(home.text, home.url):
        if not allowed_by_robots(url, session):
            continue
        try:
            r = session.get(url, timeout=20)
            r.raise_for_status()
        except requests.RequestException:
            continue
        pages.append(url)
        chunks.append(f"[PAGE {url}]\n{page_text(r.text)}")
        time.sleep(1)  # be polite to small restaurant sites
    return pages, "\n\n".join(chunks)[:MAX_TEXT_PER_PLACE]


# ---------- 4. Claude: page text -> structured specials ----------

SPECIALS_TOOL = {
    "name": "record_specials",
    "description": "Record every food or drink special stated on the pages.",
    "input_schema": {
        "type": "object",
        "properties": {
            "specials": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Short name, e.g. 'Happy hour' or 'Taco Tuesday'"},
                        "details": {"type": "string", "description": "What the deal is, e.g. '$5 margaritas, half-off apps'"},
                        "price": {"type": "string", "description": "Price or discount as written, or ''"},
                        "days": {"type": "array", "items": {"type": "string", "enum": DAYS}},
                        "start_time": {"type": "string", "description": "24h HH:MM, or ''"},
                        "end_time": {"type": "string", "description": "24h HH:MM, or ''"},
                        "kind": {"type": "string", "enum": ["happy_hour", "drink", "food", "brunch", "event", "other"]},
                        "source_url": {"type": "string", "description": "The [PAGE ...] the special came from"},
                        "evidence": {"type": "string", "description": "The exact words on the page, under 25 words"},
                    },
                    "required": ["title", "details", "days", "kind", "source_url", "evidence"],
                },
            }
        },
        "required": ["specials"],
    },
}

PROMPT = """Below is text from a Chicago bar or restaurant's website ({name}).
Find every recurring or current food or drink special: happy hours, daily deals
(like Taco Tuesday), drink specials, brunch deals. Only record what the text
actually states. Do not guess days, times or prices that are not written.
Regular menu prices are not specials. If there are no specials, record an empty list.

{text}"""


def extract_specials(name, text, client):
    if not text:
        return []
    message = client.messages.create(
        model=MODEL,
        max_tokens=2000,
        tools=[SPECIALS_TOOL],
        tool_choice={"type": "tool", "name": "record_specials"},
        messages=[{"role": "user", "content": PROMPT.format(name=name, text=text)}],
    )
    for block in message.content:
        if block.type == "tool_use":
            return normalize_specials(block.input.get("specials", []))
    return []


def normalize_specials(specials):
    """Clean the model's output: known days only, in week order; HH:MM times."""
    clean = []
    for s in specials:
        days = [d for d in DAYS if d in set(s.get("days") or [])]
        clean.append({
            "title": (s.get("title") or "").strip(),
            "details": (s.get("details") or "").strip(),
            "price": (s.get("price") or "").strip(),
            "days": ",".join(days),
            "start_time": s.get("start_time", "") if re.fullmatch(r"\d{2}:\d{2}", s.get("start_time") or "") else "",
            "end_time": s.get("end_time", "") if re.fullmatch(r"\d{2}:\d{2}", s.get("end_time") or "") else "",
            "kind": s.get("kind", "other"),
            "source_url": s.get("source_url", ""),
            "evidence": (s.get("evidence") or "").strip(),
        })
    return [s for s in clean if s["title"] or s["details"]]


# ---------- Output ----------

def write_csv(path, rows, fields):
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def summary(places, specials):
    n = len(places)
    with_site = sum(1 for p in places if p["website"])
    with_hh = sum(1 for p in places if p["google_happy_hour"])
    with_specials = sum(1 for p in places if p["specials_found"])
    lines = [
        f"# Specials proof of concept: {date.today()}",
        "",
        f"- Places checked: **{n}** (West Town, ZIP {', '.join(ZIP_CODES)}, liquor-licensed)",
        f"- Google lists a website: **{with_site}**",
        f"- Google lists happy hour times: **{with_hh}**",
        f"- Specials found on their website: **{with_specials}** places, **{len(specials)}** specials",
        "",
        "| Place | Website | Google happy hour | Specials found |",
        "| --- | --- | --- | --- |",
    ]
    for p in places:
        site = f"[link]({p['website']})" if p["website"] else "none"
        lines.append(f"| {p['name']} | {site} | {p['google_happy_hour'] or '—'} | {p['specials_found']} |")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()

    google_key = os.environ.get("GOOGLE_PLACES_API_KEY")
    if not google_key or not os.environ.get("ANTHROPIC_API_KEY"):
        print("Set GOOGLE_PLACES_API_KEY and ANTHROPIC_API_KEY first.")
        sys.exit(1)
    import anthropic  # imported here so the tests don't need it
    client = anthropic.Anthropic()
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    places = fetch_licensed_places(args.limit)
    print(f"{len(places)} West Town places from city licenses")

    all_specials = []
    for place in places:
        print(f"- {place['name']} ({place['address']})")
        try:
            google = look_up_place(place, google_key)
        except requests.RequestException as e:
            print(f"  Google lookup failed: {e}")
            google = {"google_name": "", "website": "", "happy_hour": ""}
        pages, text = gather_site_text(google["website"], session)
        try:
            found = extract_specials(place["name"], text, client)
        except Exception as e:  # one bad response shouldn't stop the run
            print(f"  Extraction failed: {e}")
            found = []
        place.update({
            "google_name": google["google_name"],
            "website": google["website"],
            "google_happy_hour": google["happy_hour"],
            "pages_checked": len(pages),
            "specials_found": len(found),
        })
        for s in found:
            all_specials.append({"place": place["name"], "address": place["address"], **s})
        print(f"  website: {google['website'] or 'none'} | pages: {len(pages)} | specials: {len(found)}")

    OUT_DIR.mkdir(exist_ok=True)
    write_csv(OUT_DIR / "places.csv", places, list(places[0].keys()) if places else ["name"])
    write_csv(OUT_DIR / "specials.csv", all_specials,
              ["place", "address", "title", "details", "price", "days", "start_time",
               "end_time", "kind", "source_url", "evidence"])
    report = summary(places, all_specials)
    (OUT_DIR / "summary.md").write_text(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(report)
    print(report)


if __name__ == "__main__":
    main()
