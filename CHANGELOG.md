# Changelog

## 1.0.0 — 2026-12-28

- Initial public release: a fully local `web_extract` backend for Hermes Agent.
- Tier 1 *static*: curl_cffi (Chrome TLS fingerprint) + trafilatura main-content markdown.
- Tier 2 *stealth render*: headless Chromium over CDP with real userAgentMetadata
  (no `HeadlessChrome` client hint) and `navigator.webdriver` patched out; trafilatura on
  the rendered DOM.
- Tier 3 *raw markdown*: rendered DOM → `<body>`, script/style/noscript/svg/iframe blocks
  and data URIs removed, wall markers rejected → markdownify.
- Per-URL result shape compatible with Hermes' web provider contract (input order kept,
  duplicate and invalid URLs handled, `metadata.rescued_from` marks the serving tier).
- Offline unit tests (42) with mocked HTTP, CDP websocket and subprocess boundaries.
- No API keys, no quotas, no cloud extraction services.
