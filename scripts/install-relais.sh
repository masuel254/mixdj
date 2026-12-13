#!/usr/bin/env bash
# Installe (ou met à jour) et publie le workflow « DJMix relais » dans le n8n (Docker) de ce serveur.
# Usage : bash install-relais.sh ['lien de partage Freebox à tester'] 'adresse du relais'
set -e
D=docker; $D ps >/dev/null 2>&1 || D="sudo docker"
C=$($D ps --format '{{.Names}} {{.Image}}' | awk 'tolower($0) ~ /n8n/ && tolower($0) !~ /caddy/ {print $1; exit}')
if [ -z "$C" ]; then echo "❌ Conteneur n8n introuvable. Envoie à Claude le résultat de : $D ps"; exit 1; fi
echo "➡ Conteneur n8n : $C"
curl -fsSL "https://raw.githubusercontent.com/masuel254/mixdj/main/n8n/djmix-relais.json?t=$(date +%s)" | $D exec -i -u node "$C" sh -c 'cat > /tmp/djmix-relais.json'
$D exec -u node "$C" n8n unpublish:workflow --id=djmixRelais00001 >/dev/null 2>&1 || true
$D exec -u node "$C" n8n import:workflow --input=/tmp/djmix-relais.json 2>&1 | tail -2
$D exec -u node "$C" n8n publish:workflow --id=djmixRelais00001 2>&1 | tail -2
echo "➡ Redémarrage de n8n (20 secondes)…"
$D restart "$C" >/dev/null; sleep 25
echo "✅ Relais DJMix installé et publié."
if [ -n "$1" ]; then
  curl -fsSL "https://raw.githubusercontent.com/masuel254/mixdj/main/scripts/test-relais.sh?t=$(date +%s)" -o /tmp/test-relais.sh
  bash /tmp/test-relais.sh "$1" "$2"
fi
