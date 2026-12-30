#!/usr/bin/env bash
# Installe le serveur de mix DJMix (Docker) derrière le Caddy existant, sur /djmix/.
# Mise à jour simple : bash install-serveur.sh   (adresse retrouvée toute seule, puis test de l'IA)
# Usage complet : bash install-serveur.sh 'https://ton-serveur' ['lien de partage Freebox pour le test'] [test]
# Sans « test » : test rapide (4 titres). Avec « test » : le Mix IA écoute tout le dossier.
set -e
HOST="${1:-}"; HOST="${HOST%/}"
D=docker; $D ps >/dev/null 2>&1 || D="sudo docker"
RAW="${DJMIX_RAW:-https://raw.githubusercontent.com/masuel254/mixdj/main}"  # DJMIX_RAW : tester une version avant publication
CADDY=$($D ps --format '{{.Names}} {{.Image}}' | awk 'tolower($0) ~ /caddy/ {print $1; exit}')
[ -n "$CADDY" ] || { echo "❌ Conteneur Caddy introuvable. Envoie à Claude : $D ps"; exit 1; }
NET=$($D inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$CADDY" | awk '{print $1}')
CF=$($D inspect -f '{{range .Mounts}}{{if eq .Destination "/etc/caddy/Caddyfile"}}{{.Source}}{{end}}{{end}}' "$CADDY")
if [ -z "$CF" ]; then DIR=$($D inspect -f '{{range .Mounts}}{{if eq .Destination "/etc/caddy"}}{{.Source}}{{end}}{{end}}' "$CADDY"); [ -n "$DIR" ] && CF="$DIR/Caddyfile"; fi
[ -n "$CF" ] && sudo test -f "$CF" || { echo "❌ Caddyfile introuvable. Envoie à Claude : $D inspect $CADDY | grep -A3 Mounts"; exit 1; }
if [ -z "$HOST" ]; then  # adresse retrouvée dans la config Caddy (la ligne du site juste avant /djmix/)
  HOST=$(sudo grep -B1 'handle_path /djmix/\*' "$CF" | head -1 | sed 's/{[[:space:]]*$//' | tr ',' ' ' | awk '{print $1}')
  case "$HOST" in http*) ;; *.*) HOST="https://$HOST" ;; *) echo "❌ Adresse du serveur introuvable : ajoute-la à la fin de la commande (https://…)"; exit 1 ;; esac
fi
echo "➡ Caddy : $CADDY  réseau : $NET  config : $CF"

echo "➡ Construction du serveur DJMix (1 à 3 minutes la première fois)…"
W=$(mktemp -d)
curl -fsSL "$RAW/server/Dockerfile?t=$(date +%s)" -o "$W/Dockerfile"
curl -fsSL "$RAW/server/djmix_server.py?t=$(date +%s)" -o "$W/djmix_server.py"
$D build -q -t djmix-server "$W" >/dev/null
OLD=$($D logs djmix 2>&1 | grep -E 'IA (Groq|Gemini) indisponible' | tail -3 || true)
[ -n "$OLD" ] && { echo "➡ Dernières pannes de l'IA (avant mise à jour) :"; echo "$OLD" | cut -c1-400; }
# clés gratuites des IA du Mix IA : demandées tant qu'elles manquent, saisie masquée, gardées seulement sur ce serveur
KF="$HOME/.djmix-ia"
code() { curl -s -o /dev/null -w '%{http_code}' -m 15 -H "Authorization: Bearer $1" "$2" || true; }
cle() {  # cle Nom VARIABLE adresse-de-test page-des-clés
  local K C
  K=$(sed -n "s/^$2=//p" "$KF" 2>/dev/null | head -1 || true)
  if [ -n "$K" ]; then
    [ "$(code "$K" "$3")" = "401" ] || return 0
    echo "⚠️ Ta clé $1 n'est plus valable : crée-en une sur $4"
  fi
  (: < /dev/tty) 2>/dev/null || return 0
  echo "➡ Clé gratuite $1 ($4) : colle-la (elle ne s'affiche pas) puis Entrée. Juste Entrée pour passer :"
  read -r -s K < /dev/tty || K=""
  echo
  K=$(printf '%s' "$K" | tr -d '[:space:]')
  [ -n "$K" ] || { echo "   $1 : passé"; return 0; }
  C=$(code "$K" "$3")
  if [ "$C" = "200" ]; then
    (umask 077; { grep -v "^$2=" "$KF" 2>/dev/null || true; printf '%s=%s\n' "$2" "$K"; } > "$KF.new"; mv "$KF.new" "$KF")
    echo "✅ Clé $1 valide, gardée sur ton serveur"
  else echo "⚠️ $1 refuse cette clé (code $C) : on continue sans"; fi
}
cle Groq DJMIX_GROQ_KEY https://api.groq.com/openai/v1/models https://console.groq.com/keys
# Mistral retiré (offre payante) : on efface la clé si elle avait été enregistrée
if grep -q '^DJMIX_MISTRAL_KEY=' "$KF" 2>/dev/null; then sed -i '/^DJMIX_MISTRAL_KEY=/d' "$KF"; echo "✅ Clé Mistral effacée de ton serveur"; fi
ENVF=""; [ -s "$KF" ] && ENVF="--env-file $KF"
# les analyses des titres sont gardées dans un volume : après une mise à jour, seuls les nouveaux titres sont écoutés
$D rm -f djmix >/dev/null 2>&1 || true
$D run -d --name djmix --restart unless-stopped --network "$NET" -v djmix-data:/data -e DJMIX_CACHE=/data $ENVF djmix-server >/dev/null
echo "✅ Serveur DJMix lancé"

