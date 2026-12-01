# Web access for the agent: what actually works, keylessly

**Date:** 2026-12-01
**Status:** research only. Nothing implemented; no dependency chosen.
**Method:** every "works" below is a `curl` I ran from the dev box on
2026-12-01, anonymous, no API keys, UA `miniagent/0.1 (...)` unless noted.
Status codes, byte counts and latencies are as measured. Anything marked
*reported* came from a doc or blog and was **not** verified.

> **Read this first.** All of it is IP-dependent. The same DuckDuckGo request
> that got a `202` challenge from a datacenter-ish address often succeeds from a
> home connection. "Blocked here" means "blocked from this box", not "blocked".

---

## 1. The four jobs, and the decision

Four things get conflated as "web access". They need different machinery:

| Job | Example | Answer shape | Machinery |
|---|---|---|---|
| **Lookup** | weather, holidays, FX, barcode, book | a number or a short structured record | one HTTP GET to a public API |
| **Search** | "what's the ANT stock price", "who won" | a list of links, sometimes a card | scrape or keyed API |
| **Read** | "summarise this article" | text | fetch + extract, or a browser |
| **Act** | fill the utility portal form | a side effect | real browser, only here |

Decision, in order: **can a database already answer this?** → lookup. **Is it a
list of sources?** → search. **Do I need the page contents?** → read. **Only if
the page needs JS *and* I must click something** → browser.

The browser is the last resort, not the first, for three reasons: it costs
~300 MB Chromium + 300–500 MB RAM, it is the only option with no stdlib path,
and every anti-bot system on the internet is aimed at it.

---

## 2. Direct search scraping

### 2.1 Brave front-end — works

```bash
curl -sS -A "miniagent/0.1" \
  "https://search.brave.com/search?q=zstd+compression"
```

`200`, 273 KB, 19 `data-type="web"` result blocks, ~0.6 s. Four back-to-back
requests all `200`, all 20 results. An honest non-Chrome UA got byte-identical
treatment (19 results) — **no UA spoofing needed**, which is the reason to
prefer this over other scrapes.

Parse on the stable bits, not the hashed Svelte classes:

- blocks: `data-type="web"`
- title anchor inside each: first `<a href="http...">`
- `class="title search-snippet-title line-clamp-1 svelte-14r20fy"` — the
  `svelte-*` suffix changes on every front-end build. Never match on it.

**Policy:** `search.brave.com/robots.txt` says `Disallow: /search`,
`/images`, `/news`, `/api`. They sell an API for exactly this. Works today; no
guarantee, no date on when it stops. Treat it as a swappable backend, and if it
ever becomes load-bearing, the paid API is a URL + one header.

### 2.2 DuckDuckGo — blocked

| Endpoint | Result |
|---|---|
| `html.duckduckgo.com/html/?q=...` | `202`, 15,076 bytes, **0 results** (challenge) |
| `lite.duckduckgo.com/lite/?q=...` | `202`, 15,076 bytes, same page |

Both return the same challenge document. Plain HTTP is dead here; the browser
path (2.4 / 3) is the only way in.

### 2.3 Others

| Endpoint | Result |
|---|---|
| `mojeek.com/search?q=...` | `200` but `<title>Captcha</title>` — blocked |
| `bing.com/search?q=...` | `200`, 129 KB, real results (`b_algo`, `<h2>`) — works, different markup |
| `search.yahoo.com` | not tested |
| Google CSE | closed to new customers, sunset 2027-01-01 (*reported*) |

Bing is the natural second parser: also keyless, also answers, structurally
different (`<li class="b_algo">` → `<h2><a href>`), so one small function each.

### 2.4 Google — needs JavaScript, always

```bash
curl "https://www.google.com/search?q=weather+in+seattle&num=10"
```

`200`, 94,306 bytes, title `Google Search`, **0** `href="/url?q="` links, 2
`<noscript>` markers. It is a "turn on JavaScript" shell. There is no HTML-only
path to Google results; if Google is the requirement, a browser is mandatory.

---

## 3. Search through a fetch proxy (r.jina.ai) — the surprise winner

`https://r.jina.ai/<url>` fetches the target **with a real browser from Jina's
IPs** and returns clean markdown. It is a fetch proxy, not just a text
extractor, which is why it gets past blocks that stop this box.

