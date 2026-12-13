# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Service that turns Instagram accounts into RSS 2.0 feeds: one entry per post, summarized from what is said in the video.

## Architecture

`main.run_cycle` runs every `POLL_INTERVAL`, per account in `ACCOUNTS`:
`rsshub.fetch_posts` (RSSHub container, `/instagram/user/<name>?format=json`) → keep `MEDIA_TYPES`, then the `BACKFILL` newest → skip ids `store.settled_ids` returns → `media.extract_audio` (ffmpeg on the signed CDN mp4) → `ai.transcribe` → `ai.summarize` (JSON mode) → `store.save_done`. Then `write_feeds` renders `<account>.xml` and `all.xml` from SQLite, `usage.poll_balance` stores the DeepSeek balance and `usage.build_report` writes `www/usage.json`.

Invariants:
- A post or account failure is logged and never stops the cycle. Only post-specific errors (`main.is_post_failure`) spend an attempt; `failed` after `MAX_ATTEMPTS`. Outages, 429 (retried in `ai.post_with_retry`) and bad keys retry every cycle. Feeds are only replaced atomically, so the last good one stays served.
- `DATA_DIR/last_ok` is touched when an account is listed; `instagram_rss.health` (Docker `HEALTHCHECK`) fails after two poll intervals without it.
- Video detection comes from RSSHub's `content_html` (`<source src>`), contract read from RSSHub `lib/routes/instagram/templates/render.ts`. `tests/fixtures/rsshub_laforet.json` is a recorded response: re-record it if RSSHub changes.
- Transcription and summary use only the OpenAI-compatible contract (no provider-specific params), so Groq, Mistral, OpenAI, DeepSeek stay interchangeable through env vars.
- Every AI HTTP call goes through `ai.post_recorded`, which hands an `ai.Call` (units: ffprobe `audio_seconds` or the full `usage` block, `x-ratelimit-*` headers, status `ok`/`429_retried`/`summary_error`/`error`) to `usage.recorder` → `ai_calls`. A failed attempt marks its calls `wasted`.
- Prices live in `usage.py`, each with its doc URL and read date; a model or host missing from the table is stored with `cost_usd` NULL, never a guessed price. Re-read the pricing pages when changing models. `tests/fixtures/deepseek_chat.json` and `groq_transcription.json` are recorded replies (scrubbed: only `x-ratelimit-*` headers, fake balance).
- `httpx` is the only runtime dependency; RSS is built with stdlib `xml.etree`, served by stdlib `http.server` from `DATA_DIR/www`.
- Account names are validated at `config.load` because they become file names; `all` is reserved for the global feed.
- From a datacenter IP, RSSHub hits Instagram's login wall (`Please set INSTAGRAM_COOKIE` → 503): run the stack on a residential IP, or set a cookie.
- In `feed.describe`, text goes through `escape(..., quote=False)`: a plain `escape` makes readers show `&#x27;` for apostrophes.

Deployment: `compose.yml` (RSSHub + app, `data` volume), optional `compose.tailscale.yml` (sidecar, `tailscale serve` config inline in `configs.serve`, so the stack deploys from the compose files alone). Settings: `.env.example`.

CI: `verify.yml` runs the gate (PR: `make verify`; push to `main`: `mutate-full`), skipped for docs-only changes (`paths-ignore`). `deploy.yml` runs on a green `verify` push: builds `ghcr.io/skynewz/instagram-rss` (amd64 + arm64) from the verified SHA, then over Tailscale + SSH writes `make deploy-compose` to `/opt/instagram-rss` on `vars.DEPLOY_HOST` and runs `compose up --pull always --wait`. The host's `.env` is never touched; secrets live in the `production` environment.

## Working notes

```bash
uv run pytest tests/test_units.py::test_render_rss   # one test
docker compose up -d --build                          # live run from source, needs .env
make deploy-compose                                   # merged compose (Tailscale variant) the host runs
make deploy                                           # manual deploy: build here, docker load + compose up on DEPLOY_HOST over SSH
```

- Trunk-based: `BASE ?= HEAD~1` above the bootstrap block, so `make mutate` / `verify` mutate the last commit, not a diff against `main`.
- The format hook only runs on Edit/Write: after `sed` or script edits, run `uv run ruff format` before `make verify`.
- Shared test constants live in `tests/shared.py` (`from shared import ...`): with `--import-mode=importlib`, `conftest` cannot be imported.

<!-- bootstrap:begin (managed block: rerun /bootstrap to update) -->
## Commands

```bash
make verify        # the gate: format check, lint, types, tests, mutation on the diff, build
make check         # format check, lint, types (fast)
make test
make mutate        # mutation testing on the diff against main; fails under 60 %
make mutate-full   # mutation testing on the whole code base (CI)
make fmt
```

`make verify` is the command the Definition of Done and CI run. Mutation reports land in `reports/mutation/`;
surviving mutants are printed as `survivor file:line`.
<!-- bootstrap:end -->