if ! sudo grep -q 'handle_path /djmix/\*' "$CF"; then
  sudo cp "$CF" "$CF.avant-djmix"
  sudo python3 - "$CF" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read(); lines = s.split('\n')
for i, l in enumerate(lines):
    if re.match(r'^\S.*\{\s*$', l) and l.strip() != '{':
        lines.insert(i + 1, '\thandle_path /djmix/* {\n\t\treverse_proxy djmix:8080\n\t}')
        break
else:
    sys.exit('bloc du site introuvable')
f = open(p, 'r+'); f.seek(0); f.write('\n'.join(lines)); f.truncate(); f.close()
PY
  if ! $D exec "$CADDY" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1; then
    sudo sh -c "cat '$CF.avant-djmix' > '$CF'"; echo "❌ Config Caddy refusée, remise en état. Envoie à Claude : sudo cat $CF"; exit 1
  fi
  $D exec -w /etc/caddy "$CADDY" caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1
  echo "✅ Caddy : /djmix/ ajouté (sauvegarde : $CF.avant-djmix)"
else
  echo "✅ Caddy : /djmix/ déjà en place"
fi

sleep 3
H=$(curl -s -m 10 "$HOST/djmix/api/health")
echo "➡ Santé : $H"
echo "$H" | grep -q '"ok": true' || { echo "❌ Le serveur ne répond pas sur $HOST/djmix/"; $D logs --tail 20 djmix; exit 1; }
echo "$H" | grep -q '"mp3"' && echo "✅ MP3 gardés sur le VPS : $(echo "$H" | python3 -c 'import sys,json;j=json.load(sys.stdin);print(j["mp3"], "titres,", j["mp3_mo"], "Mo")') · place libre : $(df -h / | awk 'NR==2{print $4}')"

echo "➡ Test de l'IA avec une playlist de 66 titres (jusqu'à 4 minutes)…"
if $D exec djmix python3 /app/djmix_server.py testia; then echo "✅ IA OK : relance Mix IA dans l'appli"; else echo "⚠️ L'IA ne répond pas : copie ces lignes à Claude"; fi

if [ -n "$2" ]; then
  echo "➡ Test d'un vrai mix (40 secondes)…"
  S=$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1],safe=""))' "$2")
  curl -s -m 20 "$HOST/djmix/api/start?share=$S&beats=16" >/dev/null
  for i in $(seq 1 40); do sleep 1; ST=$(curl -s -m 10 "$HOST/djmix/api/status"); echo "$ST" | grep -q '"ready": true' && break; echo "$ST" | grep -q '"erreur"' && break; done
  echo "➡ État : $ST"
  ID=$(echo "$ST" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("id",""))')
  M=$(curl -s -m 10 "$HOST/djmix/live/$ID/index.m3u8")
  N=$(echo "$M" | grep -c '\.ts' || true)
  curl -s -m 10 "$HOST/djmix/api/stop" >/dev/null
  if [ "$N" -gt 0 ]; then echo "✅ SERVEUR OK : le flux audio est produit ($N morceaux de 2 s)"; else echo "❌ pas de flux produit"; $D logs --tail 20 djmix; exit 1; fi
  if [ "$3" = "test" ]; then LIM=""; echo "➡ Test complet du Mix IA : le serveur écoute tous tes titres (déjà écoutés = immédiat)…"
  else LIM="&limit=4"; echo "➡ Test rapide du Mix IA sur 4 titres (ajoute « test » à la fin de la commande pour tout tester)…"; fi
  for i in $(seq 1 60); do
    A=$(curl -s -m 20 "$HOST/djmix/api/aimix?share=$S$LIM")
    echo "$A" | grep -q '"state": "prêt"' && break
    echo "$A" | grep -q '"state": "erreur"' && break
    [ $((i % 3)) -eq 0 ] && echo "$A" | python3 -c 'import sys,json;j=json.load(sys.stdin);print("   …", j.get("done"), "/", j.get("total"), "titres écoutés")'
    sleep 5
  done
  echo "$A" | python3 -c '
import sys, json
j = json.load(sys.stdin)
if j.get("state") != "prêt":
    print("❌ Mix IA :", j.get("state"), j.get("error", "")); sys.exit(1)
t = j["tracks"]
print("✅ MIX IA OK :", len(t), "titres, ordre", ("choisi par l IA " + j.get("ia_name", "")) if j.get("by") == "ia" else "calculé (sans IA)")
for l in j.get("journal", []):
    print("    IA", l)
print("   ", j.get("story", ""))
for x in t[:5]:
    print("    ", x["name"].rsplit(".", 1)[0][:40], "|", x["bpm"], "BPM |", x.get("key"), x.get("camelot"), "|", x.get("style") or "-")
'
fi
