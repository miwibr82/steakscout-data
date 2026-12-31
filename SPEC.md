# Steak Scout Backend — Specification v1

Status: design agreed, not yet implemented.
Date: 2026-12-21.
Brand: Steak Scout — "It's Steak O'Clock."
Repos: `steakscout-data` (backend, public) · `steakscout-android` (Android)
Scope: the data pipeline and published data contract that feed the Steak Scout Android app.

---

## 1. Purpose

Produce, weekly, an accurate dataset of Australian venues that serve steak, including
venues with recurring weekday steak-night specials, and publish it as static files that
an Android app downloads and queries locally.

The backend has no runtime API. It is a batch pipeline plus a static file distribution
channel. All search, filtering and map interaction happen on the device against a local
database.

### 1.1 Goals

- Cover venues that serve steak and venues that run weekday steak-night specials.
- Be accurate: precision matters more than recall for what gets published.
- Cost nothing to run: free compute, free storage, free egress.
- Get cheaper over time: never re-process what has already been ruled out.
- Be auditable: every published claim traces to a source URL and a timestamp.
- Support human review before publication, especially during the first trial.

### 1.2 Non-goals

- No server-side search API, no map tile hosting, no user accounts.
- No user-generated content in v1 (a small report endpoint may come later).
- No venue photography in v1 (category icons only).
- No booking-platform integration in v1 (only links detected on the venue's own site).
- No suburb/postcode gazetteer in v1 (see §13; venue fields cover search).

---

## 2. Constraints and decisions

| Constraint | Decision |
|---|---|
| Budget | $0. No paid services, no domain purchase, no API keys that cost money. |
| Compute | GitHub Actions, **public repository**, standard `ubuntu-latest` runners (free, unlimited, 4 vCPU / 16 GB / 14 GB SSD, 6 h per job, 20 concurrent jobs). |
| Distribution | **Cloudflare Pages** static hosting on a free `*.pages.dev` subdomain (unlimited static requests, `_headers` supported). |
| Migration path | R2 + custom domain later; the publish step is an adapter, not a rewrite. |
| Venue source | **Overture Maps Places only.** No OSM. |
| Venue licensing | Overture Places is CDLA-Permissive-2.0; no ODbL obligations because no OSM data enters the pipeline. |
| App data | Weekly static snapshot + local SQLite/Room DB. |
| Durable state | Versioned JSONL in the repository. |
| Human review | Git-based: queue file out, decisions file in, generated HTML report for triage. |
| Local parity | Every stage runs locally against the same cache and the same code as CI. |

### 2.1 Why GitHub Actions

Overture's Australian bbox is roughly 1–2 GB of Parquet and a few minutes of DuckDB, which
is cheap. Crawling is the expensive part, so the design relies on incremental state rather
than raw throughput. On a **public** repository, standard runners are free and unlimited;
on a private repository the free plan gives roughly 2,000 Linux minutes (about 33 hours)
per month, which would be a hard cap.

Two obligations that come with this choice:

1. Scheduled workflows on public repositories are **disabled after 60 days without
   repository activity**. The weekly state commit (§8) doubles as the activity signal.
2. GitHub's terms forbid using Actions as a general-purpose scraping farm. A weekly,
   polite crawl producing this project's own dataset is within scope; a 24/7 crawler is not.

---

## 3. Architecture

```
                 ┌──────────────────────────── GitHub Actions (weekly) ───────────────────────────┐
                 │                                                                                │
Overture S3 ──► discover ──► plan ──► crawl ──► extract ──► derive ──► publish ──► Cloudflare Pages
 (pinned           │           │        │  (network)   (pure)     (pure)        │
  release)         │           │        │                                       ├─ manifest.json
                   ▼           ▼        ▼                                       ├─ vN/venues.json(.gz)
             state.jsonl  crawl queue  caches                                    ├─ review/index.html
             runs/*.json  (tiers)      (http/render/pdf/image/llm)                 └─ licenses/*
                 │
                 └── committed to the repository (state + review + calibration)
```

Stages are split into **network** (`crawl`) and **pure** (`discover` partially, `plan`,
`extract`, `derive`, `publish`) so iteration never re-fetches anything that is already
cached. `discover` is network only when the cached Parquet extract is missing or the
release changes.

### 3.1 Runtime

- Python 3.12, package name `steakscout`.
- DuckDB (`httpfs`, `spatial`) for Overture Parquet, cached extracts, and spatial joins.
- httpx for HTTP fetches; selectolax for static HTML parsing.
- Playwright with `chromium-headless-shell` for browser escalation only; CI installs it with
  `playwright install --with-deps --only-shell` rather than full Chromium.
- pypdfium2 for PDF text extraction and page rendering; Tesseract for OCR of image-only
  pages and standalone menu images.
- Protego for robots.txt enforcement.
- Pydantic models for state and published records.
- PyYAML for human-edited YAML config (`brands.yaml`, `decisions.yaml`, `expected.yaml`).
- pytest for tests (dev-only).

---

## 4. Data source: Overture Places

### 4.1 Release handling

- Query `s3://overturemaps-us-west-2/release/<release>/theme=places/type=place/*` with DuckDB.
- Pin the release in config (`overture.release`), default `2026-12-16.0` during the trial.
- Overture keeps only the last two monthly releases, so a cached extract is mandatory for
  reproducibility and for reruns after a release ages out.
- Cache the extracted, filtered Parquet under `cache/overture/<release>/<bbox-hash>.parquet`.
- `--release` overrides; `--refresh-overture` forces re-download.

### 4.2 Extraction query

```sql
SELECT
  id                                   AS overture_id,
  names.primary                        AS name,
  basic_category,
  taxonomy.primary                     AS category_primary,
  taxonomy.hierarchy                   AS category_path,
  confidence                           AS overture_confidence,
  operating_status,
  websites, socials, emails, phones,
  brand.names.primary                  AS brand_name,
  brand.wikidata                       AS brand_wikidata,
  addresses[1].freeform                AS address_freeform,
  addresses[1].locality                AS locality,
  addresses[1].region                  AS region,
  addresses[1].postcode                AS postcode,
  bbox.xmin AS lon, bbox.ymin AS lat
FROM read_parquet('s3://overturemaps-us-west-2/release/<release>/theme=places/type=place/*')
WHERE bbox.xmin BETWEEN :lon_min AND :lon_max
  AND bbox.ymin BETWEEN :lat_min AND :lat_max
  AND confidence >= 0.6
  AND coalesce(operating_status, 'open') <> 'permanently_closed'
```

`bbox.*` comparisons are used directly (not wrapped in functions) so Parquet row-group
statistics prune data. Column selection is explicit to keep the transfer small.

### 4.3 Geography

- Schema and pipeline are Australia-shaped from day one.
- National extent: `lat -43.7 … -10.6`, `lon 112.9 … 153.6`.
- Rollout order: **Melbourne metro (including Keilor, Taylors Lakes, and the western
  corridor)** → Victoria → NSW → QLD → SA → WA → TAS → ACT → NT.
- The first trial bbox is deliberately narrow: `south=-37.82, west=144.75, north=-37.65,
  east=144.99` (covers the CBD and the Keilor/Taylors Lakes area).
- `--bbox`, `--state`, and `--metro` are mutually exclusive selectors.

### 4.4 Category mapping

Overture taxonomy → app-facing `category` (closed set):

| App category | Overture rule (first match wins) |
|---|---|
| `steakhouse` | `category_primary = 'steakhouse'` or `'steakhouse'` in `category_path` |
| `pub` | `'pub'` in `category_path` (includes `irish_pub`, `gastropub`) |
| `club` | `'social_club'`, `'club'`, or `'rsl_club'` in `category_path` |
| `winery` | `'winery'` in `category_path` |
| `bistro` | `'bistro'` in `category_path` |
| `hotel` | `'hotel'` in `category_path` **and** not already `pub` |
| `bar` | `basic_category = 'bar'` |
| `restaurant` | `basic_category = 'restaurant'` |
| `cafe` | `basic_category = 'cafe'` |
| `other` | anything else |

`category_raw` (the Overture primary value) is retained in state for audit.

### 4.5 Licensing and attribution

- Published data derives from Overture Places (CDLA-Permissive-2.0, plus Apache-2.0 for
  some source records).
- Ship `licenses/CDLA-Permissive-2.0.txt` and an attribution entry in the manifest.
- App shows: “Places data © Overture Maps Foundation, overturemaps.org, licensed under
  CDLA-Permissive-2.0.”
- No OSM data is used, so no ODbL share-alike applies.

---

## 5. Discovery and pre-crawl filtering

Discovery turns Overture rows into **candidates**. Most venues are eliminated here, before
any network request.

### 5.1 Hard exclusions (tier T0, never crawled)

- `operating_status = 'permanently_closed'`.
- `overture_confidence < 0.6`.
- Coordinates missing or outside Australia.
- No owned website (social profiles do not rescue a venue); exclusion reason `no_website`.
- Category is clearly irrelevant: sushi, dessert, ice cream, coffee/juice, bakery,
  sandwich, pizza, burger, fast food, kebab, vegan-only.
- Brand is on the deny list (§5.1.1).
- Duplicate of an existing record (see §5.3).

### 5.1.1 Brand deny list

This is the cheapest filter in the pipeline, and it is **permanent**, so it is curated,
versioned and reviewable — never guessed at runtime.

**Matching rules**

1. Normalise: lowercase, NFKD-fold, strip apostrophes and punctuation, collapse whitespace,
   drop `pty ltd`, `australia`, leading `the`.
2. Match in order: Overture `brand.names.primary` → alias list → `names.primary`
   token-prefix (for chains Overture does not brand-tag).
3. The **allow list wins** over the deny list; `review/decisions.yaml` wins over both.
4. Record `exclusion_reason=brand_deny`, `matched_brand`, `matched_rule` in state.
5. Deny applies regardless of category — a mis-tagged McDonald's is still a McDonald's.
6. Changing `brands.yaml` bumps its version; excluded venues whose rule changed are
   re-evaluated on the next `discover` (they are not silently left excluded).

**Seeding and maintenance**

- `discover --brands-report` emits the top ~200 brands by candidate count in the bbox,
  with counts, example names, wikidata IDs and current exclusion status. Curate from that
  list rather than from imagination — it finds chains nobody thought of and shows which
  exclusions actually save work.
- `--explain-exclusions` prints exclusions grouped by brand, so a wrong entry is visible.
- Review quarterly, and whenever a brand is added to the allow list.

**Group A — hard deny (non-steak, 2026 status noted)**

| Group | Brands (aliases in parentheses) |
|---|---|
| Burgers / fast food | McDonald's (Maccas, Macca's), Hungry Jack's (HJ's), KFC (Kentucky Fried Chicken), Red Rooster, Oporto, Subway, Grill'd, Betty's Burgers, Milky Lane, Huxtaburger, Royal Stacks, 8bit, Schnitz, Five Guys, Wendy's (US burgers; distinct from Wendy's Milk Bar), Chargrill Charlie's, El Jannah |
| Pizza | Domino's (Domino's Pizza), Pizza Hut, Crust (Crust Gourmet Pizza) |
| Chicken | Nando's, Chicken Treat |
| Mexican | Guzman y Gomez (GYG), Zambrero, Mad Mex, Taco Bell, Taco Bill, Salsa's Fresh Mex |
| Asian | Roll'd, Sushi Hub, Sushi Sushi, Sushi Train, Marugame Udon, PappaRich, Noodle Box, Wok in a Box |
| Bakery / café / coffee | Bakers Delight, Ferguson Plarre, Banjo's Bakery, Muffin Break, Jamaica Blue, The Coffee Club, Zarraffa's, Gloria Jean's, Hudsons Coffee, Dome (steak sandwich only), Starbucks, Cibo Espresso |
| Dessert / juice | Boost Juice, Chatime, Gong Cha, Sharetea, Baskin-Robbins, Cold Rock, Gelatissimo, Donut King, Krispy Kreme, Wendy's Milk Bar |
| Salad | Soul Origin |
| Convenience / petrol / supermarket | 7-Eleven, BP, Ampol, On the Run (OTR), Reddy Express (ex-Coles Express), Costco, ALDI, Coles, Woolworths, IGA |
| Cinema | Event Cinemas, Hoyts |