Verified:

```bash
curl "https://r.jina.ai/duckduckgo.com/?q=ANT+stock+price"
```

`200`, 6,811 bytes, **0.19 s**, `text/plain`. Returned DDG's finance answer card
*plus* 11 organic results as markdown:

```
1.   110.76 USD +4.31(4.05%)  ... Mkt Cap 1.41 T
     15 minutes delayed  Source: Refinitiv
2.   finance.yahoo.com  Find the latest Anthropic, PBC Class A Common Stock (ANT) ...
4.   cnbc.com  Anthropic, PBC (ANT:NASDAQ) real-time stock quotes ...
```

So one keyless call yields search results **and** the answer card **and**, when
pointed at an article, its text. That covers the entire tier-2 wish from the
original design without a browser.

### Caveats, all found in that same test

- **It does not defeat everything.** `stockanalysis.com` came back as 475 bytes
  of Cloudflare "Performing security verification" through Jina too.
- **Strip the chrome.** Of 92 lines, the useful part was lines ~15–45; the rest
  is nav, footer, "Share Feedback". Feed `max_output` the middle, not the whole.
- **Privacy.** Every query and URL goes through a third party. For a household
  assistant whose prompt has privacy boundaries, that deserves an explicit rule:
  read-only public URLs, never anything with credentials in the path or query.
- **Rate limits not measured.** Anonymous use is throttled per IP; a key is
  offered at volume. Measure before depending on it, and cache aggressively.
- **Drop funnel params.** The URL I was given carried `origin=funnel_home_google
  &ia=web&t=h_` — an AI-search funnel tag, not needed. `?q=...` is enough.

---

## 4. A hosted keyless search API (Keirolabs `/search/lite`)

```bash
curl -X POST https://api.keirolabs.cloud/api/v2/search/lite \
  -H "Content-Type: application/json" \
  -d '{"query":"zstd compression","count":5}'
```

`200` with real results (Wikipedia, Meta's GitHub), 1.4–3.7 s, three rapid calls
fine. No key, no signup.

Caveat: their docs say *every* endpoint wants `Authorization: Bearer <key>`, so
the keyless form is the one behind the search box on their marketing site —
undocumented for programmatic use, throttled per caller, and removable without
notice. Best-effort fallback, not a foundation. Keyed lite is $0.03–0.10 per
1,000 calls, 2,000 free credits, no card.

---

## 5. Self-hosted SearXNG

Not installed or tested. Behaviour is from the docs plus one probe.

**What it is: an aggregator, not an index.** It has no crawler. It queries the
upstream engines' *public front-ends* (Brave, Bing, Google, DDG-lite,
Wikipedia, Qwant, Yahoo, Mojeek…) server-side, parses the HTML, merges and
ranks. That is why no key is needed: it is reading the pages a person would
read, through its `searx/engines/*.py` scrapers.

Consequences:

- **260 engines, 81 on by default** (documented). You choose the set.
- **JSON is off by default.** `format=json` returns `403` until `settings.yml`
  has it:

  ```yaml
  search:
    formats:
      - html
      - json
  ```

- **Public instances are useless to scripts.** About 70 are listed on
  searx.space; a published test of 71 sent one `format=json` request each from
  one IP and got **zero** JSON — mostly `429` (*reported*). My own probe of
  `searx.be` returned `200` with an HTML page instead of JSON.
- **Engine breaks are absorbed.** A `429` pauses that engine for an hour, a
  CAPTCHA for a day; the other engines still answer, and the response carries
  `unresponsive_engines`.
- **It does not add durability.** Its Brave engine scrapes the same page as
  2.1, with the same markup dependency. What self-hosting buys is *breadth and
  graceful degradation* — "slightly worse results" instead of "search is
  broken". Not immunity.

Runs as one container beside Ollama; the agent just does `http.client` to
`http://<lan>:8080/search?q=...&format=json`, so the no-dependency property
survives. Skip the `google` engine (highest block rate, and it is what gets an
instance flagged); start with `bing`, `brave`, `wikipedia`.

---

## 6. The browser tier

Google needs JS (2.4), so a browser *does* work in principle: render, read the
DOM, take the answer box. The barriers are not code:

- **Fingerprint:** `navigator.webdriver`, `HeadlessChrome` UA, missing
  plugins/permissions. Detected trivially; stealth patches are a treadmill.
