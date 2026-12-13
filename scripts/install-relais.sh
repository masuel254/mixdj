#!/usr/bin/env bash
# Installe et publie le workflow « DJMix relais » dans le n8n (Docker) de ce serveur.
set -e
D=docker; $D ps >/dev/null 2>&1 || D="sudo docker"
C=$($D ps --format '{{.Names}} {{.Image}}' | awk 'tolower($0) ~ /n8n/ && tolower($0) !~ /caddy/ {print $1; exit}')
if [ -z "$C" ]; then echo "❌ Conteneur n8n introuvable. Envoie à Claude le résultat de : $D ps"; exit 1; fi
echo "➡ Conteneur n8n : $C"
curl -fsSL https://raw.githubusercontent.com/masuel254/mixdj/main/n8n/djmix-relais.json | $D exec -i -u node "$C" sh -c 'cat > /tmp/djmix-relais.json'
$D exec -u node "$C" n8n import:workflow --input=/tmp/djmix-relais.json
$D exec -u node "$C" n8n publish:workflow --id=djmixRelais00001
echo "✅ Relais DJMix installé et publié. Attends 30 secondes puis réessaie dans DJMix."
echo "   Si ça ne marche toujours pas dans 1 minute, tape : $D restart $C"
