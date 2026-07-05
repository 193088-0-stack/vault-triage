#!/usr/bin/env python3
"""vault ask — retrieval MECÁNICO sobre el vault procesado, con citas.

Sin LLM a propósito: el juicio lo pone Opus/gordito on-demand (los modelos
baratos del server daban respuestas tibias). Esto localiza los processed/*.md
más relevantes por solapamiento de palabras (con stemming ligero por prefijo)
y devuelve título + cita [archivo.md] + URL + el fragmento real que hizo match.
Instantáneo, gratis, sin dependencias de red.

    ask.py "cómo bajo el costo de tokens de mis agentes?"
    ask.py --k 12 "skills de seguridad para agentes"
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

VAULT_DIR = Path(os.environ.get("VAULT_DIR", "/opt/vault"))
PROCESSED = VAULT_DIR / "processed"
TOP_K = 8

# stoplist ES/EN: retrieval se ancla en palabras de contenido, no en pegamento
STOP = set((
    "the a an of to and or in on for with is are be this that it as at by from "
    "de la el en y a los las un una que con para del por su al lo como mas más "
    "se no si me mi tu te le su sus son ser este esta esto cómo como qué que cual"
).split())


def parse_md(path: Path) -> tuple[dict, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}, ""
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.DOTALL)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta, m.group(2).lstrip("\n")


def tokenize(s: str) -> list[str]:
    return [w for w in re.findall(r"[a-záéíóúñ0-9]+", s.lower())
            if len(w) > 2 and w not in STOP]


def term_match(qt: str, dt: str) -> bool:
    """Match con stemming ligero: igualdad o prefijo compartido >=4 chars.
    Así 'token' casa con 'tokens', 'agent' con 'agente'/'agentes'."""
    if qt == dt:
        return True
    n = min(len(qt), len(dt))
    return n >= 4 and (dt.startswith(qt) or qt.startswith(dt))


def retrieve(query: str, docs: list[tuple], k: int) -> list[tuple]:
    qterms = list(dict.fromkeys(tokenize(query)))  # únicos, orden estable
    if not qterms:
        return []
    scored = []
    for p, meta, body in docs:
        title_terms = tokenize(meta.get("title", ""))
        body_terms = tokenize(body)
        freq = 0
        covered = 0
        for qt in qterms:
            hits = sum(1 for dt in body_terms if term_match(qt, dt))
            in_title = any(term_match(qt, dt) for dt in title_terms)
            if hits or in_title:
                covered += 1
            freq += hits + (3 if in_title else 0)  # boost de título
        if covered:
            # cobertura manda: premia docs que tocan MÁS términos de la pregunta
            score = covered * 100 + freq
            scored.append((score, covered, p, meta, body))
    scored.sort(key=lambda x: -x[0])
    return [(s, p, meta, body) for s, _, p, meta, body in scored[:k]]


def best_snippet(body: str, qterms: list[str], width: int = 320) -> str:
    """Devuelve la mejor 'ventana' del cuerpo alrededor de los términos que hacen match."""
    lines = [ln.strip() for ln in body.splitlines()]
    cand = [ln for ln in lines if ln and not ln.startswith(("#", "![", "|", "http", "---"))]
    best, best_score = "", 0
    for ln in cand:
        lt = tokenize(ln)
        sc = sum(1 for qt in qterms for dt in lt if term_match(qt, dt))
        if sc > best_score:
            best, best_score = ln, sc
    if not best:
        best = next((ln for ln in cand), "")
    return (best[:width] + " …") if len(best) > width else best


def main() -> int:
    args = sys.argv[1:]
    k = TOP_K
    if args and args[0] == "--k" and len(args) >= 2:
        try:
            k = max(1, int(args[1]))
            args = args[2:]
        except ValueError:
            pass
    query = " ".join(args).strip()
    if not query:
        print('uso: ask.py [--k N] "<pregunta>"')
        return 1

    docs = [(p, *parse_md(p)) for p in sorted(PROCESSED.glob("*.md"))]
    if not docs:
        print("El vault procesado está vacío.")
        return 0
    hits = retrieve(query, docs, k)
    if not hits:
        print("No encontré nada relevante en el vault.")
        return 0

    qterms = list(dict.fromkeys(tokenize(query)))
    print(f'# vault ask (mecánico) — "{query}"  ·  {len(hits)} fuentes\n')
    for score, p, meta, body in hits:
        title = meta.get("title", "(sin título)")
        url = meta.get("url", "") or meta.get("normalized_url", "")
        snip = best_snippet(body, qterms)
        print(f"- **{title}**  [{p.name}]")
        if url:
            print(f"  {url}")
        if snip:
            print(f"  › {snip}")
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
