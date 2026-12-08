<p align="center">
  <img src="docs/icon.png" width="128" height="128" alt="Morsel app icon">
</p>

<h1 align="center">Morsel</h1>

<p align="center">
  <b>A self-hosted food, water and weight tracker you just talk to.</b><br>
  Say what you ate. Morsel works out the foods and portions, looks up real nutrition data and logs it.
</p>

<p align="center">
  <img alt="Self-hosted" src="https://img.shields.io/badge/self--hosted-yes-4a8a52">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white">
  <img alt="Docker Compose" src="https://img.shields.io/badge/docker-compose-2496ED?logo=docker&logoColor=white">
  <img alt="Runs a local LLM" src="https://img.shields.io/badge/AI-local%20LLM-b6f36a">
  <a href="LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-blue"></a>
</p>

<p align="center">
  <a href="#features">Features</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#install-on-your-phone">Install on your phone</a> ·
  <a href="#integrations">Integrations</a> ·
  <a href="#api">API</a> ·
  <a href="#faq">FAQ</a>
</p>

<p align="center">
  <img src="docs/hero.png" alt="Morsel, a super simple calorie counter: the Today screen showing calories left, macros and meals, with a floating message box and tab bar" width="100%">
</p>

---

> *"two scrambled eggs and toast with butter for breakfast"*
>
> ✓ Logged breakfast: Scrambled eggs, Toast, Butter · 412 kcal

Morsel is a calorie and macro tracker without the forms. You type or say what you ate the way you'd text a
friend, and a small AI model running on **your own machine** turns it into food entries. The nutrition numbers
come from real databases (USDA FoodData Central and Open Food Facts), never from the AI's imagination.

Everything runs on hardware you control: the app, the database, the language model and speech recognition. No
account, no subscription and no data leaving your server except anonymous food-database lookups.

## Features

- 🗣️ **Talk or type.** A chat-style app: speak into the mic or type, and watch Morsel read, look up and confirm.
- 🔎 **Real nutrition data.** Generic foods come from USDA FoodData Central and branded foods from Open Food Facts.
  When nothing matches, Morsel uses an AI estimate and labels it clearly.
- ✏️ **Fix things by talking.** "Make that 3 eggs", "move it to dinner" and "remove the butter" edit what you
  just logged.
- 🧠 **Learns your foods.** When you correct a match, Morsel remembers it for next time.
- ⚡ **One-tap re-logging.** Your recent foods sit above the message box. Tap one to log it again.
- ↩️ **Undo and swipe to delete.** Every log has an Undo button, and you can swipe an entry away.
- 💧 **Water tracking.** Say "16 oz of water" or tap +8 / +16 / +24 oz, and watch a daily water goal fill up,
  in fl oz or ml.
- ⚖️ **Weight tracking.** Log weigh-ins by voice, see a 7-day trend line, and sync from Apple Health.
- 📱 **Installable app.** A home-screen web app (PWA) that opens instantly, with a frosted-glass design, plus a choice of light or
  dark app icon.
- 🔒 **Private by default.** Speech is transcribed locally with Whisper, and the AI runs locally through Ollama.
- 🧩 **Works with your phone.** A Siri / Action button shortcut, a home-screen and lock-screen widget, and an
  Apple Health sync.

### Things you can say

| You say | Morsel does |
|---|---|
| "2 eggs and a slice of sourdough with butter for breakfast" | Logs 3 items to breakfast |
| "yesterday I had a chipotle burrito bowl" | Logs it to yesterday |
| "log 240 calories for lunch" | Logs exactly 240 kcal, with no lookup |
| "protein bar, 210 calories" | Looks up the food but uses your calorie number |
| "drank a 24 oz bottle of water" / "2 glasses of water" | Logs water toward your daily goal |
| "turkey sandwich and a glass of water" | Logs the sandwich and the water |
| "weighed 182.4 this morning" | Logs your weight |
| "same lunch as yesterday" | Copies yesterday's lunch |
| "make that 3 eggs" / "move it to dinner" / "remove the butter" | Fixes what you just logged |
| "how much protein do I have left?" | Answers from your data |

