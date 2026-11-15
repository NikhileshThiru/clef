# Clef

**A local AI decision engine for my homelab.** An open-source decision model running on a laptop GPU watches 2,300+
company job boards for internships, ranks each day's matches, pushes the best ones to my phone within minutes of
them going live, and filters market / AI / startup news. Everything runs on one always-on laptop, and every API it uses is free.

![Clef dashboard: filtered news, today's best internship matches, and the live decision core](docs/clef-dashboard-v2.png)

<sub>Real output from the running system.</sub>

## Why a decision model

[Clef-flash](https://huggingface.co/ggml-org/Clef-Flash-GGUF) is an open (Apache 2.0) *System One* model: it doesn't
write text. You give it a state and typed questions (`choice`, `score`, or `noul` yes/no) and it returns
structured answers with probabilities in one forward pass. That makes it a good brain for a stream of small
decisions: about **320 ms per decision** on an RTX 3060 laptop GPU, and 200+ decisions a minute.

```jsonc
// POST /v1/systemone (llama.cpp)
{
  "state": { "headline": "Nvidia shares jump 6% after earnings beat", "outlet": "Reuters", "published": "12 minutes ago" },
  "questions": {
    "category":  { "type": "choice", "criteria": { "stocks": "...", "ai": "...", "startups": "...", "irrelevant": "..." } },
    "relevance": { "type": "score",  "criteria": ["not relevant", "slightly", "relevant", "very relevant", "must read"] },
    "breaking":  { "type": "noul",   "instructions": "Is this breaking news?" }
  }
}
// → category: stocks (0.97) · relevance: 2.2 / 4 · breaking: 0.64
```

## What it does

| Panel | Source | What Clef decides |
|---|---|---|
| **Jobs** | ~2,600 company job boards, Amazon/Google/Apple/TikTok careers, SimplifyJobs + vanshb03 listings | Internship or not, role (SWE, AI/ML, data, infra, quant, frontend…), term, US, bachelor's eligible, how well the work fits me (0–4), and for matches, how likely I am to hear back |
| **News** | Hacker News, RSS, Google News, Finnhub | Topic, relevance, breaking, and whether it's the same story as an earlier headline |
| **Core** | Every event above | Nothing: it visualizes the decisions as they happen |
| *(no panel)* | GPU, CPU, RAM, fans, battery | Is something actually wrong? Alerts only on sustained problems, pushed to the phone |

<p align="center"><img src="docs/clef-core-3d-v2.gif" width="520" alt="Clef core: data streams in from each source's side, and each decision flares and ripples in its color"></p>

The core is a small Three.js scene in space: a plasma core with an atmosphere glow inside a Keplerian accretion
disk (thousands of particles, inner ones orbit faster), gyroscope rings, a starfield and faint nebula, and one
orbiting moon per source (news, jobs, system). Data streams leave the source's moon and arc into the core.
Each real decision fires a shockwave sphere and a disk ripple in the source's color, and items that make it onto
the dashboard stream back out to their moon. Without events it only breathes while the camera drifts.

### Job watcher

The point is to apply in the first few minutes, so only sources that show new postings fast are used:

- **Company job boards, polled directly.** The board list is mined daily from SimplifyJobs' 17k internship listings:
  every Greenhouse, Lever, Ashby, SmartRecruiters, Workday, Eightfold (Microsoft, Qualcomm, PayPal…) and Workable
  board that has ever posted an internship. Companies that embed a Greenhouse board in their own site
  (`?gh_jid=`, like Waymo and Stripe) are traced back to it once. Boards with an internship in the last 120 days
  are polled every 3 minutes, the rest every 15. ETags make unchanged boards a free `304`.
- **Big companies' own career sites**: Amazon, Google, Apple and TikTok, through the same JSON their sites load.
  Meta and Tesla block scripted requests, so those two come only from the listings below.
- **Community listings** from SimplifyJobs (refreshes every ~30 min) and vanshb03/CSCareers (~4 h, ~900 postings a
  month Simplify doesn't have) as catch-alls for custom career sites. Their postings have no description, so Clef
  would be judging from the title alone. Each one's own page is read instead: the schema.org `JobPosting` most
  career sites embed for Google Jobs, the Greenhouse API for embedded Greenhouse boards, or else the page's text
  from the title down.
- **Grad-only roles never reach Clef.** Clef judged "open to bachelor's students?" from titles like "Research
  Scientist Intern" and said yes 95% of the time. Now a title naming a graduate degree, or Simplify tagging a
  posting Master's/PhD-only (unless the posting itself mentions undergrads), skips it up front.
- **Only new postings alert.** The first look at a board records what's there silently; after that a posting alerts
  only if it's new since the last check *and* fresh by its own timestamp.
- **Three lists.** *Latest* is every match. *Top* is top-company matches with a good fit: a hand-kept list (big
  tech, quant, AI labs, strong startups) plus YC's public directory, where established Bay Area YC startups count
  alongside big tech. *Best odds* is matches I'm most likely to hear back from. The most competitive postings are
  the least likely to reply, so each match gets a second, smaller Clef request: the posting's requirements against
  my resume (how qualified, 0–4), how many applicants it draws (0–3), and which class years it's for. Georgia
  locations and programs for first- and second-year students count in its favor. Every list is newest first,
  split by day, over the past week: nothing resets at midnight, so a day behind is just scrolling down.
- **Applied = gone.** A checkbox on each match marks it applied and removes it from every list, on the dashboard
  and on `/jobs`, live (with undo). What's left is only what I still need to apply to.
- **Taken down = gone.** Polling already keeps each board's current posting ids, so a match missing from its
  board was taken down. Workday lists only its newest 20, so each Workday match is looked up on its own (404 =
  gone). Simplify's "inactive" flag is sometimes wrong, so those are confirmed on the posting's own page first.
  Anything unsure stays listed: a dead link costs a click, a hidden live posting costs the application.
- **Only the best buzz the phone.** Top-company matches with a good fit push through [ntfy](https://ntfy.sh) (tap
  opens the posting). Everything else, best odds included, is in the Jobs panel and on `/jobs`, a three-column
  page for any other device on the tailnet. (`push = true` under `[odds]` makes best odds push too.)

## Architecture

```mermaid
flowchart LR
    subgraph Ingest
        B[2,600 job boards<br/>+ Amazon · Google · Apple · TikTok<br/>+ Simplify · vanshb03]
        N[HN · RSS · Google News]
        S[sensors · NVML]
    end
    B & N & S --> Q["priority queue<br/>jobs, system, news"]
    Q --> L["llama-server<br/>Clef-flash Q4_K_M · RTX 3060"]
    L --> D[(SQLite)]
    D --> W[WebSocket]
    W --> UI[dashboard]
    D --> P[ntfy push]
    D --> J["/jobs page"]
```

- **`clef-llama`**: llama.cpp `llama-server` with the SystemOne endpoint. A request evaluates as one sequence, so
  a single worker drains a priority queue.
- **`clefd`**: Python (FastAPI, asyncio). Ingest loops, the decision queue, SQLite, and a WebSocket that streams
  every ingest and decision to the browser. Both run as systemd user services and restart on crash.
- **Dashboard**: vanilla JS modules, no build step. Three.js is vendored.

## Engineering notes

**Fitting a 9B model in 6 GB of VRAM.** The official Q4_K_M is 6.49 GB. But Clef's decision head reads hidden
states, so the 0.78 GB vocabulary head (`output.weight`) is dead weight on the GPU:

| Config | VRAM | p50 latency |
|---|---|---|
| Everything on GPU, `-ub 4096` | out of memory | – |
| `-ot "output\.weight=CPU" -ub 2048` | 5.3 GB | 329 ms |
| `-ot "^output\.weight$=CPU" -ub 2048` | **5.5 GB** | **316 ms** |

The unanchored regex also matched the eight `attn_output` tensors and quietly moved them to RAM. Anchoring it
put them back on the GPU.

**Same-story dedupe with the model.** Fuzzy matching catches identical headlines but not "OpenAI drops 700
preprints" vs "OpenAI releases findings on 377 math problems". When a headline loosely resembles recent ones,
those headlines become options in a `same_story` choice question on the same request. Merged copies count as
extra outlets, which feeds the "hot" ranking.

**Plain language beats raw numbers for health checks.** Given raw sensor JSON, the model called a sustained 91 °C
GPU, a RAM leak and a stuck queue "fine". Given code-computed observations ("GPU 91 °C, 5-min avg 87 °C (normal
under 85 °C), up 15 °C in 10 min. ABOVE NORMAL") it flagged all five injected faults (overheating GPU, RAM leak, stuck queue, unplugged, dead fans) and stayed quiet on normal. It also flagged a short CPU burst once, which is why
alerts need two consecutive bad checks. A few hard limits fire regardless.

**Things that broke in production:** a single interpreter exception silently killed the decision loop (fixed with
per-item isolation, plus the process exits so systemd restarts it if a background loop ever dies); on battery the
GPU is power-capped and decisions slowed 25×, so timeouts and per-item retry caps matter; text tokenizes at very
different rates, so oversized states are shrunk by the exact overshoot the server reports.

## Setup

Built for an always-on Arch Linux laptop ([Omarchy](https://omarchy.org)/Hyprland) with an NVIDIA GPU (6 GB+).
The backend and dashboard run anywhere with Python and a browser; `bin/clef` and the fan reader are
Hyprland- and Clevo-specific.

```bash
git clone https://github.com/NikhileshThiru/clef ~/projects/clef && cd ~/projects/clef
sudo ./scripts/setup-system.sh          # CUDA, cmake, ninja, uv; lid close does nothing; never suspend

# llama.cpp with SystemOne support (v0.6.0+), CUDA for an RTX 30-series GPU
git clone --depth 1 --branch v0.6.0 https://github.com/ggml-org/llama.cpp ~/.local/src/llama.cpp
cmake -S ~/.local/src/llama.cpp -B ~/.local/src/llama.cpp/build -G Ninja -DGGML_CUDA=ON \
  -DCMAKE_CUDA_ARCHITECTURES=86 -DCMAKE_CUDA_HOST_COMPILER=/usr/bin/g++-15 -DCMAKE_BUILD_TYPE=Release
cmake --build ~/.local/src/llama.cpp/build --target llama-server

# model
mkdir -p ~/.local/share/clef/models
curl -L -o ~/.local/share/clef/models/Clef-Flash-Q4_K_M.gguf \
  https://huggingface.co/ggml-org/Clef-Flash-GGUF/resolve/main/Clef-Flash-Q4_K_M.gguf

uv sync
echo "NTFY_TOPIC=clef-$(openssl rand -hex 16)" >> .env    # subscribe to this topic in the ntfy app
ln -s "$PWD"/systemd/*.service ~/.config/systemd/user/ && systemctl --user daemon-reload
systemctl --user enable --now clef-llama clefd
ln -s "$PWD/bin/clef" ~/.local/bin/clef
```

The systemd units assume the repo lives at `~/projects/clef`; edit `WorkingDirectory`/`ExecStart` if not.

- **Finnhub** (optional): `FINNHUB_API_KEY=...` in `.env`.
- **Resume** (optional, for *best odds*): a plain-text summary in `config/resume.txt` (git-ignored), ~1,500
  characters. Without it, the one-line profile in `config/jobs.toml` is used.
- **Fan readings** (optional, Clevo/TUXEDO chassis): `sudo ./scripts/setup-fans.sh` installs a sandboxed root
  helper that only reads fan duty.
- `scripts/bench_clef.py` measures latency and VRAM against the running server.

## Use

```bash
clef            # open the dashboard (starts the services if they're down)
clef status     # services, model, queue, health
clef restart    # restart clefd + clef-llama
clef logs       # follow logs
```

`http://localhost:8077` is the dashboard, and `http://<tailscale-name>:8077/jobs` is the job list from other devices.
`clefd` listens only on loopback and the Tailscale address.

## Configuration

All config files reload on save.

| File | What's in it |
|---|---|
| `config/sources.toml` | News feeds, Google News queries, the reader profile, relevance threshold |
| `config/jobs.toml` | Candidate profile, accepted roles and terms, thresholds, ranking and push cutoff, top companies, freshness windows, poll cycles, extra boards |
| `.env` | `NTFY_TOPIC` (secret), optional `FINNHUB_API_KEY` |

`CLEF_DEMO=1` serves an existing database without polling anything (that's how the screenshot was made).

## Layout

```
clefd/            backend: app.py (FastAPI + WebSocket), decider.py (queue → llama-server), db.py
  ingest/         news.py, jobs.py, system.py: each defines its questions + interpreter; companies.py tiers
web/              dashboard (index.html, panels/*.js, style.css), jobs.html, vendored three.js
config/           TOML config
systemd/          clef-llama + clefd user units
system/           root fan-reader helper + unit
scripts/          setup-system.sh, setup-fans.sh, bench_clef.py
bin/clef          launcher
```

## Credits

[llama.cpp](https://github.com/ggml-org/llama.cpp) ·
[Clef-Flash GGUF](https://huggingface.co/ggml-org/Clef-Flash-GGUF) ·
[Three.js](https://threejs.org) ·
[SimplifyJobs](https://github.com/SimplifyJobs/Summer2027-Internships) ·
[yc-oss](https://github.com/yc-oss/api) ·
[ntfy](https://ntfy.sh) ·
[Hacker News API](https://github.com/HackerNews/API)

## License

[MIT](LICENSE)
