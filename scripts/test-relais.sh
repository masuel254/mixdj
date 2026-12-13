#!/usr/bin/env bash
# Teste le relais DJMix de bout en bout : liste du partage, sous-dossiers, premier MP3, autorisation CORS.
# Usage : bash test-relais.sh 'https://xxx.freeboxos.fr:PORT/share/TOKEN/' ['https://serveur/webhook/djmix-relay']
S="${1:?lien de partage manquant}"; R="${2:-https://$(hostname -f 2>/dev/null)/webhook/djmix-relay}"
enc() { python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1],safe=""))' "$1"; }
get() { curl -s -m 60 -H 'Origin: https://masuel254.github.io' -D /tmp/djh -o /tmp/djb "$R?url=$(enc "$1")"; echo "$(grep -m1 '^HTTP' /tmp/djh | tr -d '\r') | $(wc -c </tmp/djb) octets | $(grep -i '^access-control-allow-origin' /tmp/djh | tr -d '\r')"; }
ok=1
echo "== Racine"; get "$S"
D=$(grep -oE 'href="(\./)?[^"/:?]+/"' /tmp/djb | sed 's/href="//;s/^\.\///;s/"$//' | sort -u)
F=$(grep -oiE 'href="[^"]*\.(mp3|m4a|wav|aac)"' /tmp/djb | sed 's/href="//;s/"$//;s/^\.\///' | head -1)
grep -qi '^access-control-allow-origin' /tmp/djh || { echo "❌ pas d'autorisation CORS"; ok=0; }
[ -s /tmp/djb ] || { echo "❌ réponse vide"; ok=0; }
for d in $D; do echo "== Dossier $d"; get "$S$d"; n=$(grep -ciE 'href="[^"]*\.(mp3|m4a|wav|aac)"' /tmp/djb); echo "   $n fichier(s) audio"; [ -z "$F" ] && F="$d$(grep -oiE 'href="[^"]*\.(mp3|m4a|wav|aac)"' /tmp/djb | head -1 | sed 's/href="//;s/"$//;s/^\.\///')"; done
if [ -n "$F" ]; then echo "== Premier MP3 : $F"; get "$S$F"; [ "$(wc -c </tmp/djb)" -gt 100000 ] || { echo "❌ MP3 trop petit"; ok=0; }; else echo "❌ aucun MP3 trouvé"; ok=0; fi
[ $ok = 1 ] && echo "✅ RELAIS OK" || echo "❌ RELAIS KO"
