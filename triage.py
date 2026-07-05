#!/usr/bin/env python3
"""Vault daily triage — runs as ROOT, separate from the capture service.

See /opt/vault/TRIAGE.md for the contract. Automates the mechanical pass:
retry failed extractions, transcribe pending audio, classify items BY DOMAIN
(ia/programacion/ciberseguridad/marketing/otro), salvage useful tools/resources,
move finished captures to processed/, write a domain-grouped digest plus a
cumulative tools catalog, commit, and clean audio.

Design rules (mirror the rest of the pipeline):
- FAIL-SOFT: any single step may fail (API down, rate-limit, missing key); we log
  a warning and keep going. Nothing is ever lost or blocked by an optional step.
- IDEMPOTENT: safe to run repeatedly. Only `captured` items move; enrichment is
  skipped if already present; audio cleanup is time-based.
- NEVER eval/exec model output. Model text is only ever written into a .md.
- Secrets come from /root/.vault-triage.env (root-only) — never hardcoded/printed.
- Content is judged ON ITS OWN MERITS — never tied to the user's projects.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

VAULT_DIR = Path(os.environ.get("VAULT_DIR", "/opt/vault"))
INBOX = VAULT_DIR / "inbox"
PROCESSED = VAULT_DIR / "processed"
DIGEST = VAULT_DIR / "daily_digest.md"
CATALOG = VAULT_DIR / "CATALOGO.md"
MEDIA_DIR = Path(os.environ.get("MEDIA_DIR", "/opt/vault-capture/media/audio"))

SERVICE_URL = os.environ.get("SERVICE_URL", "http://127.0.0.1:8850")
SERVICE_ENV = Path("/opt/vault-capture/.env")
TRIAGE_ENV = Path(os.environ.get("TRIAGE_ENV", "/root/.vault-triage.env"))

# LLM "brain": tried in order, first available key wins, next is fallback. The
# openai SDK sends a proper User-Agent so Groq's Cloudflare (error 1010) is happy.
LLM_PROVIDERS = [
    ("nvidia", "https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY", "meta/llama-3.3-70b-instruct"),
    ("groq",   "https://api.groq.com/openai/v1",       "GROQ_API_KEY",   "llama-3.3-70b-versatile"),
    ("zai",    "https://api.z.ai/api/paas/v4/",        "ZAI_API_KEY",    "glm-4.5-flash"),
]

# Groq Whisper — transcription "ears".
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_MODEL = "whisper-large-v3"

STALE_AUDIO_SECONDS = 48 * 3600
ENRICH_HEADING = "## Enriquecimiento"

# Domains and how the digest/catalog are ordered + labelled.
DOMAINS = ["ia", "programacion", "ciberseguridad", "marketing", "otro"]
DOMAIN_LABEL = {
    "ia": "🤖 IA", "programacion": "💻 Programación",
    "ciberseguridad": "🛡️ Ciberseguridad", "marketing": "📣 Marketing",
    "otro": "📦 Otro",
}
KIND_ICON = {"tool": "⭐", "resource": "📎", "tutorial": "📘", "news": "📰", "noise": "🔇"}
KIND_RANK = {"tool": 5, "resource": 4, "tutorial": 3, "news": 2, "noise": 0}


# --------------------------------------------------------------------------- #
# Small utilities
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(msg: str) -> None:
    print(f"[triage {datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def load_env(path: Path) -> dict:
    out: dict = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def parse_md(path: Path) -> tuple[dict, str]:
    meta: dict = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return meta, ""
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.DOTALL)
    if not m:
        return meta, text
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    body = m.group(2)
    if body.startswith("\n"):
        body = body[1:]
    return meta, body


def write_md(path: Path, meta: dict, body: str) -> None:
    lines = ["---"]
    for k, v in meta.items():
        if v is None:
            continue
        s = str(v).replace("\n", " ")
        lines.append(f"{k}: {s}")
    lines.append("---")
    lines.append("")
    lines.append(body or "")
    path.write_text("\n".join(lines), encoding="utf-8")


# --------------------------------------------------------------------------- #
# LLM brain — one helper used by scoring, enrichment and (mirrored) by ask.py
# --------------------------------------------------------------------------- #
def llm_chat(env: dict, prompt: str, temperature: float = 0.2, max_tokens: int = 2000) -> tuple[str, str]:
    """Return (text, provider_name). Tries providers in order; fail-soft to ('','')."""
    try:
        from openai import OpenAI
    except ImportError:
        log("llm: openai package not installed in triage venv")
        return "", ""
    for name, base, keyname, model in LLM_PROVIDERS:
        key = env.get(keyname, "")
        if not key:
            continue
        try:
            client = OpenAI(api_key=key, base_url=base)
            resp = client.chat.completions.create(
                model=model, messages=[{"role": "user", "content": prompt}],
                temperature=temperature, max_tokens=max_tokens, timeout=120)
            out = (resp.choices[0].message.content or "").strip()
            if out:
                return out, name
        except Exception as e:
            log(f"llm: WARN {name}/{model} failed ({e})")
    return "", ""


# --------------------------------------------------------------------------- #
# Step 2: retry failed/zombie extractions via the capture service
# --------------------------------------------------------------------------- #
def retry_failed(dry_run: bool) -> None:
    failed = [p for p in INBOX.glob("*.md")
              if parse_md(p)[0].get("status") in ("extraction_failed", "capturing")]
    if not failed:
        log("retry: nothing to retry")
        return
    if dry_run:
        log(f"retry: WOULD retry {len(failed)} item(s) via {SERVICE_URL}/retry")
        return
    secret = load_env(SERVICE_ENV).get("CAPTURE_SECRET", "")
    if not secret:
        log("retry: SKIP — no CAPTURE_SECRET in service .env")
        return
    try:
        import httpx
        r = httpx.post(f"{SERVICE_URL}/retry", timeout=300,
                       headers={"Authorization": f"Bearer {secret}"})
        r.raise_for_status()
        log(f"retry: service reprocessed {len(r.json().get('retried', []))} item(s)")
    except Exception as e:
        log(f"retry: WARN service /retry failed ({e}); leaving items in inbox")


# --------------------------------------------------------------------------- #
# Step 1: transcription (Groq Whisper)
# --------------------------------------------------------------------------- #
def transcribe_pending(env: dict, dry_run: bool) -> int:
    items = [p for p in INBOX.glob("*.md")
             if parse_md(p)[0].get("status") == "needs_transcription"]
    if not items:
        return 0
    key = env.get("GROQ_API_KEY", "")
    if not key:
        log(f"transcribe: SKIP {len(items)} item(s) — no GROQ_API_KEY yet")
        return 0
    if dry_run:
        log(f"transcribe: WOULD transcribe {len(items)} item(s) via Groq Whisper")
        return 0
    try:
        from openai import OpenAI
    except ImportError:
        log("transcribe: SKIP — openai package not installed in triage venv")
        return 0
    client = OpenAI(api_key=key, base_url=GROQ_BASE_URL)
    done = 0
    for p in items:
        meta, body = parse_md(p)
        audio = meta.get("audio_path", "")
        if not audio or not Path(audio).is_file():
            log(f"transcribe: WARN {p.name} has no audio file; skipping")
            continue
        try:
            with open(audio, "rb") as fh:
                resp = client.audio.transcriptions.create(model=GROQ_MODEL, file=fh)
            transcript = (resp.text or "").strip()
            if transcript:
                body = (body + f"\n\n## Transcripción\n\n{transcript}\n").lstrip("\n")
                meta["status"] = "captured"
                meta["transcribed_at"] = _now_iso()
                write_md(p, meta, body)
                try:
                    Path(audio).unlink()
                except OSError:
                    pass
                done += 1
                log(f"transcribe: OK {p.name}")
        except Exception as e:
            log(f"transcribe: WARN {p.name} failed ({e}); leaving as needs_transcription")
    return done


# --------------------------------------------------------------------------- #
# Step 3: enrichment — ONLY items flagged `enrich: true`. Bonus, never block.
# --------------------------------------------------------------------------- #
def enrich_flagged(env: dict, dry_run: bool) -> int:
    items = []
    for p in INBOX.glob("*.md"):
        meta, body = parse_md(p)
        if str(meta.get("enrich", "")).lower() == "true" \
                and meta.get("status") == "captured" and ENRICH_HEADING not in body:
            items.append((p, meta, body))
    if not items:
        return 0
    if dry_run:
        log(f"enrich: WOULD enrich {len(items)} flagged item(s)")
        return 0
    done = 0
    for p, meta, body in items:
        prompt = (
            "Eres un asistente de curaduría. Devuelve EN ESPAÑOL un bloque breve en "
            "markdown que: (1) resuma la idea clave en 2-3 líneas, (2) añada contexto "
            "útil o conceptos relacionados, (3) liste 3-5 tags. No inventes hechos.\n\n"
            f"TÍTULO: {meta.get('title','')}\n\nTEXTO:\n{body[:6000]}")
        text, prov = llm_chat(env, prompt, temperature=0.4)
        if text:
            meta["enriched_at"] = _now_iso()
            write_md(p, meta, f"{body.rstrip()}\n\n{ENRICH_HEADING} ({prov})\n\n{text}\n")
            done += 1
            log(f"enrich: OK {p.name} ({prov})")
    return done


# --------------------------------------------------------------------------- #
# Classification — ONE batched LLM call tags every item by domain so the digest
# and catalog organize themselves. Fail-soft: no key / down / bad JSON => items
# stay untagged and grouping degrades to 'otro'.
# --------------------------------------------------------------------------- #
def classify_items(env: dict, items: list[tuple], dry_run: bool) -> dict:
    """items: list of (path, meta, body). Returns {filename: {domain,kind,useful,tool,why}}."""
    if not items:
        return {}
    if dry_run:
        log(f"classify: WOULD classify {len(items)} item(s) via LLM (1 batched call)")
        return {}

    listing = []
    for i, (p, meta, body) in enumerate(items):
        snippet = re.sub(r"\s+", " ", body).strip()[:700]
        listing.append(f'{i}. {meta.get("title","")}: {snippet}')
    prompt = (
        "Clasifica cada item de este feed de contenido guardado (IA, programación, "
        "ciberseguridad, marketing, etc.). Devuelve SOLO un array JSON (sin texto extra, "
        "sin ```), un objeto por item con exactamente estas claves:\n"
        '{"i": <int>, "domain": "ia|programacion|ciberseguridad|marketing|otro", '
        '"kind": "tool|resource|tutorial|news|noise", "useful": true|false, '
        '"tool": "<nombre de la herramienta/repo/producto, o cadena vacía>", '
        '"why": "<=14 palabras: qué es y por qué sirve; vacío si noise"}\n'
        "Guía: domain=tema principal. kind: tool=software/repo/producto usable; "
        "resource=dataset/libro/curso/plantilla; tutorial=cómo-hacer; news=anuncio; "
        "noise=clickbait/engagement-bait/promo vacía. useful=true solo si vale la pena "
        "guardarlo para usarlo. Juzga el contenido EN SÍ MISMO.\n\nITEMS:\n"
        + "\n".join(listing)
    )
    raw, prov = llm_chat(env, prompt, temperature=0, max_tokens=4000)
    if not raw:
        log("classify: no LLM response; leaving untagged")
        return {}
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
    m = re.search(r"\[.*\]", raw, re.DOTALL)
    if m:
        raw = m.group(0)
    try:
        arr = json.loads(raw)
    except Exception as e:
        log(f"classify: WARN unparseable JSON from {prov} ({e}); leaving untagged")
        return {}
    out: dict = {}
    for obj in arr:
        try:
            i = int(obj["i"])
            domain = str(obj.get("domain", "otro")).lower()
            if domain not in DOMAINS:
                domain = "otro"
            kind = str(obj.get("kind", "news")).lower()
            if kind not in KIND_RANK:
                kind = "news"
            out[items[i][0].name] = {
                "domain": domain, "kind": kind,
                "useful": bool(obj.get("useful", False)),
                "tool": str(obj.get("tool", "")).strip(),
                "why": str(obj.get("why", "")).strip()}
        except Exception:
            continue
    log(f"classify: tagged {len(out)}/{len(items)} item(s) via {prov}")
    return out


# --------------------------------------------------------------------------- #
# Step 4: move finished captures to processed/, stamping domain tags
# --------------------------------------------------------------------------- #
def _entry(p: Path, meta: dict, body: str, tags: dict) -> dict:
    t = tags.get(p.name, {})
    return {"name": p.name, "platform": meta.get("platform", "?"),
            "title": meta.get("title", ""),
            "url": meta.get("normalized_url", meta.get("url", "")),
            "domain": t.get("domain", meta.get("domain", "otro")),
            "kind": t.get("kind", meta.get("kind", "news")),
            "useful": t.get("useful", str(meta.get("useful", "")).lower() == "true"),
            "tool": t.get("tool", meta.get("tool", "")),
            "why": t.get("why", meta.get("why", ""))}


def _stamp(meta: dict, e: dict) -> None:
    meta["domain"] = e["domain"]
    meta["kind"] = e["kind"]
    meta["useful"] = "true" if e["useful"] else "false"
    if e["tool"]:
        meta["tool"] = e["tool"]
    if e["why"]:
        meta["why"] = e["why"]


def move_finished(tags: dict, dry_run: bool) -> list[dict]:
    moved = []
    for p in sorted(INBOX.glob("*.md")):
        meta, body = parse_md(p)
        if meta.get("status") != "captured":
            continue
        e = _entry(p, meta, body, tags)
        if dry_run:
            log(f"move: WOULD move {p.name} -> processed/ [{e['domain']}/{e['kind']}]")
        else:
            meta["status"] = "processed"
            meta["triaged_at"] = _now_iso()
            _stamp(meta, e)
            write_md(p, meta, body)
            p.rename(PROCESSED / p.name)
        moved.append(e)
    return moved


# --------------------------------------------------------------------------- #
# Step 5: digest (today's view, grouped by domain) + cumulative tools catalog
# --------------------------------------------------------------------------- #
def _digest_block(moved: list[dict], ts: str) -> str:
    useful = [e for e in moved if e["kind"] != "noise"]
    noise = [e for e in moved if e["kind"] == "noise"]
    lines = [f"\n## Triage {ts} — {len(useful)} útil · {len(noise)} ruido\n"]
    for dom in DOMAINS:
        group = [e for e in useful if e["domain"] == dom]
        if not group:
            continue
        group.sort(key=lambda e: -KIND_RANK.get(e["kind"], 0))
        lines.append(f"### {DOMAIN_LABEL[dom]}")
        for e in group:
            name = e["tool"] or e["title"]
            lines.append(f"- {KIND_ICON.get(e['kind'],'•')} **{name}** — {e['why']}".rstrip(" —"))
            lines.append(f"  - {e['url']}")
        lines.append("")
    if noise:
        lines.append(f"<details><summary>🔇 {len(noise)} ruido (colapsado)</summary>\n")
        for e in noise:
            lines.append(f"- {e['title']} — {e['url']}")
        lines.append("\n</details>")
    return "\n".join(lines)


def write_digest(moved: list[dict], dry_run: bool) -> None:
    if not moved:
        log("digest: nothing processed this run; digest unchanged")
        return
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    block = _digest_block(moved, ts)
    if dry_run:
        log(f"digest: WOULD prepend {len(moved)} entries to {DIGEST.name}")
        return
    existing = DIGEST.read_text(encoding="utf-8") if DIGEST.exists() else "# Daily digest\n"
    head, _, rest = existing.partition("\n")
    DIGEST.write_text(f"{head}\n{block}\n{rest}", encoding="utf-8")
    log(f"digest: wrote {len(moved)} entries")


def build_catalog(dry_run: bool) -> None:
    """Cumulative library: scan ALL processed/ items, keep the useful tools &
    resources, group by domain, dedup by tool/title. Rebuilt from scratch so it
    always matches the vault. This is the 'qué podemos usar' artifact."""
    by_domain: dict = {d: {} for d in DOMAINS}
    total = 0
    for p in sorted(PROCESSED.glob("*.md")):
        meta, _ = parse_md(p)
        if str(meta.get("useful", "")).lower() != "true":
            continue
        if meta.get("kind") not in ("tool", "resource"):
            continue
        dom = meta.get("domain", "otro")
        if dom not in by_domain:
            dom = "otro"
        name = meta.get("tool") or meta.get("title", "")
        key = name.lower().strip()
        if not key or key in by_domain[dom]:
            continue
        by_domain[dom][key] = {
            "name": name, "kind": meta.get("kind", "tool"),
            "why": meta.get("why", ""),
            "url": meta.get("normalized_url", meta.get("url", ""))}
        total += 1
    if dry_run:
        log(f"catalog: WOULD write {total} tool(s)/resource(s) to {CATALOG.name}")
        return
    lines = ["# 🧰 Catálogo de herramientas y recursos",
             f"\n_Generado {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} · "
             f"{total} ítems útiles del vault._\n"]
    for dom in DOMAINS:
        entries = sorted(by_domain[dom].values(), key=lambda e: e["name"].lower())
        if not entries:
            continue
        lines.append(f"\n## {DOMAIN_LABEL[dom]}\n")
        for e in entries:
            icon = KIND_ICON.get(e["kind"], "•")
            why = f" — {e['why']}" if e["why"] else ""
            lines.append(f"- {icon} **{e['name']}**{why}  \n  {e['url']}")
    CATALOG.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"catalog: wrote {total} item(s) to {CATALOG.name}")


# --------------------------------------------------------------------------- #
# Step 7: audio cleanup
# --------------------------------------------------------------------------- #
def clean_audio(dry_run: bool) -> None:
    if not MEDIA_DIR.exists():
        return
    cutoff = time.time() - STALE_AUDIO_SECONDS
    removed = 0
    for f in MEDIA_DIR.glob("*"):
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                if not dry_run:
                    f.unlink()
                removed += 1
        except OSError:
            pass
    if removed:
        log(f"audio: {'would clean' if dry_run else 'cleaned'} {removed} stale file(s)")


# --------------------------------------------------------------------------- #
# Step 6: commit (chown back to vault first so the service keeps writing)
# --------------------------------------------------------------------------- #
def commit(label: str, dry_run: bool) -> None:
    if dry_run:
        log("commit: WOULD chown vault:vault + git commit")
        return
    subprocess.run(["chown", "-R", "vault:vault", str(VAULT_DIR)], check=False)
    subprocess.run(["git", "-C", str(VAULT_DIR), "add", "-A"], check=False)
    if subprocess.run(["git", "-C", str(VAULT_DIR), "diff", "--cached", "--quiet"]).returncode == 0:
        log("commit: nothing to commit")
        return
    msg = f"triage: {label} @ {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}"
    subprocess.run(
        ["git", "-C", str(VAULT_DIR),
         "-c", "user.name=Vault Triage", "-c", "user.email=vault@asuka-vps.local",
         "commit", "-q", "-m", msg], check=False)
    log(f"commit: {msg}")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def rescore_processed(dry_run: bool) -> int:
    """One-off: re-classify everything already in processed/ with the current
    scheme, rebuild the digest and the catalog. Idempotent."""
    env = load_env(TRIAGE_ENV)
    items = [(p, *parse_md(p)) for p in sorted(PROCESSED.glob("*.md"))]
    if not items:
        log("rescore: processed/ is empty")
        return 0
    log(f"rescore: {len(items)} processed item(s)")
    tags = classify_items(env, items, dry_run)
    moved = []
    for p, meta, body in items:
        e = _entry(p, meta, body, tags)
        if not dry_run and p.name in tags:
            _stamp(meta, e)
            write_md(p, meta, body)
        moved.append(e)
    if not dry_run:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        DIGEST.write_text(f"# Daily digest\n{_digest_block(moved, ts)}\n", encoding="utf-8")
    build_catalog(dry_run)
    commit(f"rescore {len(moved)} items", dry_run)
    log(f"rescore: done ({len(moved)} items)")
    return len(moved)


def main() -> int:
    ap = argparse.ArgumentParser(description="Vault daily triage (run as root).")
    ap.add_argument("--dry-run", action="store_true",
                    help="show what would happen; no writes, moves, commits or API calls")
    ap.add_argument("--rescore-processed", action="store_true",
                    help="one-off: re-classify processed/ and rebuild digest + catalog")
    args = ap.parse_args()

    if not INBOX.exists():
        log(f"FATAL: inbox not found at {INBOX}")
        return 1
    if args.rescore_processed:
        rescore_processed(args.dry_run)
        return 0

    env = load_env(TRIAGE_ENV)
    log(f"START {'(dry-run) ' if args.dry_run else ''}— {len(list(INBOX.glob('*.md')))} item(s) in inbox")

    retry_failed(args.dry_run)              # step 2
    transcribe_pending(env, args.dry_run)   # step 1
    enrich_flagged(env, args.dry_run)       # step 3 (opt-in: only items with enrich:true)
    # Mechanical only: cheap-LLM classification is mediocre + rate-limited (was the
    # thing that broke). Items move untagged; Opus does classify + CATALOGO.md
    # on-demand. To force an LLM pass manually: triage.py --rescore-processed.
    moved = move_finished({}, args.dry_run)             # step 4 (untagged)
    write_digest(moved, args.dry_run)                   # step 5 (chronological log)
    clean_audio(args.dry_run)                            # step 7
    commit(f"{len(moved)} processed", args.dry_run)      # step 6

    log(f"DONE — {len(moved)} moved to processed/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