Also keep **defunct or exited** brands in the deny list — stale Overture records and old
websites still exist: Carl's Jr (exited AU), Pizza Capers (ceased 2026), Pizza Haven
(defunct), Eagle Boys (defunct), Michel's Patisserie (brand ended 2025), Sumo Salad
(wound up), Wagamama (exited 2014).

**Group B — do not deny (serves a steak meal)**

Hog's Breath Cafe, Lone Star Rib House & Brews, Outback Steakhouse, Rashays, Ribs & Rumps,
Sporting Globe, Ribs & Burgers, The Bavarian, Munich Brauhaus, La Porchetta,
Sizzler (no current AU outlets; 2027 relaunch).

Plus, by category rather than brand: **ALH Hotels**, **Australian Venue Co**,
**Endeavour Group** venues, **RSL / Returned Services League**, bowls clubs, social clubs,
winery restaurants. These are pub and club networks — hundreds of venues with steak. Never
deny them by brand.

Explicit category non-exclusions: `pub`, `bar`, `sports bar`, `bistro`, `steakhouse`,
`char grill`, `club`, `RSL`, `social club`, `winery`, `hotel`. In Australia “Hotel” almost
always means a pub.

**Group C — uncertain (per-venue, not brand-level)**

Hotel groups (Accor, IHG, etc.): restaurant menus vary by property, so deny only per venue
on menu evidence, never by brand.

Each exclusion is stored in state with `exclusion_reason` so it is never rediscovered or
re-crawled, and so the recall report can explain a miss.

### 5.2 Address resolution (build time, free)

**Why it is needed (measured).** On the cached Melbourne extract (release 2026-12-16.0,
126,394 places; 15,841 food/drink-relevant places):

| Field | Food/drink coverage |
|---|---|
| any address entry | 100% |
| street (`freeform`) | 99.1% |
| `locality` | 99.6% |
| `postcode` | 97.7% |
| `region` (state) | 98.3% (96.6% as `AU-VIC`, 3.4% as `VIC`) |
| `website` | 55.4% |
| `operating_status` | 0.7% (effectively absent) |

Raw fields are near-complete for Melbourne venues, but `locality` is **not a suburb**: 74.7%
of relevant places say `Melbourne` (including ones in Heidelberg 3079, Hawthorn 3122,
Camberwell 3124). `region` mixes `AU-VIC` and `VIC`. So reverse-geocoding is mainly for
**consistent, correct suburb/state**, not gap-filling; the gaps (0.4–2.3%) and likely
thinner rural coverage are the secondary reason. Overture does not join this itself: Places
fuses provider records (addresses arrive as-is from whichever provider supplied the row) and
does not join to OpenAddresses/G-NAF at record level; its separate Addresses theme is not
shipped for AU with a compatible licence.

**Method.** Offline point-in-polygon using ASGS Edition 4 SAL and POA boundaries
(CC BY 4.0, §13). No geocoding API, no per-venue cost, no rate limits.

- **Download once per ASGS edition** (yearly): SAL shapefile (~100 MB) and POA shapefile
  (~54 MB) from ABS. `geo build` trims to `code, name, state, geometry`, simplifies
  minimally (boundary accuracy preserved at ~1 m), and writes a compact GeoParquet cached in
  CI (`geo/au_sal_poa_v1.parquet` or Actions cache; not committed unless small enough).
- **Join** in DuckDB `spatial` (or shapely `STRtree`) per candidate point:
  - suburb + state from the containing SAL polygon (`ST_Intersects`; on multi-hit take the
    smallest area);
  - postcode from the containing POA polygon (same rule);
  - no containing polygon → nearest polygon within 250 m, set `possible_misgeocode`; else
    keep Overture's postcode/locality as-is with `suburb_source: "overture"`.
- **Order of operations:** runs on candidates that survive §5.1 hard filters, **before**
  fingerprinting/dedupe (§5.3), so fingerprints use canonical suburb/postcode.
- **Field rules:**
  - `suburb` = SAL name (authoritative). Overture `locality` is retained as `locality_raw`
    only when it differs and is not the generic `Melbourne`.
  - `postcode` = Overture postcode when it matches the POA polygon; if it disagrees, use
    the polygon and add `possible_misgeocode` to `quality_flags`, route to review.
  - `state` = SAL state code (`VIC`, `NSW`, …), normalised from `AU-VIC` / `VIC`.
  - `street` = Overture `freeform` as-is (not normalised in v1).
- Only drop a venue if coordinates are missing or outside Australia, or neither polygon nor
  Overture provides a locality. A missing street address is not disqualifying — directions
  work from coordinates.

The polygons are used **only at build time**. They are not published in v1.

### 5.3 Deduplication

Merge two Overture rows only when:

- phone numbers match exactly (normalised), **or**
- normalised name similarity ≥ 0.9 **and** distance ≤ 30 m.

Keep the record with higher `overture_confidence`, union `websites` and `socials`, and
record the merged `overture_id`s. Anything looser merges food-court tenants.

### 5.4 Name-level plausibility (cheap triage)

If the category is ambiguous, score the name for steak/grill/pub signals. Names with no
signal and an irrelevant category go straight to T0 with `exclusion_reason=name_no_signal`
— no page is fetched.

---

## 6. Crawling policy

### 6.1 Politeness and bounds

- User agent: `SteakScoutBot/1.0 (+https://github.com/<owner>/steakscout-data; weekly venue data)`.
- robots.txt enforced via Protego. An S3-style `403` containing `AccessDenied`/`NoSuchKey`
  is treated as “robots unavailable”, not a blanket block (carried over from the prototype).
- Per-domain delay: 1 s minimum, shared across venues on the same domain.
- Same-domain links only; reject social redirects and other-location paths.
- Caps per venue: 8 HTML pages, 5 PDFs, **8 OCR'd PDF pages total** (text-layer pages are
  free up to 30 per PDF), 8 images, 3 MB HTML body, 15 MB PDF, 12 MB image, 20 s render
  timeout. Hitting a cap never implies “no steak” — see §6.1.2.
- Caps per run: `--max-venues`, `--max-browser-minutes`, `--max-bytes` (see §7.4).

### 6.1.1 Working files and resource hygiene

Raw downloaded material is **scratch, never a product**.

- **Scratch directory per venue** (`$RUNNER_TEMP/sn/<venue-id>`): HTML bodies, PDFs, images
  and screenshots live here and are deleted in a `finally` block right after extraction
  (success or failure), so disk usage is bounded by the concurrent crawl workers, not the
  run length.
- **Kept from a crawl:** only structured output — offers, items, hours, content hashes,
  source URLs and the short `evidence` quote. Raw pages, PDFs and screenshots are never
  committed, cached, uploaded or published: menus are copyrighted works and the published
  product is facts + links, not copies. Reviewers see `source_url` + the evidence quote.
- **Browser:** one Chromium headless shell process per worker (2–4 workers on 4 vCPU /
  16 GB); a fresh context per URL, closed immediately after capture; media/font requests
  aborted, images fetched only where menu OCR is plausible; PDF URLs are fetched by httpx
  into scratch under the 15 MB cap rather than via the browser. A worker recycles its
  browser after N pages or when RSS exceeds ~1.5 GB (leak guard).
- **OCR:** tesseract runs as a bounded subprocess per page reading from disk, not holding
  whole PDFs/images in memory. Peak working set stays in the low GBs on a 16 GB runner.
- **Disk guard:** if free space on the scratch volume drops below 2 GB, the browser/asset
  stage stops admitting new venues and records them as deferred (`error`, retry next run).
- **Between runs:** CI persists nothing from crawling (only the §8.6 Overture, ASGS and
  Playwright caches); the runner VM is discarded. Locally `.cache/` persists for iteration:
  `cache prune --max-size 2GB` LRU-evicts raw renders/PDFs; derived extraction records and
  content hashes are small and kept. Raw-byte caches are never put in `actions/cache`.

