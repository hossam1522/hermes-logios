# Logios

**Local `web_extract` for [Hermes Agent](https://github.com/NousResearch/hermes-agent) — no API keys, no quotas, no cloud extractors.**

Logios is a Hermes Agent backend plugin that turns a URL into clean Markdown entirely on
your own machine. *Hermes Logios* (Ἑρμῆς Λόγιος) is the aspect of Hermes as god of speech
and writing — fitting for a tool whose only job is to turn pages into text.

It replaces keyed extraction APIs (Firecrawl, Tavily, AnySearch, ...) with a three-tier
local pipeline built around the headless Chromium you already have.

## How it works

For every URL (4 workers in parallel; results keep the input order):

1. **Static** — `curl_cffi` with Chrome's TLS fingerprint (15 s timeout) + `trafilatura`
   main-content extraction. Fast path: ~0.2–0.8 s on most sites.
2. **Stealth render** — used when static fails or returns too little (empty, < 200 chars,
   or "thin": HTML ≥ 50 kB and text < 1 % of it). Drives the local Chromium over CDP:
   headless, with a real `userAgentMetadata` (no `HeadlessChrome` brand in `sec-ch-ua`,
   the browser's own version) and `navigator.webdriver` patched out — enough to get past
   JS challenges such as Reddit's *"Prove your humanity"* wall. Waits for the page to
   settle, then runs `trafilatura` on the rendered DOM. (At most 2 Chromium processes at
   once, 30 s budget per URL.)
3. **Raw markdown** — same rendered DOM → `<body>` only, `script/style/noscript/svg/iframe`
   blocks and `data:` image URIs stripped, challenge markers rejected → `markdownify`.
   Handles JS landing pages (Guardian, Hugging Face blog) where trafilatura alone is thin.

`metadata.rescued_from` tells you which tier served the page: unset = static,
`local-render`, `local-render-raw`.

## Measured on a small home server

Container, Debian 13, Chromium 156, 4 workers:

| Page | tier | time | output |
|---|---|---:|---:|
| Wikipedia article | static | 0.6–1.4 s | 220k chars |
| GitHub repo README | static | 0.7 s | 6.6k chars |
| BBC News | static | 0.2–1.4 s | 8k chars |
| quotes.toscrape.com/js (JS) | local-render | 2.6 s | 1.2k chars |
| theguardian.com/international | local-render-raw | 2.7 s | 63k chars |
| huggingface.co/blog | local-render-raw | 3.4 s | 20k chars |
| reddit.com/r/hermesagent | local-render-raw | 3.2–3.6 s | 21k chars |

## Install

Requirements: Hermes Agent (web provider plugin support), Chromium (inside the Hermes
container at `/usr/bin/chromium`, or point `LOGIOS_CHROMIUM` at a binary), Python 3.11+.

### 1. Python dependencies

Recommended: a side venv next to Hermes' own (keeps the Hermes environment clean):

```bash
docker exec hermes /opt/hermes/.venv/bin/python -m venv /opt/data/venv-extract
docker exec hermes /opt/data/venv-extract/bin/pip install \
  "trafilatura>=2,<3" "curl_cffi>=0.7,<1" "markdownify>=0.11,<2"
```

Logios adds `/opt/data/venv-extract/lib/pythonX.Y/site-packages` to `sys.path` by itself
(`X.Y` = the running Python). Override the directory with `LOGIOS_SITE_PACKAGES`.
`websockets` (CDP) comes with Hermes.

*Alternative:* `pip install` the three packages into Hermes' own environment and set
`LOGIOS_SITE_PACKAGES=` (empty) so nothing extra is added to `sys.path`.

### 2. Plugin + backend

```bash
hermes plugins install hossam1522/hermes-logios --no-enable
hermes plugins enable logios
hermes config set web.extract_backend logios
```

Hermes reloads plugins live; no restart needed in recent versions (otherwise restart the
gateway). If Hermes offers to install the plugin's declared Python dependencies
(`hermes pm`), accepting is fine: the plugin imports the three packages from wherever they
are importable. The side venv above is just the isolated default. To go back:
`hermes config set web.extract_backend ""`.

### 3. Try it

```bash
hermes plugins list | grep logios
# ask your agent to web_extract a URL, or probe the tiers directly:
/opt/hermes/.venv/bin/python scripts/e2e_probe.py https://www.reddit.com/r/hermesagent/
```

## Configuration

| env | default | meaning |
|---|---|---|
| `LOGIOS_SITE_PACKAGES` | `/opt/data/venv-extract/lib/pythonX.Y/site-packages` | extra site-packages dir for trafilatura / curl_cffi / markdownify (empty = don't add any) |
| `LOGIOS_CHROMIUM` | auto (`/usr/bin/chromium`, then `PATH`) | Chromium binary used by the render tier |

Tunables live as module constants in `provider.py`: `MIN_CONTENT_CHARS = 200`,
`LARGE_HTML_CHARS = 50_000`, `LARGE_HTML_RATIO = 0.01`, `MAX_WORKERS = 4`,
`RENDER_MAX_CONCURRENCY = 2`, `RENDER_TIMEOUT_S = 30`, `BLOCK_MARKERS`.

## Optional: local search too (SearXNG)

`examples/searxng/` has a minimal Docker Compose + settings for a private SearXNG with
the JSON API enabled on the `hermes_default` network:

```bash
# replace secret_key in settings.yml first (openssl rand -hex 32)
docker compose -f examples/searxng/docker-compose.yml up -d
echo 'SEARXNG_URL=http://searxng:8080' >> ~/.hermes/.env
hermes config set web.search_backend searxng
```

## Tests

```bash
/opt/hermes/.venv/bin/python -m unittest discover -s tests -v
```

Fully offline: HTTP, CDP websocket and subprocess boundaries are mocked (stdlib `unittest`,
no pytest needed).

## Limitations

- Pages with a real captcha that even a stealth headless Chromium cannot pass will return
  whatever the local tiers could read, or a chained error (`static: ...; render: ...; raw: ...`).
- No proxies, no rotating IPs, no captcha solving.
- The "thin" heuristic may route an unusual page to the render tier; the tiers are cheap,
  so that is normally a win for latency and coverage.
- SPA pages that never settle: the render tier waits for `readyState == complete` plus a
  stable state (~1 s), up to ~10 s.

## Related

- [Blood Browser](https://github.com/context-dot-dev/blood-browser) — a local browser engine; the fetch → render → rescue idea grew out of trying it.
- [hermes-blood-plugins](https://github.com/SamueleBassoli/hermes-blood-plugins) — web_extract/browser Hermes plugins using Blood Browser.
- [hermes-agent-web-extract-trafilatura](https://github.com/ynotopec/hermes-agent-web-extract-trafilatura) — a simpler trafilatura-only extract provider.

## License

MIT — see [LICENSE](LICENSE).
