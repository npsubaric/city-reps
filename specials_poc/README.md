# Specials proof of concept

Can a pipeline find food and drink specials before any business signs up?
This checks a sample of West Town bars and restaurants end to end and reports
how much it found. It is separate from City Reps: it reads the same city
license data but writes nothing to Supabase.

```mermaid
flowchart LR
    A[City licenses<br/>Tavern + liquor, ZIP 60622/60642] --> B[Google Places<br/>website + happy hour times]
    B --> C[Their website<br/>homepage + specials pages]
    C --> D[Claude<br/>text to structured specials]
    D --> E[output/*.csv + summary]
```

## Run it

1. Add two repository secrets under **Settings > Secrets and variables > Actions**:
   - `GOOGLE_PLACES_API_KEY`: a Google Cloud API key with **Places API (New)** enabled.
   - `ANTHROPIC_API_KEY`: from console.anthropic.com.
2. Go to **Actions > Specials POC > Run workflow**, pick how many places (default 20).
3. When it finishes, the run page shows a summary table. Download
   **specials-poc-results** for `places.csv` and `specials.csv`.

Locally: `pip install -r specials_poc/requirements.txt`, export both keys, then
`python specials_poc/find_specials.py --limit 20`. Tests: `python -m pytest -q specials_poc`.

## What it records

`specials.csv` has one row per special: place, title, details, price, days,
start and end time, kind (happy hour, drink, food, brunch, event), the page it
came from and the exact words on that page as evidence, so each one can be checked.

## Known limits

- Menus posted only as PDFs or images, and sites that load everything with
  JavaScript, come back empty.
- Specials posted only on Instagram are not covered yet (next step: the
  Instagram Business Discovery API).
- It respects each site's robots.txt and waits a second between pages.
- Everything found is unverified until a person or the business confirms it.