- **IP reputation:** decides everything. Home/residential with a persistent
  profile (`launch_persistent_context`, so cookies and the consent cookie
  stick) usually works for a while. Datacenter → `/sorry/index` within a few
  queries. Bursts trigger it either way.

**Cost:** ~300 MB Chromium, 300–500 MB RAM per context, 1–3 s cold start (so
one warm context, never one launch per query), `--no-sandbox` in containers, a
supervisor for hung processes, and a Playwright dependency in a project whose
pitch is ~1,000 dependency-free lines.

**Where it is genuinely required:** tier 3 — no API, JS-rendered, behind *your
own* login, with clicks and a submit (utility portal, school portal, airline
seat map, Recreation.gov-style booking). There is no alternative and no policy
problem, because it is your account doing what a person would do. Build it
then, for the two or three sites you actually know you need.

Logins belong in a profile directory under `.miniagent/` (already gitignored),
never in the repo.

---

## 7. Keyless data APIs — the verified catalogue

Tested 2026-12-01, no keys, UA with a contact string. "How to use" is the URL
exactly as called.

### Weather & sky

| Service | What | Verified |
|---|---|---|
| Open-Meteo forecast | current, hourly, daily | `200` — Seattle `49.6 °F`, `weather_code 3` |
| Open-Meteo **air quality** | US AQI, pollen (EU) | `200` — AQI `31` |
| Open-Meteo **geocoding** | city → lat/lon | `200` — Seattle → 47.606, −122.332 |
| NWS `api.weather.gov` | official US forecasts **and alerts** | `200` — WA active alerts, 6.9 KB |
| `api.sunrise-sunset.org` | sunrise/sunset/solar noon | `200` |

```bash
curl "https://api.open-meteo.com/v1/forecast?latitude=47.6062&longitude=-122.3321&current=temperature_2m,weather_code&temperature_unit=fahrenheit"
curl -A "miniagent/0.1 (you@example.com)" "https://api.weather.gov/alerts/active?area=WA"
```

Open-Meteo is worldwide and numeric; NWS has the *official warning text* a
household actually cares about (heat advisory, windstorm). **NWS requires a
User-Agent with contact info** and will throttle anonymous traffic. Pair them:
numbers from Open-Meteo, alerts from NWS.

### Places

| Service | What | Verified |
|---|---|---|
| **Photon** (`photon.komoot.io`) | OSM geocoding, fuzzy | `200` — "Pike Place Market" → OSM way |
| Zippopotam.us | postal code → city/state/latlon | `200` — 98101 |
| Nominatim | OSM standard | **`403` "Access denied"** |

Nominatim is the one everyone recommends and the one that refuses a server: it
wants an identifying UA, ≤1 req/s, and a residential IP. Photon serves the same
OSM data without the front door bouncer. Use Photon.

### Money

| Service | What | Verified |
|---|---|---|
| **Frankfurter** (`api.frankfurter.dev`) | ECB reference rates | `200` — USD→EUR 0.91684, GBP 0.76596 |
| CoinGecko simple price | crypto spot | `200` — `{"bitcoin":{"usd":60285}}` |
| Stooq `/q/l/` | equity quotes | **`404`** — endpoint gone |
| Yahoo `query1.finance.yahoo.com` | equity quotes | **`429`** from this IP |
| Stock quotes generally | — | **no keyless survivor** |

```bash
curl "https://api.frankfurter.dev/v1/latest?base=USD&symbols=EUR,GBP"
curl "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd"
```

Frankfurter is **daily ECB**, not intraday — fine for "how much is that in
dollars", useless for trading. CoinGecko is ~10–30 calls/min anonymous: cache
it, never call per question. Note the old `frankfurter.app` host `301`s; use
`.dev`.

### Time, books, words, facts

| Service | What | Verified |
|---|---|---|
| **Nager.Date** | public holidays by country/year | `200` — US 2026 |
| Wikipedia REST | one-paragraph summary | `200` — `/page/summary/Zstandard` |
| Open Library | book search/metadata | `200` — 48,288 hits for "dune" |
| dictionaryapi.dev | definitions, phonetics | `200` |
| World Bank API | country/macro stats | `200` |