### 6.1.2 Caps are not evidence of absence

Reaching a cap ends the visit, not the question. Every visit records `crawl_result`:

| `crawl_result` | Meaning |
|---|---|
| `found` | `steak_night` confirmed, or `steak_general` with the specials scan complete — stopped early on purpose |
| `complete` | every discovered candidate within caps was inspected |
| `truncated` | a cap stopped the visit while higher-priority candidates remained unvisited |
| `blocked` / `error` | robots refusal or fetch failure (unchanged, §8.3) |

- A truncated visit with no offer **never** becomes `no_steak`/T5. It stays `unknown`, gets
  `crawl_truncated` in `quality_flags`, and keeps its current tier.
- Record what was not reached: `caps_hit` (e.g. `["html_pages","pdfs","ocr_pages"]`) and
  the top ~10 skipped candidates as `pending_links` (`url`, `kind`, `score`). The next run
  resumes from `pending_links` first, with caps raised 1.5× for that venue only.
- If the second attempt is still truncated and inconclusive, the venue is parked
  (6–12 months) and queued for review with reason `crawl_truncated`; a decision entry can
  force `retry_with_browser` or a manual override.
- `crawl_result` is never derived from budget alone — only from what was actually
  inspected and what remained.

**Prioritisation (so caps fall on the least useful pages).** The crawl frontier is a
priority queue re-scored after every fetch, not a breadth-first walk:

| Priority | Candidates |
|---|---|
| P0 | Homepage (always), plus the hours page (opening/trading hours, contact-with-hours) |
| P1 | Specials/deals/offers/what's-on/events/steak/nightly pages and assets; day-named pages (`/tuesday-specials`) |
| P2 | Menu/dining/food/bistro pages; menu-food-specials PDFs and images |
| P3 | Other same-domain internal pages (about, functions, gallery …) |
| Never | privacy/terms, auth, cart/order, careers, other locations, social redirects; assets not linked from a menu/food/specials context |

- Scoring uses anchor text + URL path + page context. Positive: steak, specials, deals,
  offers, what's on, nightly/daily/weekly, days of week, menu, dining, bistro, food.
  Negative: drinks/wine/beer/cocktails/dessert/kids, gallery, functions, weddings,
  booking, shop, news/blog.
- Assets score from filename + anchor + nearby context. Icons (<300 px) and obvious
  hero/decor images are skipped. For PDFs, extract the text layer first (cheap); OCR only
  pages without a text layer, highest-signal pages first, under the 8-page OCR cap.
- Links discovered on a fetched page join the queue immediately (a menu page linking
  “Steak Night” outranks an unfetched about page).
- Stop conditions: `steak_night` found → stop the venue at once (still capture the hours
  page if not yet seen, within the same budget); `steak_general` found → keep scanning for
  a recurring special until caps or exhaustion; nothing found → exhaust P0–P2, then P3
  only if budget remains.
- Each visit records `crawl_stats` (`html`, `pdfs`, `ocr_pages`, `images`, `render_ms`) in
  state; `state/runs/<date>.json` aggregates cap hits by type and the
  `truncated & unknown` count, so cap values are tuned on evidence from the Melbourne
  trial rather than guessed.

### 6.2 Escalation ladder (the cost control)

| Step | What happens | When |
|---|---|---|
| 1. Static | httpx fetch + HTML parse + deterministic scan | Always for T1+ |
| 2. LLM triage | Workers AI classification of ambiguous text | Only when rules are ambiguous |
| 3. Browser | Playwright Chromium headless shell render, scroll, DOM text, link discovery | Only when static text shows steak/day signals but is inconclusive, or the page is JS-rendered |
| 4. Assets | PDF text, PDF OCR, image OCR | Only when menu/specials assets are discovered |

The browser is the expensive step and is never used for T1 venues that the static pass
already ruled out.

### 6.2.1 Blocked and error playbook

Nothing here bypasses access control: no CAPTCHA solving, no user-agent spoofing, no
proxies, no scraping booking platforms.

| Condition | Response |
|---|---|
| robots.txt disallows all paths | Do not fetch. `blocked`, `blocked_reason=robots`. Re-check the robots hash each tier visit and resume automatically if it changes to allow. Queue `robots_blocked` for a human. |
| robots disallows some paths | Fetch only allowed paths. If the menu is disallowed but the homepage is allowed, evaluate what is allowed and set `partial_block`. |
| HTTP 401 | Not a public page: `blocked`, `blocked_reason=http_401`, queue — usually a stale or wrong website in Overture. |
| HTTP 403 / WAF challenge | One browser render (Playwright Chromium headless shell) if robots allows; if still challenged → `blocked`, `blocked_reason=http_403` or `waf_challenge`, park. |
| CAPTCHA interstitial | `blocked`, `blocked_reason=captcha`, park and queue; never solved. |
| HTTP 429 | Honour `Retry-After`, raise the per-domain delay, record `rate_limited`; not a venue failure unless it persists. |
| DNS failure / domain gone | `error`; try `www.`/non-`www` and `http`→`https` variants once. Persists three attempts → queue `site_unreachable` (likely a stale website). |
| TLS error (expired/self-signed) | Retry once with certificate verification relaxed in the browser only, flag `tls_error`; static httpx stays strict. |
| Timeout | One retry with doubled timeout (static 10→20 s, render 20→30 s), then `error`. |
| HTTP 5xx | Retry next run; if a 503 looks like a WAF, one browser attempt. |
| Soft 404 (200 “page not found”) | Treat as 404 for link health; not a venue error if the homepage works. |
| Malformed HTML | Parser is tolerant; fall back to a browser render; else `error`. |
| PDF unreadable / OCR failure | Try the next PDF/image candidate, OCR at lower DPI once; else `unknown` + review reason `pdf_unreadable`/`ocr_failed`. |

Every condition sets `blocked_reason` (state-only) and, where relevant, `http_status`.
Browser fallback is attempted at most once per venue per run.

### 6.3 Link prioritisation

Score links by path, query and anchor text; prioritise menu, specials, steak, events, day
names, sports bar, bistro, dining. Exclude privacy, contact, booking, careers, account,
and other-location paths. Multi-location sites must not contribute another branch's menu as
evidence for the selected venue (carried over from the prototype).

### 6.4 LLM triage (optional, free)

- Endpoint: Cloudflare Workers AI REST (`/accounts/{id}/ai/run/{model}`), API token from
  GitHub secrets; same account as Pages.
- Free allowance: 10,000 neurons/day ≈ 500–800 pages/day on
  `@cf/meta/llama-3.1-8b-instruct-fp8-fast` at 2–4k tokens.
- Used only for: ambiguous classification, name/category plausibility, and one-line review
  summaries. Never authoritative for price, day, or dish extraction.
- Requests and responses cached by content hash; JSON-mode responses validated before use.
- Hard cap per run; on failure the pipeline degrades to rules-only.

---

## 7. Extraction rules

### 7.1 What qualifies as a steak night

A **weekday-anchored recurring offer** where a steak meal is the subject.

- Requires an explicit weekday or weekday range (§7.1.1: “Tue–Thu” and “daily” count;
  “available now” does not).
- **Steak is the subject** if the offer names `steak` (“steak night”, “steak special”,
  “steak of the day”) **or** names a recognised beef cut / steak phrase from the lexicon
  in §7.2 (“T-bone night”, “Porterhouse $25”, “Rump & chips”), subject always to the
  species guard and non-steak-form exclusion in §7.2.
- The weekday and the steak subject must sit in the **same offer line/sentence** (same
  heading or list item), not merely on the same page.
- Exclude steak sandwiches, burgers, wraps, rolls, paninis, toasties, sliders and pies
  (and the extended dish list in §7.2), applied to the cut name as well as to “steak”.
- Price is optional. If present, capture `price_text` and parsed `price_aud`.
- Time window captured when stated (`session: lunch | dinner | all_day`), not required.
- **Lunch-only specials count** (`session: lunch`).
- **Members-only deals count** (`members_only: true`) — RSL/bowls clubs.
- “Steak on the menu any night” is not a special; it is `steak_general`.
- A venue may have multiple specials (different days, different deals).
- A dated steak offer must not absorb a following different dated non-steak deal
  (carried over from the prototype).

#### 7.1.1 Weekday tokens and ranges

Canonical form everywhere (state, published, decisions): lowercase three-letter
`mon tue wed thu fri sat sun`; `specials[].days` is a sorted, deduplicated subset.

- Normalisation before lookup: lowercase, strip trailing `.`, strip a trailing plural
  `s`: `Tues.` → `tues` → `tue`; `Wednesdays` → `wed`; `Thurs` → `thur` → `thu`.
  Accepted tokens: `mon`/`monday`; `tue`/`tues`/`tuesday`; `wed`/`weds`/`wednesday`;
  `thu`/`thur`/`thurs`/`thursday`; `fri`/`friday`; `sat`/`saturday`; `sun`/`sunday`.
- Two-letter and single-letter tokens (`tu`, `th`, `m`, `t`, `w`, `f`, `s`) are **never**
  accepted — too many false positives (T-bone, S platter).
- Separators: hyphen, en/em dash, `–`, `to`, `through`, `thru`, `/`, `,`, `&`, `and`, `+`.
  Ranges expand inclusively and may wrap across the week (`fri–mon`); lists and ranges
  mix (`tue, wed & thu`). Cap expansion at 7 days.
- Group words: `daily`, `every day`, `everyday`, `every night`, `nightly`, `7 days`,
  `7 nights`, `7 days a week`, `7/7`, `all week`, `all nights` → all seven days;
  `weekdays`, `weeknights`, `weekday nights` → `mon–fri`; `weekends` → `sat–sun`.
- Recurrence guards (a day token alone is not enough):
  - an explicit calendar date or deictic (`fri 12 dec`, `this friday`, `tonight only`,
    `friday 25th`) is a one-off, not a recurring steak night;
  - `first/last <day> of the month` (monthly) is not a weekly steak night — excluded;
  - `public holidays excluded` / `except public holidays` is a note, not a day change;
  - `available now` / `until sold out` without a day is not a weekday anchor.
