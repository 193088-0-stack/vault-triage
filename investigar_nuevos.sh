#!/usr/bin/env bash
# investigar_nuevos.sh [MAX=20] — investiga capturas con contenido (status captured|processed)
# sin seccion de investigacion, en inbox/ y processed/. Corre via cron cada 15 min con flock:
# el mismo mecanismo hace el backfill historico y los links nuevos. Fail-soft: si agy falla
# (quota/red), la proxima corrida reintenta.
MAX=${1:-20}
n=0
echo "$(date -u '+%F %T') corrida inicia"
for f in /opt/vault/inbox/*.md /opt/vault/processed/*.md; do
  [ -f "$f" ] || continue
  grep -qE '^status: (captured|processed)' "$f" || continue
  grep -q '^## Investigación (Gemini)' "$f" && continue
  /opt/vault-triage/investigar.sh "$f"
  n=$((n+1))
  [ "$n" -ge "$MAX" ] && break
  sleep 10
done
if [ "$n" -gt 0 ]; then
  chown -R vault:vault /opt/vault
  cd /opt/vault && git add -A && git -c user.name=vault-triage -c user.email=triage@vault commit -qm "investigacion: $n items @ $(date -u '+%F %H:%M')" 2>/dev/null
fi
echo "$(date -u '+%F %T') corrida fin: $n investigados"