```bash
curl "https://date.nager.at/api/v3/PublicHolidays/2026/US"
curl "https://en.wikipedia.org/api/rest_v1/page/summary/Zstandard"
```

These are the cheapest wins: each replaces a search-and-read cycle with one
call and a deterministic answer.

### Reading pages

| Service | What | Verified |
|---|---|---|
| **`r.jina.ai/<url>`** | URL → clean markdown, real browser | `200` — `Title: Example Domain …` |
| `stockanalysis.com` via Jina | — | **blocked**: Cloudflare interstitial |

### Transport, food, misc

| Service | What | Verified |
|---|---|---|
| **OpenSky** `/states/all` | live aircraft positions | `200` — `DAL1412`, −122.2983, 47.4371 |
| Open Food Facts | barcode → product + Nutri-Score | `200` — `Nutella`, grade `e` |
| TheMealDB | recipes, free test key `1` | `200` |
| MyMemory | translation, keyless | `200` — "good morning" → "buenos días" |
| USGS earthquakes | significant, last 7 days | `200` |
| TheSportsDB | sports data | **`403`** — old free key `3` disabled |
| data.gov CKAN | US open data | **`404`** — path moved |

**OpenSky is not flight status.** It gives positions, callsigns and altitudes.
Gates, delays and arrival times need a key (AeroDataBox, AviationStack).
Positions are free; status is not.

---

## 8. The worked example that reset my assumptions

I had told the user "anthropic stock price" was unanswerable — Anthropic is
private, no ticker. **Wrong.** One request proved it:

- DDG card: `110.76 USD +4.31 (4.05%)`, 15-min delayed, Refinitiv, mkt cap 1.41T
- CNBC header: `Anthropic, PBC  ANT:NASDAQ  110.59  −0.17 (−0.15%)`
- 52-week high `115.10` (11/19/26), low `73.85` (11/25/26) — a recent listing

Two lessons, both now rules:

1. **The model's memory is not a knowledge base.** `ANT` exists, IPO'd in 2026,
   and the fix cost one HTTP call. Anything with a number in it should come
   from a tool, not from the weights.
2. **A scraped price is not a price.** The CNBC page disagreed with *itself* —
   header `110.59 −0.17`, peers table `110.76 +4.31`, opposite signs, no
   timestamps on the rows. Any quote the agent emits carries `source` and
   `as of`, and anything with money attached goes to a keyed API.

---

## 9. What to build (recommended, not built)

Five tools, all stdlib `http.client`, all fitting the existing
`config/tools.json` + `tools.py` pattern:

| Tool | Backends, in order | Notes |
|---|---|---|
| `weather` | Open-Meteo → NWS alerts | one call returns numbers + official warnings |
| `read_url` | r.jina.ai | strip chrome; refuse credential-bearing URLs |
| `web_search` | DDG-via-Jina → Brave direct → Bing direct → Keirolabs lite | normalise all to `title/url/snippet` |
| `lookup` | Wikipedia / Photon / Open Library / dictionary (enum) | geocode + facts |
| `fx` | Frankfurter → CoinGecko | daily rates; state the date |
| `holidays` | Nager.Date | |

Rules that matter more than the list:

- **One interface, many backends.** Fragility is unavoidable; a *silent
  downgrade* is survivable where an *outage* is not. When Brave starts
  challenging, that is a config value, not a rewrite.
- **"Parsed 0 results" is a failure, not an answer.** Never let a changed
  selector become "I found nothing".
- **Cache in `.miniagent/`.** Every one of these is a quota, and a chat agent
  asks the same question twice.
- **Don't expose twenty tools.** Schemas ride in every request; five tools with
  enums beat twenty with prose. `/context` will show the cost.
- **Endpoints and keys in `config/web.json`**, gitignored — same pattern as
  `config/system_prompt.md`.

---

## 10. Not verified / open

- SearXNG: never installed. Container config, engine selection and real-world
  parse success all unmeasured.
- Jina and Keirolabs rate limits: unmeasured. Assume low; measure before
  relying.
- Yahoo, Brave API and the keyed quote vendors (Finnhub, Twelve Data, Alpha
  Vantage): free tiers read from docs, not exercised.
- Playwright/headless Google: no browser in the dev environment, so "probably
  works from a home IP" is inference from how the blocks work, not a
  measurement.
- Every result above is one IP, one day, one UA.