- `session` inference: `lunch`, `luncheon`, `midday` → `lunch`; `night(s)`, `evening`,
  `dinner` → `dinner`; both or `all day` → `all_day`; unstated → field omitted.

### 7.1.2 Special identity and merge rule

Special identity is syntactic, not semantic. Two observations represent the same special
only when all of these match:

- same venue;
- same sorted, deduplicated canonical `days` set;
- same normalised `deal` text: lowercase, punctuation and whitespace collapsed, truncated
  to 140 characters;
- same `members_only` flag (`false` when unstated);
- compatible `session` and price: equal when both known, or mergeable when one or both are
  unknown.

Unknown price or session is a wildcard for identity: an observation with a known value
merges with an observation where that field is unknown, and the known value fills the gap.
Two observations with different known `session` values or different known `price_aud`
values are different specials. Different deal wording never merges, even when semantically
equivalent.

When merging, fields with a known value are kept, provenance (`source_url`, `source_kind`,
`evidence`, `page_number`) comes from the higher-confidence observation, and offer
confidence is recomputed with the corroboration bonus.

### 7.2 Steak items and cut lexicon

Extract menu items with `name` (menu wording verbatim, trimmed), `cut`, `weight_g`,
`price_aud`, `source_url`, `source_kind`. `cut` is a **closed enum** filled by matching the
lexicon below (case-, hyphen- and space-insensitive). `name` always preserves the raw
wording, so `other` loses nothing. Merge duplicates preferring PDF > browser > static
HTML > OCR.

| `cut` | Australian name | Accepted aliases and variants |
|---|---|---|
| `scotch_fillet` | scotch fillet | scotch fillet, rib eye / ribeye / rib-eye, rib fillet, cube roll, delmonico (US), entrecôte / entrecote, côte de boeuf / cote de boeuf, tomahawk, bone-in ribeye |
| `eye_fillet` | eye fillet | eye fillet, tenderloin, beef tenderloin, filet mignon / fillet mignon, chateaubriand |
| `porterhouse` | porterhouse | porterhouse (with or without “steak”) |
| `t_bone` | T-bone | t-bone, t bone, tbone, bistecca alla fiorentina, bistecca |
| `rump` | rump | rump, rump steak |
| `sirloin` | sirloin | sirloin, new york strip, NY strip, strip loin / striploin, club steak, faux-filet, contre-filet |
| `other` | any other beef steak cut or steak dish | flank, skirt, hanger, onglet, bavette, tri-tip, flat iron, blade, chuck, picanha, rump cap, minute steak, cube steak, round, topside, silverside, steak of the day, surf & turf / surf 'n' turf |

- **`rib_eye` is retired:** rib eye is the same cut as scotch fillet in Australia and
  normalises to `scotch_fillet`; `name` preserves whichever wording the venue used.
- **Attributes never change the cut:** `beef`, `grass-fed`, `grain-fed`, `wagyu`, `angus`,
  `black angus`, `MSA`, `MBS 3/4/5+`, `dry-aged`, `aged`, `organic`, `pasture-fed`,
  `Tasmanian`, weights, and `250g`/`300 g` prefixes are ignored for `cut`; the weight is
  parsed separately (`g`/`gm`/`grams`, `kg` × 1000, `oz` × 28.35, rounded to nearest 5 g).
- **Species guard:** if `lamb`, `pork`, `veal`, `chicken`, `turkey`, `salmon`, `tuna`,
  `fish`, `venison`, `kangaroo`, `cauliflower` or `mushroom` modifies the cut inside the
  item name (`lamb rump`, `pork scotch fillet`, `pork ribeye`, `salmon steak`), it is not
  a beef steak — excluded from steak items and from the steak-night subject.
- **Bare ambiguous tokens are rejected:** `fillet` (fish fillet), `scotch` (whisky, scotch
  egg), `rib` (pork/beef ribs), `strip`, `rump` is accepted only when unqualified or
  steaked (species guard catches lamb rump).
- **Non-steak dish forms** exclude the item even when a cut or `steak` appears: sandwich,
  burger, wrap, roll, panini, toastie, slider, pie, sub, cheesesteak / cheese steak,
  kebab, skewer, satay, taco, burrito, salad, soup, pasta, pizza, rissole, meatball,
  sausage, banger, spring roll, dumpling, gyoza, yiros / gyro. Species guard and form
  exclusion apply to **steak-night subject detection too** (“Porterhouse burger night” is
  not a steak night; “Rump & chips night” is).

### 7.3 Opening hours

Overture has no opening-hours field, so hours come from the venue website only.

Extraction order:
1. schema.org JSON-LD `openingHoursSpecification`.
2. Microdata / visible “trading hours” tables (text patterns).
3. PDF text or image OCR of a hours block.

Normalisation:

```json
"opening_hours": {
  "source_url": "https://.../contact",
  "source_kind": "schema_org",              // schema_org | html_text | pdf | ocr
  "checked_at": "2026-12-21",
  "timezone": "Australia/Melbourne",
  "days": {
    "mon": [["11:30", "15:00"], ["17:00", "late"]],
    "sun": [["12:00", "21:00"]]
  },
  "notes": ["kitchen closes 21:00", "closed public holidays"],
  "special_hours": [
    {"from": "2026-12-24", "to": "2026-12-26", "status": "closed", "note": "Closed Christmas period"}
  ]
}
```

- `"late"` stays a literal token; never guessed.
- Multiple intervals per day are supported (lunch + dinner).
- `notes`: up to 5 lines adjacent to the hours block containing `kitchen`, `last orders`,
  `public holiday`, `closed`, `trading hours may vary`, `bookings`; ≤120 chars each;
  informational only, never computed from.
- `special_hours`: only when an explicit date or date range appears **and** the status can
  be classified (`closed | reduced | normal`). Otherwise the text goes to `notes`.
- `timezone` is an IANA zone derived from coordinates at build time (`timezonefinder`),
  not from state — Broken Hill is NSW/ACST, Lord Howe is +10:30, Eucla is +8:45.
- Never publish a computed open/closed flag; the client evaluates local time.
- Omit `opening_hours` entirely when nothing is found. Never guess.
- Expected coverage: 50–70%.

### 7.4 Links

- `website`: the venue home page, always present.
- `specials[].source_url` + `source_label` (+ `page_number` for PDFs): where the offer
  was found.
- `menu_urls[]`: ordered with the steak-bearing menu first; each with `label`,
  `has_steak`, `http_status`, `last_verified_at`.
- `pdf_menu_urls[]`: same treatment (same object shape).
- `booking_url`: detected from the venue's own site only — href or anchor text matching
  `book`, `reserve`, `reservation`, `opentable`, `nowbookit`, `sevenrooms`, `quandoo`,
  `thefork`. Falls back to `website`. Booking platforms are never scraped.
- Link health is re-checked on each crawl-tier visit; 404s are marked and dropped after
  two consecutive failures, but the venue record is retained.

**Labels.** Every published link carries a short human `label` (≤ 40 chars) so the app and
the review UI never show a raw URL. Deterministic derivation, first non-empty wins:

1. **Anchor text** captured when the link was discovered: trimmed, whitespace collapsed,
   arrows/symbols/emoji stripped. Generic anchors are rejected: `here`, `click here`,
   `read more`, `view`, `view more`, `more`, `learn more`, `see more`, `details`, `link`,
   `this`, `go`.
2. **Prettified filename or slug**: decode `%xx`, drop path, query and extension, replace
   `-`/`_` with spaces, collapse spaces, title-case if the source is all-lower or
   all-upper (e.g. `/assets/2026_dinner-menu_v2.pdf` → `2026 Dinner Menu V2`). Truncate on
   a word boundary.
3. **Kind default**: `Menu`, `Specials`, `Opening hours`, `Book a table`, `Home`.
4. **Hostname** without `www.` as the last resort.

- Labels are unique within each published array: duplicate labels get ` (2)`, ` (3)`, …
- `pdf_menu_urls` is separate from `menu_urls`, so a PDF "Menu" and an HTML "Menu" may
  share a label; the client distinguishes them by array.
- The label is stored in state with the link and recomputed only when the link is
  re-crawled; it is never free-form or invented.
- `source_label` follows the same rules; kind defaults are `Specials`, `Menu`, `Home`.

### 7.5 Favicon

The app can show a venue's own favicon as its logo; the backend supplies only the URL.

- **Discovery** (homepage `<head>`): every `<link>` whose `rel` is `icon`,
  `shortcut icon`, `apple-touch-icon` or `apple-touch-icon-precomposed`, capturing `href`,
  `type`, and `sizes`. Resolve relative and protocol-relative URLs (`//cdn...`) against the
  page's scheme; upgrade `http` to `https` when the page is https. Web-app-manifest icons
  are not fetched in v1.
- **Declared size:** parse `sizes` (`16x16`, `32x32 64x64`, `any`); a candidate's declared
  size is the largest `WxH` token in area. `any` or missing = unknown (0).
- **Ranking:** largest first (declared, else measured); ties prefer `apple-touch-icon`,
  then `icon`, then `shortcut icon`. Formats accepted for the app: `image/png`,
  `image/jpeg`, `image/webp`, `image/gif`, and `image/svg+xml` only if the app bundles
  Coil's SVG decoder. **ICO is skipped in v1** — Android's decoders/Coil cannot read
  `.ico` without a custom decoder; a site whose only icon is `/favicon.ico` gets
  `favicon_url: null` and the category icon.
- **Validation** on each tier visit: GET the ranked candidates in order with our normal UA
  into scratch (never stored); accept the first with `200`, image bytes (sniffed, not just
  content type), decodable format and body ≤ 100 KB. Measure real dimensions from the
  bytes (PNG IHDR, GIF header, JPEG SOF, WebP) — this settles `sizes="any"` and missing
  declarations. Store `favicon_url`, `favicon_size` and `favicon_checked_at` in state;
  null on 404, HTML, oversize or undecodable. Nothing is downloaded at build time.
