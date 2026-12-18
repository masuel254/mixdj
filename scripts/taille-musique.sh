#!/usr/bin/env bash
# Mesure la taille de la musique d'un partage Freebox (dossiers et sous-dossiers).
# Usage : bash taille-musique.sh ['https://xxx.freeboxos.fr:PORT/share/TOKEN/']
# Sans lien, il le retrouve tout seul dans le serveur de mix DJMix (conteneur djmix) de ce serveur.
S="$1"
case "$S" in https://*freeboxos.fr*/share/*) ;; *)
  D=docker; $D ps >/dev/null 2>&1 || D="sudo docker"
  S=$( { $D exec djmix cat /data/analyses.json 2>/dev/null; $D logs djmix 2>&1; } \
      | grep -oE 'https://[a-z0-9-]+\.freeboxos\.fr(:[0-9]+)?/share/[A-Za-z0-9_-]+/' | sort | uniq -c | sort -rn | awk 'NR==1{print $2}')
  [ -n "$S" ] || { echo "❌ Lien de partage introuvable sur ce serveur. Envoie à Claude le résultat de : docker ps"; exit 1; }
  echo "➡ Lien de partage retrouvé sur le serveur.";;
esac
S="${S%/}/"
tot=0; nb=0
taille() { # taille en octets d'un fichier : HEAD, sinon 1er octet + Content-Range
  local t; t=$(curl -sIL -m 30 "$1" | tr -d '\r' | grep -i '^content-length:' | tail -1 | awk '{print $2}')
  if [ -z "$t" ] || [ "$t" = 0 ]; then t=$(curl -sL -m 30 -r 0-0 -D - -o /dev/null "$1" | tr -d '\r' | grep -i '^content-range:' | tail -1 | sed 's#.*/##'); fi
  echo "${t:-0}"
}
lisible() { awk -v o="$1" 'BEGIN{split("o Ko Mo Go To",u," ");i=1;while(o>=1024&&i<5){o/=1024;i++};printf "%.1f %s",o,u[i]}'; }
parcourt() { # $1 = URL du dossier, $2 = nom affiché
  local html d f t s=0 n=0
  html=$(curl -sL -m 60 "$1")
  for f in $(echo "$html" | grep -oiE 'href="[^"]*\.(mp3|m4a|wav|aac|flac|ogg)"' | sed 's/href="//;s/"$//;s/^\.\///' | sort -u); do
    t=$(taille "$1$f"); s=$((s+t)); n=$((n+1))
  done
  [ $n -gt 0 ] && printf '%-40s %5d titres  %s\n' "$2" "$n" "$(lisible $s)"
  tot=$((tot+s)); nb=$((nb+n))
  for d in $(echo "$html" | grep -oE 'href="(\./)?[^"/:?]+/"' | sed 's/href="//;s/^\.\///;s/"$//' | sort -u); do
    case "$d" in ..*|.*) continue;; esac
    parcourt "$1$d" "$(python3 -c 'import sys,urllib.parse;print(urllib.parse.unquote(sys.argv[1]))' "$2$d")"
  done
}
echo "Mesure en cours, ça peut prendre une minute…"
parcourt "$S" "/"
echo "----------------------------------------"
echo "TOTAL : $nb titres, $(lisible $tot)"
