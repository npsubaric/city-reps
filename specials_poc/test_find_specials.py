"""Offline tests for the parts of the specials pipeline that don't need an API."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from find_specials import (  # noqa: E402
    dedupe_places, happy_hour_text, normalize_specials, page_text, specials_links,
)


def test_dedupe_keeps_one_row_per_place():
    rows = [
        {"doing_business_as_name": "The Bar", "address": "1 N Main St", "zip_code": "60622",
         "license_description": "Tavern", "latitude": "41.9", "longitude": "-87.67"},
        {"doing_business_as_name": "the bar", "address": "1 n main st", "zip_code": "60622",
         "license_description": "Tavern"},
        {"doing_business_as_name": "", "address": "2 N Main St"},
    ]
    places = dedupe_places(rows)
    assert len(places) == 1
    assert places[0]["latitude"] == 41.9


def test_happy_hour_text_picks_happy_hour_only():
    hours = [
        {"secondaryHoursType": "KITCHEN", "weekdayDescriptions": ["Monday: 5–10 PM"]},
        {"secondaryHoursType": "HAPPY_HOUR", "weekdayDescriptions": ["Monday: 4–6 PM", "Tuesday: 4–6 PM"]},
    ]
    assert happy_hour_text(hours) == "Monday: 4–6 PM; Tuesday: 4–6 PM"
    assert happy_hour_text([]) == ""


def test_page_text_drops_scripts():
    html = "<html><script>var x=1</script><body><h1>Happy Hour</h1><p>$5 drafts  4-6pm</p></body></html>"
    assert page_text(html) == "Happy Hour $5 drafts 4-6pm"


def test_specials_links_ranks_and_filters():
    html = """
      <a href="/menu">Menu</a>
      <a href="/happy-hour">Happy Hour</a>
      <a href="https://instagram.com/thebar">Instagram</a>
      <a href="/menu.pdf">Menu PDF</a>
      <a href="/about">About</a>
      <a href="https://www.thebar.com/">Home</a>
    """
    links = specials_links(html, "https://www.thebar.com/")
    assert links[0] == "https://www.thebar.com/happy-hour"
    assert "https://www.thebar.com/menu" in links
    assert all("instagram" not in u and not u.endswith(".pdf") and "about" not in u for u in links)
    assert "https://www.thebar.com/" not in links


def test_normalize_specials_cleans_days_and_times():
    raw = [
        {"title": "Happy hour", "details": "$5 drafts", "days": ["Fri", "Mon", "Funday"],
         "start_time": "16:00", "end_time": "6pm", "kind": "happy_hour",
         "source_url": "https://x.com/hh", "evidence": "$5 drafts 4-6"},
        {"title": "", "details": "", "days": [], "kind": "other", "source_url": "", "evidence": ""},
    ]
    out = normalize_specials(raw)
    assert len(out) == 1
    assert out[0]["days"] == "Mon,Fri"
    assert out[0]["start_time"] == "16:00"
    assert out[0]["end_time"] == ""