- **Published:** `favicon_url` (nullable string). The client loads it remotely (Coil; no
  CORS needed for an image), caches by URL, and falls back to the category icon on any
  load error or missing value.
- **Why hotlink and not re-host:** re-hosting venue logos is unnecessary trademark copying,
  and 15–25k icons would blow the Pages 20,000-file limit; a favicon link is standard
  practice and the venue serves it itself. `image_url` stays reserved for a future photo.
- If the venue changes domain, the favicon URL is re-discovered on the next crawl like any
  other link.

Worked example — Keilor Hotel (`keilorhotel.com.au`, GoDaddy site): the head declares six
`rel="icon"` PNGs (16×16 … 64×64) and ten `apple-touch-icon` entries (57×57 … **180×180**,
`LogoKH.png`, protocol-relative `//img1.wsimg.com/...`). Ranking picks the 180×180 PNG,
resolved to `https://img1.wsimg.com/...`; declared size and measured size agree.

---

## 8. State model

### 8.1 Two independent axes

`evidence_status` (what we found):
`unknown | no_steak | steak_general | steak_night | blocked | error`

`publication_state` (what the app may see):
`draft | in_review | published | unpublished | excluded | closed`

Published records only ever carry `evidence_status ∈ {steak_night, steak_general}` and
`publication_state = published`. Everything else stays in state.

`steak_general` requires at least one valid beef `steak_item` extracted from a menu, menu
PDF or menu image (after species guard and non-steak-form exclusions) with no recurring
weekday steak special. A bare prose mention of “steak”, or only excluded forms (sandwich,
burger, etc.), does not qualify.

#### 8.1.1 `blocked` vs `error`

| | `blocked` | `error` |
|---|---|---|
| What happened | The site or its robots.txt refused us | We were allowed to fetch, but fetching or extraction failed |
| Causes | robots.txt disallow; HTTP 401/403; WAF/bot challenge (Cloudflare, Akamai); CAPTCHA interstitial | DNS failure, timeout, TLS error, connection reset, HTTP 5xx after retry, malformed HTML/PDF, OCR crash |
| Interpretation | Access policy — not a fault, never bypassed | Transient or broken source — our tools or their server |
| Backoff | 1 d → 7 d → 30 d, then park; a robots.txt change or review action wakes it | Same backoff; 3 failed attempts → park; `last_error` records the cause |

Both statuses are set **only when the venue could not be evaluated at all** (homepage
unfetchable, or every candidate failed). A single failing subpage never overrides evidence
already extracted and never turns a no-evidence result into `error`: if the failed page was
high-priority and uninspected, add `partial_block` to `quality_flags` and keep the venue in
its tier; otherwise ignore it. A re-check that is blocked/errored does not unpublish a live
venue by itself (§8.1.2).

#### 8.1.2 Publication state transitions

`publication_state` is recomputed by `derive` every run from evidence, decisions,
calibration and staleness; no other stage writes it. Decisions (`review/decisions.yaml`)
are applied before `derive`. The published set is exactly `publication_state = published`.

| From | To | Trigger |
|---|---|---|
| — | `draft` | New venue created by discovery (ULID assigned) |
| `draft` | `excluded` | Hard filter: brand / category / name / duplicate / closed, or decision `exclude` |
| `draft` | `in_review` | Gate requires a human; reason records a canonical review reason: `first_trial` (every would-be-visible venue during the trial), `low_confidence_offer`, `conflicting_evidence`, `crawl_truncated`, `possible_misgeocode`, `robots_blocked`, `multi_location_ambiguous`, `new_domain` (first sighting from a new domain), or `manual_check_requested` |
| `draft` | `published` | Auto gate passes: `steak_night`/`steak_general`, calibrated confidence ≥ threshold, no blocking flag |
| `in_review` | `published` | Decision `publish` or `manual_override` |
| `in_review` | `draft` | Decision `retry_with_browser` — re-crawled and re-evaluated |
| `in_review` | `excluded` | Decision `exclude`; or `ignore_until` (suppressed until date, then back to `draft`) |
| `published` | `unpublished` | Successful re-check no longer confirms the offer (`evidence_status` drops out of `{steak_night, steak_general}`); confidence falls below threshold; or the offer ages out (see below) |
| `unpublished` | `published` | Re-check reconfirms the evidence and the gate passes |
| `published`, `unpublished` | `excluded` | Decision `exclude` |
| any active state | `closed` | Vanished from Overture two consecutive runs, or explicit closed signal; removed from publication, kept 6–12 months, not re-crawled |
| `closed` | `draft` | Reappears in Overture, or decision override |
| `excluded` | `draft` / `in_review` | Decision removed or changed, `ignore_until` expiry, allow-list or `brands.yaml` change re-evaluates (§5.1.1) |

**Staleness.** A published offer must be re-verified within 4× its tier interval
(`last_verified_at`: T3 28 days, T4 120 days). Blocked/errored re-checks do not unpublish
immediately — they let the offer age; when stale, `derive` sets `unpublished` and adds
review reason `stale_evidence`. Rationale: a wrong “steak night Wednesday” is worse than a
missing one, and 4 intervals tolerates a month of blocks or a missed monthly cycle without
churn. The windows are a starting policy, revisited after the Melbourne trial; the app
should show `last_verified_at` for transparency.

### 8.2 Scheduling fields

`check_tier`, `next_check_at`, `last_checked_at`, `attempts`, `last_error`,
`exclusion_reason`, `content_hashes` (homepage, menu pages, hours page),
`crawl_result` (`found | complete | truncated | blocked | error`), `caps_hit` (list),
`pending_links` (`[{url, kind, score}]`, max 10, only when truncated), `crawl_stats`
(`{html, pdfs, ocr_pages, images, render_ms}`), `blocked_reason` (`robots | http_401 |
http_403 | waf_challenge | captcha | rate_limited`; null otherwise) and `http_status`.

### 8.3 Tiers

| Tier | Meaning | Re-check |
|---|---|---|
| T0 | Excluded (brand, category, name, duplicate, closed) | Never (unless a change signal or a review override) |
| T1 | Newly discovered, steak-plausible | Static pass once; no evidence → park 6–12 months |
| T2 | Static pass found steak/day signals | Escalate to browser/PDF/OCR now |
| T3 | Confirmed steak night | Weekly |
| T4 | Steak on menu, no recurring special | Monthly |
| T5 | No steak found | 6–12 months, or immediately on a change signal |
| Blocked/Error | Fetch refused or failed | Backoff 1 d → 7 d → 30 d, then park for review |

A `truncated` visit keeps its tier and retries next run from `pending_links` (§6.1.2); it
never drops to T5 on budget alone.

“Park” means `next_check_at = now + interval`; the record is kept, never deleted.
Change signals that wake a parked venue early: new/changed website URL, domain change,
sitemap change, or a changed content hash on the menu/hours page.

### 8.4 Venue identity

- Internal ID: **ULID** assigned on first sighting (`01J8Z6Q2M3N4P5R6S7T8V9W0XY`).
- `overture_id` is a mutable attribute; Overture GERS IDs churn on rematches.
- If a known venue's `overture_id` disappears, re-link by fingerprint
  (normalised name + suburb + postcode + ≤50 m).
- Vanished venues become `closed`, are dropped from publication, and are not re-crawled
  for 6–12 months (otherwise they are rediscovered and re-crawled every week).
- State keeps the `overture_id` history per venue.

### 8.5 Storage format

`state/venues/<STATE>.jsonl` — one JSON object per line, sorted by `id`, stable key order.
State is sharded by state/territory from day one. `_unknown.jsonl` holds the rare record whose
state cannot be resolved; empty shard files are not committed. Readers glob
`state/venues/*.jsonl`.

Why JSONL rather than SQLite: `git diff` shows which venues changed, git deltas line-based
files well, DuckDB reads the shard glob natively, and Python reads it trivially.
Sharding is part of the format, not a size-triggered migration: it keeps each file and diff
local to one state and leaves ample headroom under GitHub's file limits. Publication state is
never part of the shard key.
Each run also writes `state/runs/<date>.json` with the funnel, timings, error counts and
budget usage, which is the efficiency-tracking history.

The state shards and run records are committed weekly, which also satisfies GitHub's 60-day
activity rule.

Example state line:

```json
{"id":"01J8Z6Q2M3N4P5R6S7T8V9W0XY","overture_id":"abc123","fingerprint":"taylors-lakes-hotel|3038","name":"Taylors Lakes Hotel","category":"pub","lat":-37.7017638,"lon":144.7986194,"suburb":"Taylors Lakes","postcode":"3038","state":"VIC","website":"https://www.taylorslakeshotel.com.au/","evidence_status":"steak_night","publication_state":"published","check_tier":"T3","next_check_at":"2026-12-28","last_checked_at":"2026-12-21","attempts":1,"last_error":null,"exclusion_reason":null,"offer_confidence":0.86,"venue_confidence":0.93,"quality_flags":[],"content_hashes":{"homepage":"sha256:...","hours":"sha256:..."},"specials":[],"steak_items":[],"opening_hours":null,"first_seen_at":"2026-12-21"}
```

**Size and GitHub limits.** Compact JSON (no spaces) at national steady state: ~90k
candidate/tombstone records + 10–25k evaluated records ≈ **60–90 MB raw in total**, growing
slowly with history. GitHub rejects any file over **100 MiB** (hard, on push) and warns above
50 MiB; repositories are recommended to stay under **1 GB** (soft). Per-state shards keep
each file expected well below both file limits; the estimate is deliberately conservative
and gets replaced by measured numbers at the trial.

T0 exclusions are minimal tombstones and stay in the state shards. If they ever need a
separate stream, split them the same per-state way under `state/excluded/<STATE>.jsonl`.

**Why the committed state is not gzipped.** Git already zlib-compresses blobs and stores
deltas — the 60–90 MB of JSONL costs roughly **6–10 MB per version in the packfile** and much
less per weekly delta. Gzipping the file itself would gain nothing, turn diffs binary, and
break `git diff`, grep, GitHub review and direct DuckDB reads. Plaintext is the feature.

