# Morsel

A self-hosted food and weight tracker you just talk to. Say *"two scrambled eggs and toast with butter"* and it
works out what you ate, looks up the nutrition in real food databases, and logs it.

- **Server** (Python, runs on your PC): the API, a SQLite database and a small local AI model through Ollama.
- **Web app** (PWA): add it to your iPhone home screen from Safari. Tap the mic and talk; it replies out loud.
- **Widget**: a [Scriptable](https://scriptable.app) script for the home screen and lock screen.
- **Siri / Action button**: an Apple Shortcut that logs food by voice without opening anything.

You don't need a Mac or an Apple developer account.

## How it works

```
"chipotle bowl and a diet coke"
        │
        ▼
  local AI (Ollama) ── splits it into foods + estimates grams eaten
        │
        ▼
  USDA FoodData Central (generic foods) / Open Food Facts (brands)
        │                     ── real nutrition per 100 g
        ▼
  confirm card in the app (or straight to the log from Siri)
```

The AI never supplies the nutrition numbers itself. It only decides *what* the foods are and *how much* you had,
and the numbers come from the databases. If nothing matches, it falls back to the AI's own estimate and labels
it **AI estimate** so you know.

Things you can say:

| You say | It does |
|---|---|
| "2 eggs and a slice of sourdough with butter for breakfast" | logs 3 items to breakfast |
| "yesterday I had a chipotle burrito bowl" | logs it to yesterday |
| "log 240 calories for lunch" | logs exactly 240 kcal, no lookup |
| "protein bar, 210 calories" | looks up the food, but uses your calorie number |
| "weighed 182.4 this morning" | logs your weight |
| "same lunch as yesterday" | copies yesterday's lunch |
| "make that 3 eggs" / "move it to dinner" / "remove the butter" | fixes what you just logged |
| "how much protein do I have left?" | answers from your data |

---

## 1. Set up the server (Docker Compose, recommended)

This runs Morsel and Ollama together, restarts them after a reboot, and downloads the AI model for you.
On a Linux home server with Docker:

```bash
git clone https://github.com/wyatts97/Morsel.git morsel && cd morsel
cp .env.example .env
nano .env
```

In `.env`, set at least:
- `APP_TOKEN`: a long random string, minimum 20 characters. Generate one with `openssl rand -base64 32`.
- `USDA_API_KEY`: get a free key at <https://fdc.nal.usda.gov/api-key-signup>. The default `DEMO_KEY` allows
  only a few dozen lookups an hour. Lookups are cached for 30 days.
- `TIMEZONE`: e.g. `America/New_York`, so "today" ends at your midnight.
- `LLM_MODEL`: `qwen2.5:3b` suits a CPU-only mini PC. With a GPU, `qwen2.5:7b` is more accurate.

Then start it:

```bash
docker compose up -d --build
```

The first start downloads the AI model (~2 GB) and the speech model (~150 MB), so give it a few minutes.
Watch progress with `docker compose logs -f`. When it's ready, `curl http://localhost:8787/api/ping` returns
`{"ok":true}`.

Useful commands:

| Command | What it does |
|---|---|
| `docker compose logs -f morsel` | Follow Morsel's log |
| `git pull && docker compose up -d --build` | Update to a newer version |
| `docker compose restart morsel` | Restart after editing `.env` |
| `docker compose down` | Stop everything (your data is kept) |

**Your data** lives in the Docker volume `morsel_morsel-data`. Back it up with:

```bash
docker run --rm -v morsel_morsel-data:/data -v "$PWD":/backup alpine tar czf /backup/morsel-backup.tgz -C /data .
```

If you already started Ollama on its own with `docker run --name ollama ...`, remove that container with
`docker rm -f ollama` so you don't run two copies. Compose reuses its `ollama` volume, so the model isn't
downloaded again.

### Without Docker

You need Python 3.11+ and [Ollama](https://ollama.com) (`ollama pull qwen2.5:3b`). Set the environment variable
`OLLAMA_KEEP_ALIVE=-1` for Ollama so it keeps the model loaded; otherwise it unloads after 5 idle minutes and the
next message waits while it reloads. Then, in this folder:

| | Linux | Windows (PowerShell) |
|---|---|---|
| Create the environment | `python3 -m venv .venv` | `python -m venv .venv` |
| Install | `.venv/bin/pip install -r requirements.txt` | `.venv\Scripts\pip install -r requirements.txt` |
| Configure | `cp .env.example .env`, then edit it | `copy .env.example .env`, then edit it |
| Run | `.venv/bin/python -m server` | `.venv\Scripts\python -m server` |

Open <http://localhost:8787>. To try the app without a model, set `LLM_BASE_URL=mock` in `.env`.

## 2. Reach it from your phone (Cloudflare Tunnel)

Point a hostname on your existing `cloudflared` tunnel at the server. Cloudflare provides the HTTPS, which the
web app needs for the microphone.

**If your tunnel uses a `config.yml`**, add an ingress rule above the catch-all:

```yaml
ingress:
  - hostname: morsel.yourdomain.com
    service: http://localhost:8787
  # ...your other hostnames...
  - service: http_status:404
```

Then create the DNS record and restart the tunnel:

```powershell
cloudflared tunnel route dns <your-tunnel-name> morsel.yourdomain.com
```

**If your tunnel is managed in the Cloudflare dashboard** (Zero Trust → Networks → Tunnels), add a
**Public Hostname**: `morsel.yourdomain.com` → Service `HTTP`, URL `localhost:8787`.

Morsel only listens on `127.0.0.1:8787` (the compose file publishes it that way), so cloudflared on the same
machine can reach it but nothing else on your network can. Use `https://morsel.yourdomain.com` everywhere below.

If cloudflared itself runs in a Docker container, `localhost` inside it is the container, not the server. Attach
it to Morsel's network (`docker network connect morsel_default <cloudflared-container>`) and use
`http://morsel:8787` as the service URL instead.

**Security.** The hostname is on the public internet, so everything depends on `APP_TOKEN`. The server
refuses to start unless the token is at least 20 characters. Use a generated one and don't reuse it elsewhere.

**Cloudflare settings that can get in the way:**
- **Bot Fight Mode / Super Bot Fight Mode** can challenge requests from Shortcuts and Scriptable, because they
  aren't browsers. If the shortcut gets back an HTML page instead of a reply, add a WAF custom rule that skips
  bot checks for `morsel.yourdomain.com`, or turn the feature off.
- **Cloudflare Access** in front of the hostname is optional extra protection. If you add it, the app signs in
  through your browser as usual. The shortcut and widget need a **service token**: add the
  `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers to the shortcut's Get Contents of URL action and
  put them in `EXTRA_HEADERS` in the widget script. Use an Access policy with the **Service Auth** action for
  that token.
- Caching is already handled: the server marks API responses `no-store` and app files `no-cache`, so the edge
  never serves you stale data or an old version of the app.

## 3. Install the app on your iPhone

1. Open `https://morsel.yourdomain.com` in **Safari**.
2. Tap **Share → Add to Home Screen**.
3. Open it from the home screen and paste your `APP_TOKEN` when it asks.

### Talking to it

Tap the **mic** and say what you ate. It stops listening on its own when you pause (or tap the mic again).
Your recording is transcribed by Whisper **on your PC**; audio never goes to a third party. Then:

- **Food**: the confirm card opens and it says the total out loud. Tap **Log it**.
- **Weight or questions**: it answers out loud and logs weights right away.

The first time, iOS asks for microphone permission. Home-screen apps sometimes ask again after a restart; that's
iOS behaviour, not a bug. To turn off spoken replies, go to **Settings → Read replies aloud**.

Speech-to-text uses the `base.en` Whisper model by default. It downloads once (~150 MB) when the server first
starts and transcribes a short sentence in about a second on a modern CPU. If it mishears food names, set
`WHISPER_MODEL=small.en` (more accurate, ~3× slower). The mic only works over HTTPS, which your Cloudflare
hostname provides. On plain `http://` the mic button is hidden.

## 4. Siri / Action button: "Log Food" shortcut

In the **Shortcuts** app, create a new shortcut named **Log Food** with these actions:

1. **Dictate Text** (Stop Listening: *After Pause*)
2. **Get Contents of URL**
   - URL: `https://morsel.yourdomain.com/api/message`
   - Method: **POST**
   - Headers: `Authorization` = `Bearer YOUR_APP_TOKEN`
   - Request Body: **JSON**
     - `text` (Text) = *Dictated Text*
     - `commit` (Boolean) = **True**
3. **Get Dictionary Value**: Value for `reply` in *Contents of URL*
4. **Show Notification** with *Dictionary Value* (or **Speak Text** if you want it read out)

Now you can say **"Hey Siri, Log Food"**, assign it to the **Action button** (Settings → Action Button →
Shortcut), or tap the widget. The same shortcut handles weights and questions, e.g. "how much protein do I have
left". Siri logs straight away without a confirm card; fix anything later in the app.

## 5. Home screen widget (Scriptable)

1. Install **Scriptable** from the App Store (free).
2. Create a new script, paste in [`widget/morsel-widget.js`](widget/morsel-widget.js), and set `SERVER` and
   `TOKEN` at the top. Run it once in the app to preview it.
3. Long-press the home screen → **+** → **Scriptable** → choose **Small** or **Medium** → add it, then
   long-press the widget → **Edit Widget** → Script: your script.
4. It also works on the lock screen (circular and rectangular).

Tapping the widget runs the **Log Food** shortcut. To make it open the app instead, set `TAP = "open"`.
iOS decides exactly when widgets refresh, usually every 15–30 minutes.

## 6. Optional: sync weight and steps from Apple Health

Apple Health data (smart scale weight, steps) can only be read by native apps, so use a Shortcuts automation:

**Shortcuts → Automation → + → Time of Day** (e.g. 9:00 PM daily, **Run Immediately**), with these actions:

1. **Find Health Samples** where Type is *Weight*, sorted by *Start Date*, Latest First, Limit 1
2. **Get Details of Health Samples**: *Value* → rename the result `Weight`
3. **Find Health Samples** where Type is *Steps* and Start Date *is today*
4. **Calculate Statistics**: *Sum* of Health Samples → `Steps`
5. **Get Contents of URL**: POST `https://morsel.yourdomain.com/api/health`, header `Authorization: Bearer YOUR_APP_TOKEN`,
   JSON body `weight` (Number) = Weight, `steps` (Number) = Steps

If your Health weight is in a different unit from the app setting, add `weight_unit` = `lb` or `kg`.

## Using a different AI

`LLM_BASE_URL` takes any OpenAI-compatible endpoint: Ollama, LM Studio (`http://localhost:1234/v1`), llama.cpp
server, vLLM, or a cloud API with `LLM_API_KEY`. With a "thinking" model such as Qwen3 on Ollama, you can set
`LLM_EXTRA_BODY={"think": false}` to make responses faster.

## API

Every endpoint except `/api/ping` needs `Authorization: Bearer <APP_TOKEN>`. Interactive docs: `/api/docs`.

| Endpoint | Purpose |
|---|---|
| `POST /api/message` `{text, commit}` | Talk to it. `commit:false` returns a draft to confirm |
| `POST /api/entries` | Save a confirmed draft |
| `PATCH/DELETE /api/entries/{id}` | Edit or remove a food entry |
| `GET /api/day?date=YYYY-MM-DD` | A day's log and totals |
| `GET /api/summary` | Compact data for widgets |
| `POST /api/weight`, `GET /api/weights` | Weigh-ins |
| `POST /api/health` | Apple Health sync |
| `GET/PUT /api/settings` | Goals and units |
| `GET /api/search?q=` | Search both food databases |

Data lives in `data/morsel.db`. Back up that one file.
