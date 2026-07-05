#!/usr/bin/env bash
# Empuja el vault y los scripts de triage a sus repos privados de GitHub (deploy keys).
log(){ echo "$(date -u '+%F %T') $*"; }
cd /opt/vault 2>/dev/null && {
  git add -A
  git diff --cached --quiet || git -c user.name=asuka -c user.email=vault@asuka commit -qm "backup: $(date -u '+%F %H:%M')"
  git push -q origin main 2>&1 | tail -1
  log "vault push: $(git rev-parse --short HEAD)"
}
cd /opt/vault-triage 2>/dev/null && {
  git add .gitignore *.sh *.py 2>/dev/null
  git diff --cached --quiet || git -c user.name=asuka -c user.email=vault@asuka commit -qm "scripts: $(date -u '+%F %H:%M')"
  git push -q origin main 2>&1 | tail -1
  log "triage push: $(git rev-parse --short HEAD)"
}
