# Morsel roadmap

## Features

### 1. Trends tab with adaptive maintenance calories
- **Trends:** weekly average calories vs goal, average macros, and days on target. `db.daily_totals` and
  `db.daily_water` already give per-day numbers. This is mostly a new tab in `web/app.js` (the tab bar is in
  `index.html`), using the same SVG chart style as `chartSvg`.
- **Maintenance calories:** estimate what you actually burn from intake and the weight trend: average intake
  minus the change in trend weight × ~7,700 kcal/kg, over 2–4 weeks. Only show it with enough data (for example
  14+ logged days and 4+ weigh-ins). Show it in Trends ("your real maintenance is about 2,350 kcal") and offer
  to set goals from it. The calculation belongs on the server next to `db.weight_change`.

### 2. Custom foods and recipes
- **Saving a food:** "my protein shake" saved as a set of ingredients (or as label numbers per serving) under a
  name of your own.
- **Using it:** the AI's `search` text gets checked against your custom foods before USDA and Open Food Facts.
  The remembered-match system in `foods.py` (`pref_keys`, `remember`) is the place to hook in.
- **Unknown barcodes:** a barcode neither database knows can open a "save this product" form (name plus the
  label's calories and macros per serving), stored under `pref|barcode|<code>`.

### 3. Reminders
- **What:** web push for "haven't logged lunch" and water nudges. It works for iPhone home-screen apps on
  iOS 16.4+.
- **Needs:**
  - VAPID keys
  - the `pywebpush` package
  - a subscriptions table
  - a `push` handler in `sw.js`
  - a background task that checks each person's log at their meal times
  - a settings section to turn reminders on and off

### 4. Export and import
- **Export:** CSV of entries, water and weight in Settings.
- **Import:** MyFitnessPal and Cronometer exports. Map their columns to entries, with `source: "import"`.

### 5. Photo logging (optional, opt-in)
- **What:** with a vision model (for example `qwen2.5-vl`), read a nutrition label or describe a plate.
- **Notes:** heavy on CPU-only machines, so it should only show when the configured model supports images.

## Polish

- **Amounts in more than grams:** a unit picker in the draft sheet (g, oz, servings) for every food, not just
  scanned ones. Use Open Food Facts' `serving_quantity` and USDA's `foodPortions`. Scanned foods already have a
  servings box: `servingsOf` and `serving_g` in `app.js`.
- **Logging while offline:** messages and water taps that fail with "Can't reach your Morsel server" get kept in
  `localStorage` and sent when the connection is back. Background Sync isn't on iOS, so retry on `online` and
  `visibilitychange`.
- **Instant feedback:**
  - update water, deletes and one-tap re-logs on screen before the server answers, rolling back on an error
  - show a placeholder layout instead of "Loading…" on the Weight and Settings tabs
- **Pinned favourites:** let people pin foods to the "log again" row (`renderRecents`), which shows only recent
  foods today.
- **VoiceOver run-through on a phone:** the accessibility pass below was checked in a desktop browser. Go through
  logging, editing an entry and scanning with VoiceOver on an iPhone, listening for unclear labels.

## Smaller speed items

- **Database calls in async routes:** `handle_message` and the barcode route call the database on the event
  loop. Each call is now about a millisecond, so this only matters with many people at once. If it does, wrap
  the calls in `run_in_threadpool`.
- **Hedged generic lookups:** for non-branded foods, start the Open Food Facts search if USDA hasn't answered
  within about 2 s, instead of waiting for USDA to fail (up to the 15 s timeout).
- **Lifespan events:** move `@app.on_event("startup"/"shutdown")` to FastAPI's lifespan handler. They're
  deprecated and warn in the test run.

## Done

- **Barcode scanner:**
  - EAN/UPC lookup through Open Food Facts, then USDA
  - starts at the label's serving size, with a servings box in the draft sheet
  - remembers your usual amount
  - camera, photo and typed-number input
- **Faster start-up:** the first screen's data comes inside the page, and versioned files are kept for good by
  the browser and service worker.
- **Shared connections:** to USDA, Open Food Facts and the AI.
- **Server speed:**
  - parallel branded and generic lookups
  - kept database connections with `synchronous=NORMAL`
  - AI reply cap and JSON schema
  - gzip compression
  - food cache cleanup
- **Themes:** Matcha, Oat, Lavender and Apricot, each light, dark or Auto, with matching app icons.
- **Accessibility pass:**
  - WCAG AA text contrast on every screen in all eight theme and mode combinations (`tests/test_themes.py`
    checks the palettes)
  - 44 px tap targets
  - the sheet and scanner lock the page behind them, close with Escape, and hand focus back
  - linked form labels, visible focus in text boxes, toasts announced to screen readers
