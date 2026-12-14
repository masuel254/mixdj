#!/usr/bin/env bash
# Liste les MP3 de la Freebox dont le nom risque de poser problème, teste leur téléchargement par le relais n8n
# et propose un nouveau nom. Usage : bash noms-a-risque.sh 'https://ton-serveur' 'lien de partage Freebox' [tout]
# « tout » : teste aussi les titres aux noms simples (plus long).
set -e
HOST="${1:?adresse du serveur manquante}"; HOST="${HOST%/}"
SHARE="${2:?lien de partage manquant}"
D=docker; $D ps >/dev/null 2>&1 || D="sudo docker"
$D ps --format '{{.Names}}' | grep -qx djmix || { echo "❌ Le serveur DJMix ne tourne pas : relance d'abord install-serveur.sh"; exit 1; }
echo "➡ Lecture de la liste des titres sur la Freebox, puis test des noms à risque par le relais…"
$D exec -i djmix python3 - "$HOST/webhook/djmix-relay" "$SHARE" "${3:-}" <<'PY'
import sys, re, unicodedata, urllib.parse, urllib.request
sys.path.insert(0, '/app')
import djmix_server as s
relay, share, tout = sys.argv[1], sys.argv[2], sys.argv[3] == 'tout'
SAFE = re.compile(r"^[A-Za-z0-9 ._()'-]+$")

def risques(nom):
    base = nom.rsplit('.', 1)[0]
    r = []
    if len(nom) > 60:
        r.append(f'nom long ({len(nom)} caractères)')
    bad = sorted(set(c for c in base if not SAFE.match(c)))
    if bad:
        r.append('caractères spéciaux : ' + ' '.join(bad))
    return r

def propose(nom):
    base, ext = (nom.rsplit('.', 1) + ['mp3'])[:2]
    t = unicodedata.normalize('NFD', base).encode('ascii', 'ignore').decode()
    t = re.sub(r'[&+]', ' and ', t)
    t = re.sub(r"[^A-Za-z0-9 ()'-]+", ' ', t)
    t = re.sub(r'\s+', ' ', t).strip(' -')
    if len(t) > 55:
        t = t[:55].rsplit(' ', 1)[0]
    return t + '.' + ext.lower()

def test(url):
    try:
        with urllib.request.urlopen(relay + '?url=' + urllib.parse.quote(url, safe=''), timeout=120) as r:
            b = r.read(4096)
            ct = r.headers.get('Content-Type', '')
    except Exception as e:  # noqa
        return 'ÉCHEC (' + str(e)[:60] + ')'
    if b[:3] == b'ID3' or (len(b) > 1 and b[0] == 0xFF and (b[1] & 0xE0) == 0xE0):
        return 'ok'
    return 'ÉCHEC (le relais renvoie ' + (ct or 'autre chose') + ' : ' + b[:60].decode('utf-8', 'replace').replace('\n', ' ') + ')'

items = s.list_share(share)
print(f'   {len(items)} titres trouvés')
pb = 0
for nom, url, dossier in items:
    r = risques(nom)
    if not r and not tout:
        continue
    res = test(url)
    if not r and res == 'ok':
        continue
    pb += 1
    print()
    print(('❌ ' if res != 'ok' else '⚠️  ') + (dossier + ' / ' if dossier else '') + nom)
    if r:
        print('     risque : ' + ', '.join(r))
    print('     relais : ' + res)
    if r:
        print('     nom conseillé : ' + propose(nom))
    else:
        print('     le nom est bon : c\'est le fichier lui-même qui pose problème (copie abîmée ?), recopie-le sur la Freebox')
print()
print(f'✅ Terminé : {pb} titre(s) à regarder' if pb else '✅ Aucun nom à risque trouvé')
PY