## How it works

```
 "chipotle bowl and a diet coke"
          │
          ▼
   Local LLM (Ollama) ────── splits it into foods and estimates the amounts
          │
          ▼
   USDA FoodData Central (generic foods)
   Open Food Facts (branded foods) ────── real nutrition per 100 g
          │
          ▼
   Confirm card in the app ────── or straight to your log from Siri
```

The model only decides *what* you ate and *how much*. Calories and macros always come from the databases
unless nothing matches, and then the entry is marked as an **AI estimate**.

**Stack:** Python · FastAPI · SQLite · Ollama (any OpenAI-compatible endpoint) · faster-whisper · a vanilla-JS
PWA with no build step.

## Quick start

### Docker Compose (recommended)

You need a machine with [Docker](https://docs.docker.com/get-docker/) and about 4 GB of free disk space. A
CPU-only mini PC is enough.

```bash
git clone https://github.com/wyatts97/Morsel.git
cd Morsel
cp .env.example .env
```

Open `.env` and set at least `APP_TOKEN` to a long random string:

```bash
openssl rand -base64 32
```

Then start everything:

```bash
docker compose up -d --build
```

The first start downloads the AI model (~2 GB) and the speech model (~150 MB), so give it a few minutes. Follow
progress with `docker compose logs -f`. When `curl http://localhost:8787/api/ping` returns `{"ok":true}`, open
<http://localhost:8787> and paste your `APP_TOKEN`.

| Command | What it does |
|---|---|
| `docker compose logs -f morsel` | Follow Morsel's log |
| `git pull && docker compose up -d --build` | Update to the latest version |
| `docker compose restart morsel` | Apply changes to `.env` |
| `docker compose down` | Stop everything (your data is kept) |

### Without Docker

You need Python 3.11+ and [Ollama](https://ollama.com) with a model pulled (`ollama pull qwen2.5:3b`).
Set `OLLAMA_KEEP_ALIVE=-1` for Ollama so the model stays loaded; otherwise the first message after 5 idle minutes
waits for it to reload.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env          # then edit it
.venv/bin/python -m server
```

On Windows, use `.venv\Scripts\pip` and `.venv\Scripts\python` instead.

> [!TIP]
> Want to look around before setting up a model? Set `LLM_BASE_URL=mock` in `.env` to run the app with a simple
> rule-based stand-in for the AI.

## Configuration

All settings live in `.env`. See [`.env.example`](.env.example) for the full list.

| Variable | Default | Description |
|---|---|---|
| `APP_TOKEN` | *(required)* | Shared secret for the app, widget and shortcuts. At least 20 characters. |
| `TIMEZONE` | the server's | Your timezone, e.g. `America/New_York`, so "today" ends at your midnight. |
| `LLM_MODEL` | `qwen2.5:3b` | The model to use. `qwen2.5:7b` is more accurate if you have a GPU. |
| `USDA_API_KEY` | `DEMO_KEY` | Free key from [fdc.nal.usda.gov](https://fdc.nal.usda.gov/api-key-signup). `DEMO_KEY` allows only a few dozen lookups an hour. |
| `WHISPER_MODEL` | `base.en` | Speech model: `base.en` (fast), `small.en` (more accurate) or `off`. |
| `WHISPER_BEAM_SIZE` | `1` | `1` is fastest; `5` is slightly more accurate and about twice as slow on CPU. |
| `LLM_BASE_URL` | Ollama | Any OpenAI-compatible endpoint, or `mock`. |
| `LLM_API_KEY` | *(empty)* | For hosted APIs that need a key. |
| `LLM_EXTRA_BODY` | *(empty)* | Extra JSON for the model request, e.g. `{"think": false}` for Qwen3. |
| `HOST` / `PORT` | `127.0.0.1` / `8787` | Where the server listens when run without Docker. |
| `MORSEL_PORT` | `8787` | Host port that Docker Compose publishes. |

Food lookups are cached for 30 days, so a free USDA key goes a long way.

### Using a different AI

`LLM_BASE_URL` accepts any OpenAI-compatible API: Ollama, LM Studio (`http://localhost:1234/v1`), the llama.cpp
server, vLLM, or a hosted provider (with `LLM_API_KEY`). With Docker, set `LLM_BASE_URL_DOCKER` instead to skip
the bundled Ollama and point Morsel at another server.

## Install on your phone

The microphone and app install both need **HTTPS**. Put Morsel behind any reverse proxy or tunnel that gives you
an `https://` address, such as [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/),
[Tailscale Serve](https://tailscale.com/kb/1312/serve), [Caddy](https://caddyserver.com) or nginx. Morsel listens
on `127.0.0.1:8787`, so only the proxy on the same machine can reach it.

**iPhone / iPad:** open your Morsel address in **Safari**, tap **Share › Add to Home Screen**, then open it and
paste your `APP_TOKEN`.

**Android:** open your Morsel address in **Chrome** and choose **Install app** from the ⋮ menu.

> [!IMPORTANT]
> If your Morsel address is reachable from the internet, `APP_TOKEN` is the only thing protecting your data. Use
> a generated token of at least 20 characters and don't reuse it anywhere else. The server refuses to start
> with a shorter one.

To change the app icon, pick **Forest** or **Dark** in **Settings › App icon**, then remove Morsel from your home
screen and add it again. Your data is stored on the server, so nothing is lost.

<details>
<summary><b>Example: Cloudflare Tunnel</b></summary>

If your tunnel uses a `config.yml`, add an ingress rule above the catch-all:

```yaml
ingress:
  - hostname: morsel.example.com
    service: http://localhost:8787
  - service: http_status:404
```

Then route DNS to it and restart the tunnel:

```bash
cloudflared tunnel route dns <tunnel-name> morsel.example.com
```

If the tunnel is managed in the dashboard (Zero Trust › Networks › Tunnels), add a **Public Hostname** pointing
to `http://localhost:8787`. If `cloudflared` runs in Docker, connect it to Morsel's network
(`docker network connect morsel_default <cloudflared-container>`) and use `http://morsel:8787` instead.

A few Cloudflare features can get in the way:

- **Bot Fight Mode** may challenge the Shortcuts app and Scriptable, which aren't browsers. If the shortcut or
  widget gets an HTML page back, add a WAF rule that skips bot checks for your Morsel hostname.
- **Cloudflare Access** works as an extra layer. The shortcut and widget then need a service token, sent as the
  `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers (the widget has an `EXTRA_HEADERS` setting).

</details>

## Integrations

### Voice

Tap the mic and talk; Morsel stops listening when you pause. Audio is transcribed by Whisper **on your server**
and never sent to a third party. Food opens a confirm card and the total is read aloud. Weights and questions
are answered right away. Turn spoken replies off in **Settings**.

### Siri and the Action button (iOS Shortcuts)

Create a shortcut named **Log Food** in the Shortcuts app:

1. **Dictate Text** (Stop Listening: *After Pause*)
2. **Get Contents of URL**: `POST https://morsel.example.com/api/message`, header
   `Authorization: Bearer <APP_TOKEN>`, JSON body `text` = *Dictated Text*, `commit` = **true**
3. **Get Dictionary Value**: `reply` from *Contents of URL*
4. **Show Notification** (or **Speak Text**) with the value

Say **"Hey Siri, Log Food"** or assign the shortcut to the Action button. Entries logged this way skip the
confirm card; fix anything later in the app.

### Home-screen widget

A [Scriptable](https://scriptable.app) widget shows calories left, macros, water and your weight trend on the home
screen and lock screen.

1. Install Scriptable and create a new script from [`widget/morsel-widget.js`](widget/morsel-widget.js).
2. Set `SERVER` and `TOKEN` at the top, and run it once to check.
3. Add a Scriptable widget (small, medium or lock screen) and choose your script.

Tapping it runs the **Log Food** shortcut. Set `TAP = "open"` to open the app instead.

### Apple Health (weight and steps)

Native-only data like smart-scale weight and steps can be sent with a daily Shortcuts automation
(**Automation › Time of Day › Run Immediately**):

1. **Find Health Samples**: *Weight*, latest first, limit 1 → **Get Details**: *Value*
2. **Find Health Samples**: *Steps* where Start Date is today → **Calculate Statistics**: *Sum*
3. **Get Contents of URL**: `POST /api/health` with JSON `weight` and `steps` (and `weight_unit` = `lb` or `kg`
   if Health uses a different unit from the app)

## API

Every endpoint except `/api/ping` needs `Authorization: Bearer <APP_TOKEN>`. Interactive docs are served at
`/api/docs`.

| Endpoint | Purpose |
|---|---|
| `POST /api/message` | Send a message. `commit: false` returns a draft to confirm. |
| `POST /api/message/stream` | The same, streamed as server-sent events with progress updates |
| `POST /api/entries` | Save a confirmed draft |
| `PATCH` / `DELETE /api/entries/{id}` | Edit or remove a food entry |
| `GET /api/day?date=YYYY-MM-DD` | A day's entries and totals |
| `GET /api/recent` | Recently logged foods |
| `GET /api/summary` | Compact data for widgets |
| `POST /api/water` · `DELETE /api/water/{id}` | Log water (`ml`, or `amount` + `unit`: oz, ml, l, cup, glass, bottle) or remove it |
| `POST /api/weight` · `GET /api/weights` | Weigh-ins |
| `POST /api/health` | Health sync (weight and steps) |
| `GET` / `PUT /api/settings` | Goals (calories, macros, water, weight), units and app icon |
| `GET /api/search?q=` | Search both food databases |
| `POST /api/transcribe` | Speech to text |

## Data and backups

Everything is stored in one SQLite file: `data/morsel.db` when run directly, or in the `morsel_morsel-data`
volume with Docker. To back up the Docker volume:

```bash
docker run --rm -v morsel_morsel-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/morsel-backup.tgz -C /data .
```

## FAQ

<details>
<summary><b>How fast is it on a CPU-only machine?</b></summary>

With `qwen2.5:3b` on a modern mini PC, a typical message takes a few seconds. Simple ones like "log 240
calories" skip the AI entirely, and foods you've corrected before are remembered, so repeat meals are quicker.
Keep the model loaded (`OLLAMA_KEEP_ALIVE=-1`, already set by Docker Compose) to avoid slow first replies.
</details>

<details>
<summary><b>It picked the wrong food. What now?</b></summary>

Tap the item on the confirm card to choose another match or change the amount. Morsel remembers your choice for
next time.
</details>

<details>
<summary><b>The mic button is missing.</b></summary>

Browsers only allow the microphone over HTTPS. Open Morsel through your `https://` address, and check that
`WHISPER_MODEL` isn't `off`. On iPhone, home-screen apps may ask for microphone permission again after a
restart; that's iOS behaviour.
</details>

<details>
<summary><b>Do I need a Mac or an Apple developer account?</b></summary>

No. Morsel is a web app, and the iPhone extras use the free Shortcuts and Scriptable apps.
</details>

## Contributing

Issues and pull requests are welcome. For larger changes, please open an issue first to talk through the idea.

To work on Morsel locally without a model, run the server with `LLM_BASE_URL=mock`. The web app is plain HTML,
CSS and JavaScript in [`web/`](web) with no build step: edit and reload.

## License

Morsel is free software, licensed under the [GNU Affero General Public License v3.0](LICENSE).

You're welcome to use, study, change and share it. If you distribute a modified version, or run one as a service
that other people use over a network, you must make your source code available under the same license and keep
the original copyright and license notices.

Copyright © 2026 wyatts97

## Acknowledgements

- Nutrition data from [USDA FoodData Central](https://fdc.nal.usda.gov) and [Open Food Facts](https://world.openfoodfacts.org)
  (available under the Open Database License).
- Local models through [Ollama](https://ollama.com) and speech recognition through
  [faster-whisper](https://github.com/SYSTRAN/faster-whisper).
