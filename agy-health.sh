#!/usr/bin/env bash
# agy-health.sh — mantiene agy "siempre abierto" sin que Enrique tenga que entrar al VPS.
#   1) Cada corrida pinga a agy con un token minimo => refresca la sesion (keep-warm).
#   2) SOLO si detecta perdida real de login (no cuota 429), avisa por WhatsApp a Enrique
#      para que corra `agy` una vez. La cuota 429 es transitoria y se ignora.
# El aviso es idempotente: marca un flag y no re-spamea (re-avisa como mucho cada 6h).
# Al recuperar (OK) limpia el flag para permitir avisos futuros.
export PATH="/root/.local/bin:$PATH"
SELF="<YOUR_WHATSAPP_NUMBER>@s.whatsapp.net"
BRIDGE="http://127.0.0.1:3000/send"
FLAG=/run/agy-health.alerted
LOG=/opt/vault-triage/agy-health.log
now(){ date -u '+%F %T'; }

send_wa(){
  # $1 = mensaje. Falla-suave: si el bridge no responde, solo lo loguea.
  curl -s -m 12 -X POST "$BRIDGE" -H 'Content-Type: application/json' \
    -d "$(jq -nc --arg c "$SELF" --arg m "$1" '{chatId:$c,message:$m}')" >/dev/null 2>&1
}

OUT=$(timeout -k 15 90 agy -p 'responde solo con la palabra: OK' 2>&1)

if printf '%s' "$OUT" | grep -qiE 'not logged in|no.?logged|log ?in to antigravity|not authenticated|please (log|sign) ?in|re-?auth'; then
  # Perdida real de sesion. Avisar (con anti-spam de 6h).
  if [ ! -f "$FLAG" ] || find "$FLAG" -mmin +360 2>/dev/null | grep -q .; then
    MSG=$'⚠️ *Vault · agy se desconectó*\nagy perdió la sesión de Google y por ahora no puede investigar tus links.\nEntra al VPS y corre una vez:  agy\n(te pedirá re-login y queda listo).\nMientras tanto sigo guardando todo; lo investigo en cuanto vuelva.'
    send_wa "$MSG"
    touch "$FLAG"
    echo "$(now) ALERTA WhatsApp enviada (agy sin login)" >> "$LOG"
  else
    echo "$(now) sin login (ya avisado <6h, silencio)" >> "$LOG"
  fi
elif printf '%s' "$OUT" | grep -qiE '429|RESOURCE_EXHAUSTED|quota|exhausted'; then
  echo "$(now) cuota 429 (transitorio, no aviso)" >> "$LOG"
  rm -f "$FLAG"
elif printf '%s' "$OUT" | grep -qi 'OK'; then
  echo "$(now) OK (token warm)" >> "$LOG"
  # Si venia de una alerta, avisar recuperacion y limpiar flag.
  if [ -f "$FLAG" ]; then
    send_wa $'✅ *Vault · agy volvió*\nagy ya está investigando de nuevo. Retomo tus links pendientes.'
    echo "$(now) recuperado, aviso enviado" >> "$LOG"
  fi
  rm -f "$FLAG"
else
  echo "$(now) respuesta rara: $(printf '%s' "$OUT" | tr '\n' ' ' | head -c 140)" >> "$LOG"
fi
