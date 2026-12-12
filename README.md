# Mercari Monitor — Real-Time Marketplace Intelligence

A low-latency monitor for **Mercari Japan** (`api.mercari.jp`) that watches hundreds of saved searches in parallel, authenticates against Mercari's private mobile API with **DPoP (RFC 9449) ES256 request signing**, and pushes new-listing alerts to Discord with on-the-fly Japanese→English translation.

> ⚠️ **Sanitized portfolio snapshot** — not runnable as-is. All credentials load from environment variables, and the real 113-search configuration (Discord channel mappings) has been replaced with `monitor/mercari_config.example.json`. This repo exists to show the architecture and engineering, not as a deployable tool.

## What it does

Mercari's web storefront is a heavily-defended SPA; scraping it with a browser is slow and fragile. This project instead talks **directly to the same JSON API the mobile app uses**, which requires correctly reproducing Mercari's security handshake:

- **DPoP proof-of-possession signing** — each request carries a freshly-minted `dpop+jwt` (ES256 / SECP256R1) signed with a per-process ECDSA key, embedding the request method, URL, and a JWK of the public key, exactly to Mercari's spec.
- **TLS fingerprint impersonation** — requests go out through `curl-cffi` impersonating a real browser's JA3/TLS fingerprint, so the traffic is indistinguishable from the official client at the transport layer.
- **Parallel search engine** — 100+ saved searches run concurrently on an async loop, each with its own price/keyword/brand filters, de-duplication of already-seen item IDs, and independent Discord routing.
- **Hot-reloadable config** — a companion Discord bot writes `mercari_config.json`; the monitor watches the file and reloads searches live, with no restart.
- **Translation + rich alerts** — new listings are translated (`deep-translator`) and posted as Discord embeds with price, image, and direct item links.

## Engineering highlights

| Area | Detail |
|------|--------|
| **API security** | RFC 9449 DPoP with ES256 ECDSA signing (`DPoPSigner`), per-request JWT proofs, JWK embedding |
| **Anti-detection networking** | `curl-cffi` browser TLS/JA3 impersonation against `api.mercari.jp` |
| **Concurrency** | async monitor loop over 100+ independent searches, per-search dedup + filter state |
| **Live config** | file-watch hot-reload of search definitions written by a separate Discord control bot |
| **Deployment** | containerized (Docker) two-service split — monitor + bot — with a persistent data volume seeded on first boot |

## Repo layout

```
monitor/
  mercari_monitor.py          # core: DPoP signer, API client, parallel search loop, Discord alerts
  brave_proxy_manager.py      # proxy rotation / management
  mercari_bot.py              # bot-side helpers
  mercari_config.example.json # sample search config (placeholder channel IDs)
  entrypoint.sh               # seeds config, launches the monitor
  Dockerfile
bot/
  mercari_bot.py              # Discord control bot — edits searches, writes config
  Dockerfile
```

## Stack

Python · `curl-cffi` · `cryptography` (ECDSA / ES256) · `discord.py` · `deep-translator` · Docker · Railway

## Security & data

- **No secrets in source** — the Discord bot token and all runtime config come from environment variables (`MERCARI_BOT_TOKEN`, `DATA_DIR`).
- **No PII** — the real search/channel configuration is excluded; only a 3-entry example with placeholder IDs ships here.
- The DPoP private key is generated fresh at process start and never persisted.
