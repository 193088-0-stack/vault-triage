#!/usr/bin/env bash
# notificar.sh [--test <archivo.md>] — envia a Enrique por WhatsApp la REPLICA de cada
# link recien investigado, para que el vault se sienta util (no un buzon mudo).
#   Normal: barre inbox/+processed/, y por cada .md que YA tiene investigacion, es RECIENTE
#           (captured_at <48h) y NO fue notificado, arma un mensaje destilado y lo manda.
#           Marca el archivo como notificado (idempotente) y hace commit.
#   --test <f>: manda ese archivo ignorando frescura/marca, y NO lo marca (para probar E2E).
# El #key va en la PRIMERA linea: el adapter de Hermes trunca la cita a ~300 chars y el key
# debe sobrevivir para que vault-decision resuelva el archivo cuando Kique responde citando.
# Fail-soft: si el bridge no responde, lo loguea y reintenta en la proxima corrida.
export PATH="/root/.local/bin:$PATH"
SELF="<YOUR_WHATSAPP_NUMBER>@s.whatsapp.net"
BRIDGE="http://127.0.0.1:3000/send"
LOG=/opt/vault-triage/notificar.log
MAXAGE=172800   # 48h en segundos
now(){ date -u '+%F %T'; }

# sec <archivo> <regex-encabezado> -> cuerpo de esa seccion de la investigacion
sec(){ awk -v pat="$2" '$0 ~ pat {g=1;next} g&&/^\*\*/{exit} g{print}' "$1"; }

# trunc <max> -> colapsa espacios, recorta a <max> pero cerrando en FRASE (.!?) o palabra
trunc(){ tr '\n' ' ' | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//; s/\*//g' \
  | awk -v m="$1" '{
      if(length($0)<=m){print;next}
      s=substr($0,1,m);
      if(match(s,/.*[.!?]/) && RLENGTH>=m*0.55){print substr($0,1,RLENGTH);next}
      sub(/ [^ ]*$/,"",s); print s "…";
    }'; }

send_wa(){ # $1 mensaje
  curl -s -m 15 -X POST "$BRIDGE" -H 'Content-Type: application/json' \
    -d "$(jq -nc --arg c "$SELF" --arg m "$1" '{chatId:$c,message:$m}')" >/dev/null 2>&1
}

build_msg(){ # $1 archivo -> imprime el mensaje de WhatsApp
  local f="$1" title platform key que quien real como riesgos nsrc a
  platform=$(grep -m1 '^platform: ' "$f" | cut -d' ' -f2-)
  title=$(grep -m1 '^title: ' "$f" | cut -d' ' -f2-)
  [ -z "$title" ] && title=$(grep -m1 '^TITULO:' "$f" | cut -d':' -f2- | sed 's/^ //' | cut -c1-70)
  [ -z "$title" ] && { a=$(grep -m1 '^AUTOR:' "$f" | cut -d':' -f2- | sed 's/^ //'); [ -n "$a" ] && title="@$a"; }
  [ -z "$title" ] && title="captura $platform"
  key=$(grep -m1 '^key: ' "$f" | cut -d' ' -f2-)
  que=$(sec "$f" '^[*][*]Qu[eé] es' | trunc 500)
  quien=$(sec "$f" '^[*][*]Qui[eé]n est[aá] detr[aá]s' | trunc 250)
  real=$(sec "$f" '^[*][*]Real vs hype' | trunc 450)
  como=$(sec "$f" '^[*][*]C[oó]mo aprovecharlo' | trunc 550)
  riesgos=$(sec "$f" '^[*][*]Riesgos' | trunc 350)
  nsrc=$(sec "$f" '^[*][*]Fuentes' | grep -cE 'https?://')
  printf '📥 *Vault · nuevo* #%s\n%s · %s\n' "$key" "$title" "$platform"
  [ -n "$que" ]     && printf '\n🔎 *Qué es*\n%s\n' "$que"
  [ -n "$quien" ]   && printf '\n👤 *Quién está detrás*\n%s\n' "$quien"
  [ -n "$real" ]    && printf '\n⚖️ *Real vs hype*\n%s\n' "$real"
  [ -n "$como" ]    && printf '\n🚀 *Para ti*\n%s\n' "$como"
  [ -n "$riesgos" ] && printf '\n⚠️ *Riesgos*\n%s\n' "$riesgos"
  [ "$nsrc" -gt 0 ] && printf '\n📚 %s fuentes en el vault\n' "$nsrc"
  printf '\nResponde citando este mensaje: guardar · profundizar · lo hago · paso.\n'
}

# ---- modo test: un archivo, sin marcar ----
if [ "$1" = "--test" ]; then
  f="$2"
  [ -f "$f" ] || { echo "no existe: $f"; exit 1; }
  grep -q '^## Investigación' "$f" || { echo "sin investigación: $f"; exit 1; }
  MSG=$(build_msg "$f")
  echo "----- mensaje -----"; printf '%s\n' "$MSG"; echo "-------------------"
  echo "longitud: ${#MSG}"
  send_wa "$MSG" && echo "$(now) TEST enviado: $(basename "$f")" | tee -a "$LOG"
  exit 0
fi

# ---- modo normal ----
sent=0; seen=0
echo "$(now) notificar inicia"
for f in /opt/vault/inbox/*.md /opt/vault/processed/*.md; do
  [ -f "$f" ] || continue
  grep -q '^## Investigación' "$f" || continue          # sin réplica que mandar
  grep -q 'vault-notified' "$f" && continue             # ya notificado (idempotente)
  cap=$(grep -m1 '^captured_at: ' "$f" | cut -d' ' -f2-)
  cep=$(date -d "$cap" +%s 2>/dev/null || echo 0)
  [ "$cep" -gt 0 ] || continue
  age=$(( $(date +%s) - cep ))
  [ "$age" -le "$MAXAGE" ] || continue                  # backlog viejo: NO spamear
  seen=$((seen+1))
  MSG=$(build_msg "$f")
  if send_wa "$MSG"; then
    printf '\n<!-- vault-notified %s -->\n' "$(now)" >> "$f"
    chown vault:vault "$f" 2>/dev/null
    sent=$((sent+1)); echo "$(now) NOTIFICADO: $(basename "$f")"
    sleep 3   # no atragantar el bridge
  else
    echo "$(now) FALLO envio (reintenta): $(basename "$f")"
  fi
done
if [ "$sent" -gt 0 ]; then
  cd /opt/vault && git add -A && git -c user.name=vault-notify -c user.email=notify@vault \
    commit -qm "notify: $sent nuevos @ $(date -u '+%F %H:%M')" 2>/dev/null
fi
echo "$(now) notificar fin: $sent/$seen enviados"