**Compressed published file.** `v1/venues.json` (only published venues, not state) is
~20–50 MB raw at 10–25k venues and compresses ~7–10× → **~3–6 MB gzipped**, hence the
`.json.gz` file. Only the gzipped file is stored on Pages (§11.1) — the 25 MiB per-file cap
counts on-disk bytes, and a ~3–6 MB gz sits far below it.

### 8.6 Cache layers

| Layer | Key | Invalidation |
|---|---|---|
| Overture extract | release + bbox hash | `--refresh-overture`, new release |
| HTTP | URL hash | `--refresh`, ETag/Last-Modified |
| Render | URL hash + renderer version | `--refresh-render` |
| PDF / image | content hash | content-addressed, immutable |
| Extraction | content hash + ruleset version | ruleset version bump |
| LLM | prompt hash + model | `--refresh-llm` |

**Local cache.** `.cache/` (gitignored), same relative layout locally and in CI so stages
behave identically in both.

**CI persistence.** Actions runners are ephemeral VMs: `$GITHUB_WORKSPACE` and `RUNNER_TEMP`
are destroyed when the job ends. Between runs only two things survive:

1. **Committed repo files** — `state/`, `review/`, `calibration/` (the durable product).
2. **`actions/cache` entries** — free for public repos, capped at **10 GB per repo** across
   all keys, immutable per key, and evicted after **7 days without access** (LRU if over
   cap). Weekly runs refresh them; a missed week or eviction just costs one re-download.
   - `overture-<release>-<bbox-hash>` — extracted Parquet (Melbourne trial: 11 MB). On a
     cache miss, DuckDB reads only the needed row groups/columns from Overture's public S3
     bucket over HTTP range requests (bbox pruning, not the whole global table), writes the
     extract, and saves the cache. Keyed by release, so a new monthly release misses once.
     Entries for superseded releases are deleted via the REST API to stay under 10 GB.
   - `asgs-ed<edition>-sal-poa` — trimmed SAL + POA polygons (compact GeoParquet). Changes
     once a year; restored every run with zero network.
   - Playwright's Chromium headless shell bundle (~150 MB) — same mechanism, optional.
   - Fallback if a cached artifact ever outgrows the cache cap: a GitHub Release asset
     (2 GiB per file, no 7-day eviction), not a repo commit.

Overture S3 and ABS downloads carry no charge (public buckets, no requester-pays); only
egress *from* GitHub-hosted runners would ever be billed and that is not charged on standard
runners. Everything else (HTTP crawl, render, PDFs, LLM) is regenerated or committed.

Reproducibility: `--as-of DATE` fixes the clock used for `next_check_at` and tier
decisions; `--release` pins Overture.

### 8.7 Public visibility of committed data

The repository is public because free unlimited Actions minutes require it. Everything
committed — `state/`, `review/` (queue, decisions, labels), `recall/`, `calibration/` — is
world-readable, indexed by GitHub search and routinely mirrored/archived by third parties.
A Google search for a venue name can surface it. Treat all committed files as published.

- State holds facts about public businesses (name, address, website, offers, prices,
  hours), short evidence quotes (≤200 chars) and operational notes. No raw pages, no
  personal data, no secrets; `.env` and tokens stay in Actions secrets only.
- Review notes and labels are public: write dry, business-only remarks.
- The strategy (recall list, labels, thresholds, run metrics) is public too. Accepted for
  v1 — the product is open by design and the underlying data is public anyway.
- If private state is ever wanted: keep this repo for code + workflow and push state to a
  separate private repo or R2 via the `store` adapter (deploy key/PAT in secrets); the
  public repo still gets a small weekly commit (e.g. `state/runs/<date>.json`) to keep
  cron alive. Not needed for v1.

---

## 9. Confidence

Two numbers, because there are two different uncertainties.

### 9.1 Offer confidence

Deterministic and auditable:

```
base  = pdf 0.82 | browser 0.78 | static_html 0.72 | image_ocr 0.55
+0.06 explicit weekday (or weekday range)
+0.05 price parsed to a number
+0.05 evidence quote verified verbatim against source text
+0.04 found on a menu/specials/events page (not the homepage)
+0.04 corroborated by a second page or source
+0.03 named steak cut present
−0.20 multi-location site and this location not positively confirmed
−0.10 conflicting price/day on the same site
clamp 0.30 … 0.95
```

`confidence_factors` is stored alongside so a score can be explained and re-derived.

**Published `confidence` mapping.** The single published `confidence` field is the
**offer confidence** — how likely the detected steak evidence is valid, not how likely the
venue exists or is mapped correctly. `venue_confidence` (§9.2) is internal and never
published. Until calibration exists, the published number is a ranking score only, not a
literal probability that the offer is valid; publication is human-gated.

**`steak_general` scoring.** A `steak_general` venue has no weekday offer, so the weekday
bonus does not apply. Its offer confidence uses the same deterministic formula and
calibration map as a special, with the weekday bonus removed and the named-cut/price/
verbatim-evidence/menu-page/corroboration bonuses and multi-location/conflicting penalties
applied to the extracted steak item evidence. The published `confidence` is then the
calibrated probability of that evidence being valid.

### 9.2 Venue confidence

Internal only; never published. Carries Overture's `confidence` plus `quality_flags`:
`address_reverse_geocoded`, `possible_misgeocode`, `no_phone`, `website_unreachable`,
`hours_missing`, `possible_duplicate`.

### 9.3 Calibration

Not calibrated yet — there is no labelled data. Procedure:

1. Review labels every offer: `valid`, or `invalid` with reason
   (`wrong_day | wrong_price | not_steak | sandwich | stale | not_recurring`), optionally
   with a correction. Appended to `review/labels.jsonl` (append-only).
2. At ~100–200 labels, bucket raw scores into deciles and compute observed precision.
3. Fit a monotonic mapping (isotonic regression / pool-adjacent-violators).
4. Commit `calibration/offer_confidence.v1.json`; the pipeline applies it at publish.
5. Hold out ~30% for validation; report Brier score and a reliability table in the run
   report.
6. Recalibrate quarterly or on drift.
7. Buckets with fewer than 20 labels are marked `provisional` and never presented as
   calibrated.

**What lives in `calibration/`.** Committed artifacts written only by `calibrate`, never
hand-edited or hand-created: currently just `offer_confidence.v1.json` — the fitted
monotonic map (breakpoints: raw score → calibrated probability), plus `schema_version`,
`generated_at`, `n_labels`, `holdout` metrics (Brier score, reliability table) and
`provisional` flags per bucket (<20 labels). `confidence.py` loads it at publish; if the
file is absent, raw scores stand and human review gates everything.

Until calibration exists, `confidence` is a ranking score only and publication is gated by
human review.

---

## 10. Review and recall

### 10.1 Review queue

Each run emits `review/queue.json`:

```json
{"venue_id":"...","name":"...","website":"...","reason":"robots_blocked",
 "evidence":["https://.../menu"],"created_at":"2026-12-21"}
```

Reason codes (canonical enum shared with the publication gate): `first_trial`,
`low_confidence_offer`, `conflicting_evidence`, `robots_blocked`, `ocr_failed`,
`pdf_unreadable`, `multi_location_ambiguous`, `possible_misgeocode`, `crawl_truncated`,
`stale_evidence`, `new_domain`, `manual_check_requested`. `manual_check_requested` is set
only when a decision explicitly requests a human check.

### 10.2 Decisions

`review/decisions.yaml`, applied before any other stage:

```yaml
- id: "01J8..."
  action: publish            # publish | exclude | retry_with_browser | manual_override | ignore_until
  note: "Confirmed Thursday T-bone via phone"
- id: "01J9..."
  action: manual_override
  specials:
    - days: ["wed"]
      deal: "Steak night"
      price_aud: 25
      source_url: "https://..."
- id: "01JA..."
  action: ignore_until
  until: "2027-06-01"
```

`manual_override` may also set `website` and `phone` (e.g. fixing a stale or blocked
website found in review). `force_include` is deferred to post-v1: v1 venues must originate
in Overture.

This is the only venue-specific data in the system — the generalised successor to the
prototype's `special_venues` config.

### 10.3 Recall set

`recall/expected.yaml`:

```yaml
- name: Taylors Lakes Hotel
  suburb: Taylors Lakes
  postcode: "3038"
  website: https://www.taylorslakeshotel.com.au/
```

Each run emits `recall/report.json` with, per expected venue, either a matched internal ID
or a reason: `not_in_overture`, `excluded_by_category`, `excluded_by_brand`, `no_website`,
`address_unresolved`, `crawl_no_evidence`, `crawl_truncated`, `blocked`.

Matching is deterministic in order: normalised website host → normalised name + postcode
→ name + suburb. The report records `matched_by`. A matched venue that was excluded
reports its exclusion reason (brand, category, etc.) before any crawl reason.

### 10.4 Review UI

No app. `publish` renders a read-only `review/index.html` into the Pages deploy, listing the
queue with venue name, website link, evidence links, and copyable IDs. Triage happens on a
phone or laptop; decisions are edited in git.

### 10.5 Publication gate

- **First Melbourne trial:** 100% human approval of every venue that would become visible.
- **After the trial:** auto-publish venues whose calibrated offer confidence meets the
  threshold where observed precision reaches ≥95% on the labelled set (§17.3); buckets with
  fewer than 20 labels are provisional and stay in review; if no bucket reaches 95%, all
  venues stay review-gated. Queue low-confidence, conflicting, and `new_domain` cases.
- **Ongoing:** a random audit sample (20 venues per run) to keep measuring precision.

---

## 11. Published data contract

### 11.1 Files

```
/                                (Cloudflare Pages root)
  manifest.json                       tiny, uncompressed, fresh (max-age 300)
  v1/venues.json.gz                   stable alias, current snapshot (max-age 300)
  v1/venues-<generated_at>.json.gz    immutable versioned snapshot (1 year)
  v1/states/<STATE>.json.gz           per-state shards, current (generated day one, unused in v1 app)
  review/index.html
  licenses/CDLA-Permissive-2.0.txt
  licenses/ATTRIBUTION.md
```

