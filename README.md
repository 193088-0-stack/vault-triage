# Vault Triage

A set of cron-friendly scripts that classify, enrich and index a folder of Markdown captures, and a local search tool (`ask.py`) that answers questions over the result with no LLM call.

A capture pipeline that only captures becomes a landfill: hundreds of files titled `Untitled reel` that you never reopen. Vault Triage runs unattended on a schedule against the `inbox/` that [vault-capture](https://github.com/Enrique-Omen/vault-capture) fills. It sorts each item by domain, adds research and transcription, and moves it to `processed/`. Every stage fails soft (a rate-limited provider falls through to the next key, a blocked scrape is parked for a retry) and is idempotent (status lives in each file's frontmatter, so a crashed run is safe to repeat).

## Quickstart

The search part needs only Python 3 and no keys. Point it at any folder that has a `processed/` directory of Markdown notes.

```bash
git clone https://github.com/Enrique-Omen/vault-triage && cd vault-triage
mkdir -p /tmp/vault/processed        # copy your .md notes here
VAULT_DIR=/tmp/vault python3 ask.py "how do I measure calibration of probabilities"
```

With one captured Wikipedia article in `processed/` (a real run, one long line shortened):

```
# vault ask (mecánico) - "how do I measure calibration of probabilities"  ·  1 fuentes

- **Brier score**  [2026-11-30-en-wikipedia-org-wiki-brier-score-3371d4695d9e.md]
  https://en.wikipedia.org/wiki/Brier_score
  › The reliability term measures how close the forecast probabilities are to the true probabilities, ...
```

Search is keyword overlap with light prefix stemming, ranked, with the matching snippet and a citation. Classification, research and transcription (`triage.py` and the shell scripts) need LLM keys; see "Run the full pipeline" below.

**Status:** a personal tool that runs on one small server, not packaged and without tests. The author reports it has processed 500+ items together with vault-capture; that figure is not measured in this repo. `ask.py` was run here on one note; the LLM stages were not run here. Code comments and the search output are partly in Spanish.

## What it does

- **Classifies** each new capture into a domain (AI, programming, cybersecurity,
  marketing, other) and extracts useful tools/resources, using a chain of LLM
  providers - first available key wins, with automatic fallback if one is rate
  limited (`triage.py`).
- **Transcribes** pending audio captures via Groq Whisper.
- **Retries blocked extractions**: some platforms block scraping from the server's
  IP; `rescatar_failed.sh` asks an LLM agent to fetch the URL from a different
  vantage point and recover the content.
- **Deep-dives on demand**: `investigar.sh` appends a sourced research summary to
  a capture; `profundizar.sh` runs a longer, more thorough version when explicitly
  requested and delivers the full report over a chat bridge.
- **Notifies**: `notificar.sh` sends a condensed summary of each freshly enriched
  capture to a messaging bridge, marking items as notified so nothing repeats.
- **Digests**: writes a domain-grouped daily digest and a cumulative tools catalog,
  then commits everything to git.
- **Retrieves locally, for free**: `ask.py` is a zero-LLM search over the processed
  vault - keyword overlap with light prefix stemming, ranked results with the
  matching snippet and source citation, no network call, no API cost.

## Architecture

```
[ vault-capture ]  -->  vault/inbox/*.md
                              |
                              v
                        triage.py (cron)
        classify -> enrich -> transcribe -> move to processed/
                              |
              +---------------+----------------+
              v               v                v
     daily_digest.md    CATALOGO.md      git commit
              |
              v
      notificar.sh --> messaging bridge (new-item summaries)

  on demand:  investigar.sh / profundizar.sh --> deeper research, appended in place
  on demand:  ask.py <query>                  --> local retrieval over processed/*.md
  recovery:   rescatar_failed.sh              --> re-fetch blocked extractions
```

## Stack

Bash + Python 3. LLM providers used as a fallback chain (OpenAI-compatible APIs):
NVIDIA NIM (Llama 3.3 70B), Groq (Llama 3.3 70B, and Whisper for transcription),
Z.AI (GLM-4.5-flash). Persistence is a plain git repo of Markdown files - no
database. Notifications go out through a local messaging-bridge HTTP endpoint.

## Run the full pipeline

```bash
export VAULT_DIR=/path/to/your/vault
export MEDIA_DIR=/path/to/audio/cache
export SERVICE_URL=http://127.0.0.1:8850   # the vault-capture service, if running

cat > /root/.vault-triage.env <<ENV
NVIDIA_API_KEY=<YOUR_NVIDIA_NIM_KEY>
GROQ_API_KEY=<YOUR_GROQ_KEY>
ZAI_API_KEY=<YOUR_ZAI_KEY>
ENV

python3 triage.py
```

Wire the rest as cron jobs: `investigar_nuevos.sh` for newly captured items,
`rescatar_failed.sh` to retry blocked extractions, `notificar.sh` to push
summaries, `backup_git.sh` to push the vault to a remote. Each script is
independent and fail-soft - safe to run on its own or skip if a dependency
(API key, messaging bridge) isn't configured.

## Notes on scope

This repo assumes a vault already populated by a capture pipeline (see the companion
**[vault-capture](https://github.com/Enrique-Omen/vault-capture)** repo) - it only classifies,
enriches, and organizes what's already in `inbox/`.
