# instagram-rss

RSS 2.0 feeds of Instagram accounts, one entry per post, with an AI summary of **what is said in the video**: a title (the subject), 3 to 5 bullet points (opinion, context), theme tags and the link to the original post. Made for people who follow creators for their ideas, not for the videos.

```mermaid
flowchart LR
  IG[(Instagram)] --> RSSHub[RSSHub<br/>lists posts]
  RSSHub --> App[instagram-rss]
  App -- ffmpeg: audio --> STT[Speech-to-text API<br/>Groq Whisper by default]
  STT --> LLM[Chat API, JSON mode<br/>DeepSeek by default]
  LLM --> App
  App --> Feeds["/feeds/&lt;account&gt;.xml<br/>/feeds/all.xml"]
  Feeds --> Reader[RSS reader / agent]
```

- Listing: a self-hosted [RSSHub](https://github.com/DIYgod/RSSHub) container (`/instagram/user/<name>`), started by the same compose file.
- Audio: `ffmpeg` pulls a 16 kHz mono mp3 from the video URL. No video is stored.
- Transcription and summary: any OpenAI-compatible API (Groq, OpenAI, Mistral, DeepSeek, OpenRouter, a local server...). Nothing runs locally besides ffmpeg.
- State: SQLite on the `data` volume. A post is summarized once. A post that fails on its own (unreadable audio, invalid summary) is dropped after 3 checks; provider outages, rate limits and bad keys never drop posts. A failing account never blocks the others, and the last good feed keeps being served.
- Health: the container turns `unhealthy` when no account could be listed for two check intervals, the usual sign that Instagram blocks the server (see below).

## Run

```bash
cp .env.example .env   # set ACCOUNTS, TRANSCRIBE_API_KEY, LLM_API_KEY
docker compose up -d --build
```

Feeds: `http://localhost:8080/feeds/<account>.xml`, and `http://localhost:8080/feeds/all.xml` for every account in one feed. The first check runs at startup and summarizes the `BACKFILL` newest posts.

To follow another account, edit `ACCOUNTS` and restart the `app` container: no rebuild.

Every setting is documented in [`.env.example`](.env.example).

### Instagram blocking

From a home connection, RSSHub lists public profiles without a cookie. From a datacenter IP, Instagram often answers 401 or 429. Then set `INSTAGRAM_COOKIE` to the `sessionid` and `ds_user_id` cookies of a **throwaway** account. The account may get suspended, so never use your own.

### Deploy to another Docker host

`make deploy DEPLOY_HOST=<ssh host>` builds the image locally (`DEPLOY_PLATFORM`, default `linux/arm64`), loads it on the host over SSH, writes `DEPLOY_DIR/docker-compose.yaml` (default `/opt/instagram-rss`, Tailscale variant) and starts it. The host needs Docker and passwordless `sudo`; create `DEPLOY_DIR/.env` there once. Put `DEPLOY_HOST = ...` in a git-ignored `local.mk` to skip the argument.

## Tailnet only (Tailscale)

`compose.tailscale.yml` adds a `tailscale/tailscale` sidecar. The app shares its network and publishes no port. The feeds are served over HTTPS at `https://<TS_HOSTNAME>.<tailnet>.ts.net/feeds/`.

```bash
docker compose -f compose.yml -f compose.tailscale.yml up -d --build
```

1. In the Tailscale admin console, declare the tag in the tailnet policy, and allow the devices that read the feed to reach it:

   ```jsonc
   "tagOwners": { "tag:container": ["autogroup:admin"] },
   "grants": [
     { "src": ["<reader: a tag such as tag:agent, a user or a group>"], "dst": ["tag:container"], "ip": ["tcp:443"] }
   ]
   ```

2. Generate an auth key (Settings → Keys): **reusable**, **not ephemeral**, **pre-approved**, tagged `tag:container`. Put it in `TS_AUTHKEY`. A tagged node has no key expiry. The node state is kept in the `tailscale` volume, so the key is only used at first login.
3. Set `TS_TAGS` if you use another tag than `tag:container`, and `TS_HOSTNAME` to choose the node name.

## Deploy on Dokploy

1. Create a **Docker Compose** service from this repository.
2. Compose path: `compose.yml`. For the tailnet-only setup, set **Advanced → Command** to the default command shown in the UI with a second file added: `compose -p <app-name> -f compose.yml -f compose.tailscale.yml up -d --build --remove-orphans`. The custom command replaces the default one entirely.
3. Paste the variables of `.env.example` into the service environment. Dokploy writes them to `.env`, which the compose files read.
4. Deploy. Check the logs for `post <account>/<id> summarized`.

## Develop

```bash
uv sync
make verify   # format, lint, types, tests, mutation testing, build
```

The tests run on a recorded RSSHub response (`tests/fixtures/`) and on fake APIs. No key needed.

## License

MIT