**Gzip only.** No uncompressed copy of venue data is stored on Pages: the app is the only
consumer, and Pages' 25 MiB per-file cap counts stored (on-disk) bytes, which the
uncompressed file would exceed at the upper end of the 10–25k range. The app fetches
`manifest.json`, compares `generated_at`/`sha256`, downloads `v1/venues.json.gz`, verifies
the SHA-256 over the gz bytes, then decompresses locally (`GZIPInputStream`) and parses
streaming into Room.
`bytes` and `sha256` in the manifest always describe the gz file. Cloudflare still
compresses `manifest.json` and `review/index.html` in transit as usual.

Shards are generated but the v1 app uses the national file. Adding grid tiles later does
not break clients.

### 11.2 Manifest

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-21T00:00:00Z",
  "overture_release": "2026-12-16.0",
  "bounds": [-43.7, 112.9, -10.6, 153.6],
  "counts": {"venues": 0, "steak_night": 0, "steak_general": 0},
  "files": [
    {"path": "v1/venues.json.gz", "encoding": "gzip", "bytes": 0, "uncompressed_bytes": 0, "sha256": "...", "venues": 0}
  ],
  "shards": [],
  "gazetteer": null,
  "attribution": ["Overture Maps Foundation, CDLA-Permissive-2.0"]
}
```

### 11.3 Venue record

```json
{
  "id": "01J8Z6Q2M3N4P5R6S7T8V9W0XY",
  "name": "Taylors Lakes Hotel",
  "category": "pub",
  "lat": -37.7017638,
  "lon": 144.7986194,
  "address": "7 Melton Highway, Taylors Lakes VIC 3038",
  "suburb": "Taylors Lakes",
  "postcode": "3038",
  "state": "VIC",
  "tz": "Australia/Melbourne",
  "website": "https://www.taylorslakeshotel.com.au/",
  "phone": "+61 3 9217 9500",
  "booking_url": null,
  "image_url": null,
  "favicon_url": "https://www.taylorslakeshotel.com.au/apple-touch-icon.png",
  "evidence_status": "steak_night",
  "confidence": 0.86,
  "open_days": ["mon", "tue", "wed", "thu", "fri", "sat"],
  "opening_hours": {
    "source_url": "https://www.taylorslakeshotel.com.au/contact",
    "source_label": "Contact & hours",
    "source_kind": "schema_org",
    "checked_at": "2026-12-21",
    "timezone": "Australia/Melbourne",
    "days": {"mon": [["11:30", "late"]]},
    "notes": ["kitchen closes 21:00"],
    "special_hours": []
  },
  "specials": [
    {
      "days": ["thu"],
      "session": "dinner",
      "members_only": false,
      "price_text": "$35",
      "price_aud": 35.0,
      "deal": "T-bone steak night",
      "source_url": "https://.../menu.pdf",
      "source_label": "Dinner menu",
      "page_number": 2,
      "source_kind": "pdf",
      "evidence": "Thursday T-Bone $35",
      "last_verified_at": "2026-12-21"
    }
  ],
  "steak_items": [
    {"name": "250g Scotch fillet", "cut": "scotch_fillet", "weight_g": 250, "price_aud": 49.0, "source_url": "https://.../menu", "source_kind": "static_html"}
  ],
  "menu_urls": [
    {"url": "https://.../menu", "label": "Dinner menu", "has_steak": true, "http_status": 200, "last_verified_at": "2026-12-21"}
  ],
  "pdf_menu_urls": [
    {"url": "https://.../menu.pdf", "label": "Dinner menu (PDF)", "has_steak": true, "http_status": 200, "last_verified_at": "2026-12-21"}
  ],
  "first_seen_at": "2026-12-21",
  "last_checked_at": "2026-12-21"
}
```

Deliberately absent from published records: crawl stats, tier, retry counts, exclusion
reasons, audit notes. Those live in state.

`evidence` is capped at 200 characters. `page_number` only applies to PDFs.
`specials[].days` uses canonical lowercase tokens (§7.1.1). Every link object carries a
`label` or `source_label` (§7.4), ≤ 40 characters.

Published `steak_items[]` include `source_url` and `source_kind`; their timestamp is
inherited from the venue's `last_checked_at`. `confidence` is the calibrated offer
confidence (§9.1); `venue_confidence` stays internal. `open_days` is derived only from
regular `opening_hours.days` (never `special_hours`); when `opening_hours` is absent or
unknown, `open_days` is `[]`, meaning unknown — never "closed all week". Clients apply the
tri-state open rule.

### 11.4 Client query semantics

The app stores venues locally and answers:

| Query | Implementation |
|---|---|
| Near me | distance on `lat`/`lon` |
| Suburb | case-insensitive match on `suburb`; if duplicates across states, show a state picker using `state` |
| Postcode | match on `postcode` (nationally unambiguous by allocation range) |
| Day filter | `specials[].days` contains the selected day |
| “Has specials” toggle | `evidence_status = steak_night` |
| Open now | tri-state: `open | closed | unknown`, computed from `opening_hours.days` in `tz`; unknown venues are included by default |
| Fit map to results | build bounds from result `lat`/`lon`; no server support needed |
| Clustering | client-side (app concern; backend stores only `lat`/`lon`) |
| Directions | `geo:lat,lon` intent |
| Initial camera | `manifest.bounds` |
| Snapshot sync | GET `manifest.json` (`If-None-Match`); if `sha256` changed, GET `v1/venues.json.gz`, verify SHA-256, gunzip, parse streaming into Room |

`open_days` is precomputed so weekday filtering does not require parsing intervals.
`"late"` closes at 23:59 local. `special_hours` with `status: closed` covering today
overrides regular hours for display.

---

## 12. CLI

```
python -m steakscout discover  --bbox S,W,N,E | --state VIC | --metro melbourne
                               [--release 2026-12-16.0] [--refresh-overture]
                               [--brands-report] [--explain-exclusions]
python -m steakscout plan      [--tier T1,T2] [--max-venues N]
python -m steakscout crawl     [--max-venues N] [--max-browser-minutes M] [--max-bytes B]
                               [--refresh] [--refresh-render] [--offline]
python -m steakscout extract   [--ruleset-version V]
python -m steakscout derive    [--as-of YYYY-MM-DD]
python -m steakscout publish   --out dist/ [--store local|pages]
python -m steakscout report
python -m steakscout calibrate
python -m steakscout overture-bbox --bbox S,W,N,E
```

`crawl` is the only network stage besides `discover`. `extract`, `derive` and `publish` are
pure functions over cached inputs, so UI/schema iteration is instant.

`--offline` makes every network call fail fast, used by tests and by iteration runs.

---

## 13. Gazetteer (deferred to v1.1)

Not shipped in v1. Because every venue is reverse-geocoded at build time, `suburb`,
`postcode` and `state` are populated on the venue records, so suburb and postcode search
work without a gazetteer.

v1.1 adds, if needed for autocomplete and duplicate-suburb disambiguation:

- `v1/gazetteer/suburbs.json` — ASGS Edition 4 SAL: 15,377 entries, `name`, `state`,
  `postcode(s)`, centroid, bbox. ~1.5–2 MB raw / ~350–500 KB gzipped.
- `v1/gazetteer/postcodes.json` — 2,645 POAs: postcode, centroid, suburbs. ~500–700 KB raw
  / ~100–150 KB gzipped.
- Licence: CC BY 4.0. Attribution: “© Commonwealth of Australia (ABS) 2026, ASGS Edition 4,
  CC BY 4.0. Modified: reduced to lookup fields.”
- Australia Post postcode data is **not** used (its licence prohibits derivative works).

The manifest already carries a `gazetteer` slot so clients can detect its arrival.

---

## 14. CI and hosting

### 14.1 Workflow

Single scheduled workflow, weekly (e.g. `17 3 * * 1` UTC):

```yaml
name: weekly
on:
  schedule: [{cron: "17 3 * * 1"}]
  workflow_dispatch:
permissions:
  contents: write
concurrency: {group: weekly, cancel-in-progress: false}
jobs:
  collect:
    runs-on: ubuntu-latest
    timeout-minutes: 350
    steps:
      - checkout
      - restore caches (overture-<release>-<bbox>, asgs-ed<edition>, playwright)
      - install python + playwright chromium headless shell (--only-shell) + tesseract
      - geo build (trimmed ASGS polygons; downloads ABS only on cache miss)
      - discover → plan → crawl → extract → derive
      - save caches (no-op when key already exists)
      - commit state/ + review/ + calibration/ (with [skip ci])
      - build dist/ → upload-pages-artifact
      - deploy-pages (separate job with pages: write, id-token: write)
```

- Public repository ⇒ standard runners are free and unlimited. Limits that do exist are
  **per job** (6 h), **per repository** (10 GB cache; 60-day cron inactivity), or
  **per account** (20 concurrent jobs, shared across the account's repos). Nothing is
  gained by a separate account: the 6 h job cap applies to every account and a second
  account only adds concurrency we do not need.
- The weekly state commit keeps scheduled workflows alive past 60 days.
- The 6 h ceiling is not a concern in v1: the Melbourne trial is well under an hour.
  If AU-wide volume later exceeds one 6-hour job, shard by state using a matrix
  (up to 256 jobs, 20 concurrent) and merge state before publishing. Each shard is its
  own job with its own 6 h budget; incremental content-hash caching keeps weekly volume
  bounded (only venues due under §6 tiers are crawled).
- **Commit reconciliation:** the workflow runs `git pull --rebase` before committing and
  retries the push up to 3 times. The pipeline never rewrites human-edited inputs
  (`review/decisions.yaml`, `recall/expected.yaml`, `brands.yaml`, `review/labels.jsonl`);
  it only writes state, queue, reports, calibration and published artifacts. If a conflict
  persists, the job fails loudly rather than force-pushing.

### 14.2 Cloudflare Pages

- Direct upload of `dist/` (`wrangler pages deploy dist --project-name steakscout-data`).
- Free `*.pages.dev` subdomain; no custom domain required.
- 500 deployments/month, 20,000 files, 25 MiB per file — far above our needs.
- `dist/_headers`:

```
/manifest.json
  Cache-Control: public, max-age=300
  Access-Control-Allow-Origin: *
/v1/venues.json.gz
  Cache-Control: public, max-age=300
  Access-Control-Allow-Origin: *
/v1/venues-*.json.gz
  Cache-Control: public, max-age=31536000, immutable
  Access-Control-Allow-Origin: *
/v1/states/*
  Cache-Control: public, max-age=300
  Access-Control-Allow-Origin: *
/review/*
  Cache-Control: public, max-age=60
```

Versioned timestamped files are immutable; `manifest.json`, the `v1/venues.json.gz` alias
and the state shards are short-lived (5 min) so a new release is picked up quickly. Clients
send `If-None-Match` against `manifest.json` for a cheap weekly check and only download
`v1/venues.json.gz` when `sha256` changes. (The previous blanket `/v1/* immutable` rule
would have cached the stable alias for a year.)

### 14.3 Secrets

`CLOUDFLARE_API_TOKEN` (Pages deploy), `CLOUDFLARE_ACCOUNT_ID`, optional
`CLOUDFLARE_AI_TOKEN` (LLM triage). None are required for local runs.

### 14.4 Migration to R2

Publish is a small adapter interface (`put(path, bytes, headers)`), with a Pages
implementation (directory + `_headers`) and an R2 implementation (S3 `PutObject` with
object metadata plus a Cache Rule). Not a one-line config change, but isolated to one
module.

---

## 15. Free-tier budget

| Resource | Free allowance | Expected use |
|---|---|---|
| GitHub Actions (public repo) | unlimited standard minutes | ~1–5 h/week |
| Actions job timeout | 6 h | must shard if exceeded |
| Actions cache | 10 GB/repo, 7-day idle eviction | Overture extract + ASGS + Playwright Chromium headless shell, < 1 GB |
| Cloudflare Pages | unlimited static requests | a few hundred/week at trial scale |
| Cloudflare Pages files | 20,000 × 25 MiB | ~10 files, gz only (~3–6 MB national file) |
| Workers AI | 10,000 neurons/day | a few hundred triage calls/week |
| R2 (if adopted) | 10 GB, 10M reads, free egress | < 100 MB |
| Repository size | ~1 GB recommended | state JSONL ~60–90 MB at national steady state + small weekly deltas |

Assumed dataset scale (to be measured on the first trial): 90k AU food/drink candidates,
10–25k published venues, ~20–50 MB raw / ~3–6 MB gzipped national file (budget headroom:
< 10 MB gz).

---

## 16. Testing and validation

- `pytest`; no network in tests (`--offline`).
- Primary test seam: the CLI stage boundary + workspace files. Tests invoke
  `python -m steakscout <stage>` with `--offline` against a temp workspace seeded with
  recorded fixtures, and assert only on artifacts (state shards, run records, review queue,
  recall report, published manifest/data/headers).
- Secondary seam: deterministic pure rule functions (brand normalisation, weekday/range
  parsing, cut/species/form extraction, special identity/merge, confidence scoring, tier
  scheduling, point-in-polygon geo join) are tested directly with unit and property
  (Hypothesis) tests.
- Recorded fixtures: representative HTML, PDFs, OCR text, Overture rows, robots responses.
- Golden-file tests for extraction and for the published schema.
- Property tests for dedupe, identity re-linking, and tier scheduling.
- Schema validation (Pydantic) on every published artifact.
- Calibration tests: reliability table regenerates deterministically from labels.
- `report` prints the funnel every run: discovered → excluded (by reason) → plausible →
  crawled (static/browser) → evidence found → published, plus timings and budget usage.

---

## 17. Acceptance criteria — first Melbourne trial

1. Narrow bbox (`-37.82,144.75,-37.65,144.99`) covering the CBD and Keilor/Taylors Lakes.
2. 100% of venues that would be published are human-reviewed before publication.
3. ≥95% of published `steak_night` venues correct on review.
4. Zero steak-sandwich/burger false positives in the published set.
5. Recall set of ~30 known venues: every miss explained by the recall report.
6. Full run completes inside one 6-hour GitHub Actions job.
7. Published artifacts validate against the schema; `manifest.json` hashes match files.
8. App can answer: near me, suburb, postcode, day filter, “has specials”, open now
   (tri-state), and fit the map to results.
9. The real venue count for Melbourne metro is measured and reported (replacing the
   8–15k national estimate with data).

---

## 18. Repo layout

```
steakscout-data/
  SPEC.md
  README.md                     what this is, quick start, links to the runbook
  docs/
    RUNBOOK.md                  weekly review, calibration, recall, common flows (§18.1)
  pyproject.toml
  steakscout/
    __main__.py  cli.py
    config.py                   bbox presets, releases, caps, tier cadence
    overture.py                 discovery query + extract cache
    taxonomy.py                 Overture → app category mapping
    brands.py                   brand normalisation, matching, exclusion reporting
    brands.yaml                 curated deny/allow aliases (versioned, §5.1.1)
    geo.py                      reverse geocoding, tz lookup, bbox utils
    identity.py                 ULID, fingerprinting, re-linking, dedupe
    plan.py                     crawl queue from tiers + budget
    crawl.py                    robots, httpx, link scoring, static extraction
    render.py                   Playwright escalation
    assets.py                   PDF/image discovery, download, OCR
    menu.py                     deterministic steak/offer/item extraction
    hours.py                    schema.org + text + OCR hours extraction
    llm.py                      Workers AI triage (optional)
    confidence.py               scoring + calibration application
    derive.py                   statuses, publication state, open_days
    publish.py                  artifacts, manifest, _headers, review HTML
    store.py                    local dir / Cloudflare Pages adapter
    state.py                    JSONL read/write, migrations
    models.py                   Pydantic models
  state/
    venues/<STATE>.jsonl        state shards; _unknown.jsonl when unresolved (§8.5)
    runs/2026-12-21.json
  review/
    queue.json
    decisions.yaml
    labels.jsonl
  recall/
    expected.yaml
    report.json
  calibration/
    offer_confidence.v1.json
  tests/
  .github/workflows/weekly.yml
```

### 18.1 Operating docs (written with the code)

`README.md` — what it is, 5-line architecture, quick start (local run commands), where the
app gets data, pointer to the runbook.

`docs/RUNBOOK.md` — task-oriented; every flow states goal → file to edit → snippet →
command → how to verify:

1. **Weekly check** — what the bot committed, how to open `review/index.html`, how to read
   `state/runs/<date>.json`.
2. **Review a queued venue** — open website/evidence, choose `publish` / `exclude` /
   `retry_with_browser` / `manual_override` / `ignore_until`; edit
   `review/decisions.yaml`; verify locally with `derive` + `publish --out dist/`; commit.
3. **Take a published venue down now** — `exclude` + `ignore_until` decision, local
   `derive` → `publish`, or `workflow_dispatch` for an immediate run.
4. **A venue I expected is missing** — add to `recall/expected.yaml`, run, read
   `recall/report.json` reason; fix (brand allow, category, or a review decision) or accept.
5. **Label an offer for calibration** — label line format (`valid`, or `invalid` + reason),
   appending to `review/labels.jsonl`; quarterly `calibrate`, inspect holdout report,
   commit `calibration/offer_confidence.v1.json`.
6. **Change a brand rule** — edit `brands.yaml`, bump version, verify with
   `discover --brands-report` / `--explain-exclusions`.
7. **What never to hand-edit** — `state/` is rewritten by the pipeline; only `decisions`,
   `recall`, `brands.yaml`, `labels.jsonl` are human-edited inputs.

---

## 19. Carried over from the prototype (as rules, not code)

- Exclude steak sandwiches/burgers/wraps/rolls/paninis/toasties/sliders/pies, checking
  context before and after the match.
- Reject other-location paths on multi-location sites; strip other-location page sections.
- Treat S3-style robots `403 AccessDenied`/`NoSuchKey` as robots-unavailable, not blocked.
- Never let a dated steak offer absorb a following different dated non-steak deal.
- Merge specials using the identity rule in §7.1.2, preferring higher confidence for
  provenance and recomputing confidence; merge steak items preferring PDF > browser >
  static HTML > OCR.
- Prefer a PDF-verified offer over an imperfect carousel OCR.
- Include sports-bar/bistro pages and PDFs in link scoring.
- Do not add venue-specific logic outside `review/decisions.yaml` and `recall/expected.yaml`.

---

## 20. Risks

| Risk | Mitigation |
|---|---|
| Overture duplicates/junk | confidence floor, dedupe rules, review queue |
| GERS ID churn | internal ULID + fingerprint re-linking |
| Overture keeps only 2 releases | cached extract pinned by release |
| Sites block the crawler | robots compliance, backoff, `blocked` queue, capped retries |
| Stale hours cause wrong “open now” | tri-state, disclaimer, provenance, never compute server-side |
| Overture address sparsity | build-time reverse geocoding |
| AU-wide crawl exceeds 6 h/job | state-driven incremental runs, then matrix sharding by state |
| GitHub 60-day cron disable | weekly state commit |
| Actions acceptable-use | project-related weekly job only, bounded and polite |
| Cloudflare Pages 100% static | no Functions, no Workers in v1 |
| LLM drift/cost | optional, cached, capped, never authoritative |

---

## 21. Open items (post-v1)

- Gazetteer v1.1 (autocomplete, duplicate-suburb disambiguation).
- Force-include for venues not present in Overture (v1 requires venues to originate from Overture).
- Venue photos (`image_url` reserved; favicons are in v1, §7.5).
- Booking integration beyond detected on-site links.
- User reports (“this venue closed / wrong hours”) via a single Worker endpoint.
- Grid-tile sharding if the national file grows beyond a comfortable mobile download
  (resolved for the Pages size cap: data is published gzipped only, §11.1).
