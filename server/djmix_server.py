#!/usr/bin/env python3
"""DJMix serveur : mixe les MP3 d'un partage Freebox et diffuse le mix en HLS (lisible en AirPlay).

API (préfixe retiré par Caddy) :
  GET /api/health
  GET /api/start?share=URL&folder=NOM&shuffle=0|1&style=smart|mix|fade|filter|echo|roll|riser|cut|brake|spin&beats=16|32|64
  GET /api/next     -> enchaîne tout de suite sur le titre suivant
  GET /api/stop
  GET /api/status
  GET /live/<id>/index.m3u8 (+ segments)
"""
import contextlib, hashlib, html as html_mod, json, os, random, re, shutil, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from scipy.signal import butter, lfilter, sosfilt, sosfilt_zi

SR = 44100
ROOT = os.environ.get('DJMIX_DIR', '/tmp/djmix')
LEAD = float(os.environ.get('DJMIX_LEAD', '6'))          # secondes d'avance sur le temps réel
ALLOW_ANY = os.environ.get('DJMIX_ALLOW_ANY') == '1'     # tests locaux uniquement
AUDIO = re.compile(r'\.(mp3|m4a|aac|wav|ogg|flac)$', re.I)


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


def share_ok(u):
    p = urllib.parse.urlparse(u)
    if ALLOW_ANY:
        return p.scheme in ('http', 'https')
    return p.scheme == 'https' and (p.hostname or '').endswith('.freeboxos.fr') and p.path.startswith('/share/') and '..' not in p.path


def fetch(u, timeout=60):
    u = urllib.parse.quote(u, safe=":/%?=&#+@,;!$()*~")  # apostrophes, espaces, accents encodés proprement
    req = urllib.request.Request(u, headers={'User-Agent': 'DJMix'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------------------------------------------------------------- playlists Spotify (liste des titres seulement)
SPOTIFY_EMBED = os.environ.get('DJMIX_SPOTIFY_EMBED', 'https://open.spotify.com/embed/playlist/')
SPCACHE = {}


def spotify_id(u):
    m = re.search(r'playlist[/:]([A-Za-z0-9]{16,40})', u or '')
    return m.group(1) if m else ''


def spotify_playlist(u, fresh=False):
    """Lit une playlist Spotify publique depuis sa page « embed » : nom + [{t: titre, a: artiste, d: secondes}]."""
    pid = spotify_id(u)
    if not pid:
        raise ValueError('lien de playlist Spotify non reconnu')
    c = SPCACHE.get(pid)
    if c and not fresh and time.time() - c[0] < 600:
        return c[1]
    req = urllib.request.Request(SPOTIFY_EMBED + pid, headers={
        'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1',
        'Accept-Language': 'fr-FR,fr;q=0.9'})
    with urllib.request.urlopen(req, timeout=30) as r:
        html = r.read().decode('utf-8', 'replace')
    found = None
    for m in re.finditer(r'<script[^>]*type="application/json"[^>]*>(.*?)</script>', html, re.S):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        stack = [data]
        while stack and found is None:
            o = stack.pop()
            if isinstance(o, dict):
                if isinstance(o.get('trackList'), list) and o['trackList']:
                    found = o
                    break
                stack.extend(o.values())
            elif isinstance(o, list):
                stack.extend(o)
        if found:
            break
    if not found:
        raise ValueError('playlist introuvable (elle doit être publique)')
    items = []
    for x in found['trackList']:
        if not isinstance(x, dict):
            continue
        t = x.get('title') or x.get('name') or ''
        a = x.get('subtitle') or ', '.join(v.get('name', '') for v in x.get('artists', []) if isinstance(v, dict))
        d = x.get('duration') or x.get('duration_ms') or 0
        if t:
            items.append({'t': str(t)[:200], 'a': str(a)[:200], 'd': round(d / 1000) if d else 0})
    out = {'id': pid, 'name': str(found.get('name') or found.get('title') or 'Playlist Spotify')[:120], 'items': items}
    SPCACHE[pid] = (time.time(), out)
    return out


# ---------------------------------------------------------------- liste des titres
def list_share(share, folder=''):
    """Parcourt le partage (3 niveaux). Retourne [(nom, url, dossier)]."""
    root = urllib.parse.urlparse(share)
    out, seen = {}, set()

    def crawl(url, fname, depth):
        if url in seen:
            return
        seen.add(url)
        html = fetch(url, 30).decode('utf-8', 'replace')
        for href in re.findall(r'href="([^"]+)"', html):
            href = html_mod.unescape(href)  # la Freebox écrit ' en &#39; (et & en &amp;) dans ses liens
            u = urllib.parse.urljoin(url, href)
            pu = urllib.parse.urlparse(u)
            if pu.netloc != root.netloc or not pu.path.startswith(root.path):
                continue
            last = urllib.parse.unquote(pu.path.rstrip('/').split('/')[-1])
            if pu.path.endswith('/') and len(pu.path) > len(urllib.parse.urlparse(url).path) and depth < 3:
                crawl(u, last, depth + 1)
            elif AUDIO.search(last):
                out.setdefault(last, (last, u, fname))

    top = share if share.endswith('/') else share + '/'
    if folder:  # un seul dossier : on ne lit que lui (bien plus rapide qu'un tour de toute la Freebox)
        try:
            crawl(top + urllib.parse.quote(folder) + '/', folder, 1)
        except Exception as e:  # noqa
            log('dossier direct impossible, tour complet', folder, e)
    if not out:
        crawl(top, '', 0)
    items = list(out.values())
    base = lambda n: re.sub(r'\.[^.]+$', '', n).strip().lower()
    names = {base(n) for n, _, _ in items}
    items = [it for it in items if not (re.sub(r'\s*(\(\d+\)|\d|copie|copy)$', '', base(it[0])).strip() != base(it[0])
                                         and re.sub(r'\s*(\(\d+\)|\d|copie|copy)$', '', base(it[0])).strip() in names)]
    if folder:
        items = [it for it in items if it[2] == folder]
    items.sort(key=lambda it: it[0].lower())
    return items


# ---------------------------------------------------------------- décodage + analyse
def decode(path, tempo=1.0):
    af = ['-af', f'atempo={tempo:.5f}'] if abs(tempo - 1) > 0.002 else []
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', path, *af, '-f', 'f32le', '-ac', '2', '-ar', str(SR), '-'],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).copy()


def analyse(x):
    n = len(x)
    mono = x.mean(axis=1)
    a = np.abs(x).max(axis=1)
    nz = np.nonzero(a > 0.02)[0]
    s0, s1 = (nz[0], nz[-1]) if len(nz) else (0, n - 1)
    start, end = s0 / SR, (s1 + 1) / SR
    win = int(SR * 0.25)
    nw = n // win
    if nw > 8:
        rms = np.sqrt((mono[:nw * win].reshape(nw, win) ** 2).mean(axis=1))
        loud = np.percentile(rms, 90)
        if loud > 0:
            idx = np.nonzero(rms >= loud * 0.12)[0]
            idx2 = np.nonzero(rms >= loud * 0.05)[0]
            if len(idx) and len(idx2):
                e2, s2 = (idx[-1] + 1) * win / SR, idx2[0] * win / SR
                if e2 - max(start, s2) > 20:
                    end, start = min(end, e2), max(start, s2)
    none = dict(bpm=0.0, start=start, end=end, beat=start, db=start, nbar=0, intro=0, outro=0,
                outroAt=end, drop=start, breaks=[], energy=0.0)
    # BPM approximatif sur 90 s au milieu
    hop = 512
    fr = SR / hop
    a0 = max(start, min(end - 60, start + (end - start) / 2 - 45))
    seg = mono[int(a0 * SR):int(min(end, a0 + 90) * SR)]
    frames = len(seg) // hop
    if frames < fr * 8:
        return none
    low = sosfilt(butter(2, 150, 'low', fs=SR, output='sos'), seg)
    env = np.log(1e-6 + (low[:frames * hop].reshape(frames, hop) ** 2).sum(axis=1))
    on = np.maximum(0, np.diff(env, prepend=env[0]))
    on -= on.mean()
    lags = np.arange(int(fr * 60 / 185), int(np.ceil(fr * 60 / 70)) + 2)
    sc = np.array([np.dot(on[l:], on[:-l]) / (frames - l) for l in lags])
    bpms = 60 * fr / lags
    w = np.exp(-0.5 * (np.log2(bpms / 125) / 0.9) ** 2)
    i = int(np.argmax((sc * w)[:-1]))
    y0, y1, y2 = sc[max(0, i - 1)], sc[i], sc[i + 1]
    den = y0 - 2 * y1 + y2
    dl = 0.5 * (y0 - y2) / den if den else 0
    bpm = 60 * fr / (lags[i] + max(-0.5, min(0.5, dl)))
    # affinage sur tout le morceau (trames de 5 ms) : tempo au centième, temps calés sur l'attaque
    h2 = int(round(SR * 0.005))
    f0 = int(start * SR)
    nf = (int(min(n, end * SR)) - f0) // h2
    ev = np.log(1e-6 + (mono[f0:f0 + nf * h2].reshape(nf, h2) ** 2).sum(axis=1))
    od = np.zeros(nf + 1)
    od[2:nf] = np.maximum(0, ev[2:] - ev[:-2])
    best, bb, bph = -1.0, bpm, 0.0
    for cand in np.arange(bpm - 0.8, bpm + 0.8, 0.02):
        per = 60 / cand / (h2 / SR)
        nbt = int(nf / per)
        if nbt < 8:
            continue
        ph = np.arange(0, int(per))[:, None]
        idx = np.minimum(np.round(ph + np.arange(nbt)[None, :] * per).astype(int), nf)
        s = od[idx].sum(axis=1)
        k = int(np.argmax(s))
        if s[k] > best:
            best, bb, bph = float(s[k]), cand, float(k)
    bpm = round(float(bb), 2)
    T = 60 / bpm
    beat = start + bph * h2 / SR
    beat -= np.floor((beat - start) / T) * T
    info = dict(bpm=bpm, start=float(start), end=float(end), beat=float(beat))
    info.update(structure(x, bpm, float(beat), float(start), float(end)))
    return info


def structure(x, bpm, beat, start, end):
    """1er temps des mesures, intro (avant l'entrée de la basse), pauses, drop, outro, énergie."""
    none = dict(db=beat, nbar=0, intro=0, outro=0, outroAt=end, drop=beat, breaks=[], energy=0.0)
    T = 60 / bpm
    nb = int((end - beat) / T)
    if nb < 32:
        return none
    mono = x.mean(axis=1)
    lowf = sosfilt(butter(2, 120, 'low', fs=SR, output='sos'), mono)
    lowE, fullE = np.zeros(nb), np.zeros(nb)
    for b in range(nb):
        s0 = int((beat + b * T) * SR)
        s1 = min(len(mono), int((beat + (b + 1) * T) * SR))
        sm = s0 + int((s1 - s0) * 0.45)
        lowE[b] = np.sqrt(np.mean(lowf[sm:s1] ** 2)) if s1 > sm else 0
        fullE[b] = np.sqrt(np.mean(mono[s0:s1] ** 2)) if s1 > s0 else 0
    lg = lambda v: np.log(1e-4 + v)
    dif = np.abs(np.diff(lg(lowE), prepend=lg(lowE[0]))) + 0.5 * np.abs(np.diff(lg(fullE), prepend=lg(fullE[0])))
    d = int(np.argmax([np.sum(dif[o + 4::4] ** 2) for o in range(4)]))
    nbar = (nb - d) // 4
    bl = lowE[d:d + nbar * 4].reshape(nbar, 4).mean(axis=1)
    bf = fullE[d:d + nbar * 4].reshape(nbar, 4).mean(axis=1)
    refL, refF = np.percentile(bl, 85), np.percentile(bf, 85)
    full = bl >= refL * 0.45
    db = beat + d * T
    B = 4 * T
    if not full.any():
        return dict(none, db=db, nbar=nbar, energy=float(refF))
    first = int(np.argmax(full))
    last = int(nbar - 1 - np.argmax(full[::-1]))
    breaks = []
    i = first
    while i <= last:
        if bl[i] < refL * 0.35:
            j = i
            while j <= last and bl[j] < refL * 0.45:
                j += 1
            if j - i >= 4:
                breaks.append([db + i * B, db + j * B])
            i = j
        i += 1
    return dict(db=db, nbar=nbar, intro=min(64, first), outro=nbar - last - 1, outroAt=db + (last + 1) * B,
                drop=db + first * B, breaks=breaks, energy=float(refF))


def scale_info(info, r):
    out = dict(info)
    out['bpm'] = info['bpm'] * r
    for k in ('start', 'end', 'beat', 'db', 'outroAt', 'drop'):
        out[k] = info[k] / r
    out['breaks'] = [[a / r, b / r] for a, b in info['breaks']]
    return out


class Track:
    def __init__(self, name, url, folder):
        self.name, self.url, self.folder = name, url, folder
        self.x = None
        self.info = None
        self.tempo = 1.0

    @property
    def title(self):
        return re.sub(r'\.[^.]+$', '', self.name)

    def load(self, target_bpm, tmpdir):
        path = get_file(self.url, live=True)  # gardé sur le VPS : une seule lecture sur la Freebox
        x = decode(path)
        info = analyse(x)
        r = 1.0
        if target_bpm and info['bpm'] and bpm_match(target_bpm, info['bpm']) <= 0.08:
            b = info['bpm']
            if target_bpm / b > 1.5:
                b *= 2
            elif b / target_bpm > 1.5:
                b /= 2
            r = target_bpm / b
        if abs(r - 1) > 0.002:
            x = decode(path, r)
            info = scale_info(info, r)
        else:
            r = 1.0
        # volume égalisé : chaque titre ramené au même niveau sonore
        g = min(2.8, max(0.35, LOUD_TARGET / info['energy'])) if info.get('energy', 0) > 0.005 else 1.0
        if abs(g - 1) > 0.02:
            x *= np.float32(g)
        self.x, self.info, self.tempo = x, info, r
        log('chargé', self.title, f"{self.info['bpm']:.2f} BPM", f'x{self.tempo:.3f}',
            f"intro {self.info['intro']} outro {self.info['outro']} mesures")
        return self


LOUD_TARGET = 0.2


def limit(y):
    """Limiteur doux : rien ne change sous 0,85, au-dessus le son est arrondi au lieu de saturer."""
    a = np.abs(y)
    over = a > 0.85
    if over.any():
        y = y.copy()
        y[over] = np.sign(y[over]) * (0.85 + 0.15 * np.tanh((a[over] - 0.85) / 0.15))
    return y


def add_tease(cur, nt, pl, p):
    """« Vocal tease » : 8 mesures avant l'enchaînement, 2 mesures du refrain du suivant (filtrées sur les voix,
    avec un petit écho) sont ajoutées par-dessus le titre en cours. Seulement si les tonalités vont ensemble."""
    a, b = cur.info, nt.info
    if cam_dist(a.get('camelot'), b.get('camelot')) > 1 or bpm_match(a['bpm'], b['bpm']) > 0.02:
        return False
    beat = pl['T']
    B = int(round(4 * beat * SR))
    ta = int(pl['at'] * SR) - 8 * B
    if ta <= p:
        return False
    BT = 4 * 60 / b['bpm']
    dur = len(nt.x) / SR
    s0 = b['drop'] + 8 * BT if b.get('drop') else b.get('db', 0) + round((dur / 2 - b.get('db', 0)) / BT) * BT
    i0 = int(s0 * SR)
    n = 2 * B
    if i0 + n > len(nt.x):
        i0 = max(0, len(nt.x) // 2)
    seg = nt.x[i0:i0 + n].astype(np.float32)
    seg = sosfilt(butter(4, [280, 3800], btype='band', fs=SR, output='sos'), seg, axis=0)
    env = np.ones(len(seg), np.float32)
    f = min(len(seg), int(0.08 * SR))
    env[:f] = np.linspace(0, 1, f)
    g = min(len(seg), int(0.4 * SR))
    env[-g:] = np.linspace(1, 0, g)
    seg = seg * env[:, None] * 0.75
    d = int(beat / 2 * SR)
    out = np.zeros((len(seg) + 3 * d, seg.shape[1]), np.float32)
    out[:len(seg)] += seg
    for k in range(1, 4):  # écho en croches qui s'éteint
        out[k * d:k * d + len(seg)] += seg * (0.35 ** k)
    end = min(len(cur.x), ta + len(out))
    cur.x[ta:end] = limit(cur.x[ta:end] + out[:end - ta])
    return True


def add_scratch(cur, nt, pl, p):
    """« Scratch intro » : sur le temps juste avant l'arrivée du suivant, on « scratche » un petit bout du suivant
    (aller-retour du disque sous la main) par-dessus l'ancien, qui baisse un peu."""
    beat = pl['T']
    nb = int(round(beat * SR))
    entry = int(round((pl['at'] + pl['pre'] * 4 * beat) * SR))
    ta = entry - nb
    if ta <= p or entry > len(cur.x):
        return False
    q = int(pl['in_at'] * SR)
    L = int(0.3 * SR)
    seg = nt.x[q:q + L]
    if len(seg) < L // 2:
        return False
    t = np.arange(nb) / nb
    pos = (len(seg) - 1) * 0.5 * (1 - np.cos(2 * np.pi * 2 * t))  # deux allers-retours sur un temps
    out = np.stack([np.interp(pos, np.arange(len(seg)), seg[:, c]) for c in range(seg.shape[1])], axis=1)
    out = sosfilt(butter(2, 180, btype='highpass', fs=SR, output='sos'), out, axis=0).astype(np.float32)
    env = np.ones(nb, np.float32)
    f = int(0.01 * SR)
    env[:f] = np.linspace(0, 1, f)
    env[-f:] = np.linspace(1, 0, f)
    cur.x[ta:entry] = limit(cur.x[ta:entry] * 0.55 + out * env[:, None] * 0.9)
    return True


def bpm_match(a, b):
    if not a or not b:
        return 9
    r = a / b
    if r > 1.5:
        r /= 2
    elif r < 0.67:
        r *= 2
    return abs(r - 1)


# ---------------------------------------------------------------- effets
def band_split(x, fc=200):
    sos = butter(2, fc, 'low', fs=SR, output='sos')
    lo = sosfilt(sos, x, axis=0)
    return lo, x - lo


def sweep(x, kind, f0, f1, curve=1.0):
    """Filtre passe-bas / passe-haut dont la fréquence glisse de f0 à f1."""
    out = np.empty_like(x)
    blk = 1024
    nb = max(1, (len(x) + blk - 1) // blk)
    zi = None
    for b in range(nb):
        t = (b / max(1, nb - 1)) ** curve
        fc = f0 * (f1 / f0) ** t
        fc = min(max(fc, 20), SR / 2 - 100)
        sos = butter(2, fc, kind, fs=SR, output='sos')
        if zi is None:
            zi = np.zeros((sos.shape[0], 2, 2))
        seg = x[b * blk:(b + 1) * blk]
        y, zi = sosfilt(sos, seg, axis=0, zi=zi)
        out[b * blk:(b + 1) * blk] = y
    return out


def echo_tail(src, beat, length, fb=0.55):
    d = int(beat * 0.75 * SR)
    out = np.zeros((length, 2), np.float32)
    k = 1
    while d * k < length and fb ** k > 0.02:
        s = d * k
        m = min(len(src), length - s)
        out[s:s + m] += src[:m] * (fb ** k)
        k += 1
    return sweep(out, 'highpass', 200, 1200)


def brake(x, n_out):
    """Ralentit x jusqu'à l'arrêt sur n_out échantillons."""
    t = np.linspace(0, 1, n_out)
    pos = np.cumsum(1 - t) * (len(x) / max(1, np.sum(1 - t)))
    pos = np.clip(pos, 0, len(x) - 1)
    y = x[pos.astype(int)] * (1 - t[:, None]) ** 0.5
    return y.astype(np.float32)


def backspin(x, n_out):
    """Disque tiré en arrière : relit x à l'envers, vite puis de plus en plus lentement."""
    t = np.linspace(0, 1, n_out)
    rate = 3.2 * (0.05 / 3.2) ** t
    pos = len(x) - 1 - np.cumsum(rate)
    pos = np.clip(pos, 0, len(x) - 1)
    return (x[pos.astype(int)] * (1 - t[:, None]) ** 0.7).astype(np.float32)


def riser(n):
    noise = np.random.default_rng().standard_normal((n, 2)).astype(np.float32) * 0.25
    t = np.linspace(0, 1, n, dtype=np.float32)[:, None]
    return sweep(noise, 'highpass', 300, 6000, 1.5) * (0.02 + 0.98 * t ** 2)


def drop_boom():
    n = int(1.1 * SR)
    t = np.arange(n) / SR
    f = 150 * (35 / 150) ** (t / 0.8)
    y = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 4) * 0.6
    return np.repeat(y[:, None], 2, axis=1).astype(np.float32)


def fit(a, n):
    if len(a) >= n:
        return a[:n]
    return np.concatenate([a, np.zeros((n - len(a), 2), np.float32)])


TECH = {'fade': 'Mix EQ', 'filter': 'Mix au filtre', 'echo': 'Sortie en écho', 'roll': 'Loop roll + drop',
        'riser': 'Montée + drop', 'cut': 'Cut sur le temps', 'brake': 'Arrêt vinyle', 'spin': 'Backspin',
        'loop': 'Boucle de transition', 'beatdrop': 'Beat drop', 'layer': 'Intro filtrée', 'swap': 'Inversion des basses'}


def plan(a, b, now, quick, chosen, max_bars, last_style, ai='', ai_bars=0):
    """Le cerveau : technique, nombre de mesures, moment (secondes dans le morceau en cours), point d'entrée du suivant."""
    T = 60 / a['bpm'] if a['bpm'] else 0.5
    B = 4 * T
    diff = bpm_match(a['bpm'], b['bpm'])
    can_sync = diff <= 0.01  # le suivant a déjà été calé au tempo à son chargement
    dE = b['energy'] / a['energy'] if a['energy'] and b['energy'] else 1
    why = ''
    if chosen == 'mix':
        style = random.choice(list(TECH))
    elif chosen in TECH:
        style = chosen
    elif chosen == 'smart':  # réfléchi : la technique la mieux notée pour ce passage, pas deux fois la même de suite
        notes = judge(a, b, quick)
        style = max(notes, key=lambda k: notes[k][0] - (9 if k == last_style else 0) + random.random() * 0.3)
        why = notes[style][1]
    elif not can_sync:
        style = random.choice(['echo', 'echo', 'filter', 'brake', 'spin'])
        why = 'tempos trop différents'
    elif quick:
        style = 'roll' if dE > 1.1 else random.choice(['echo', 'cut', 'filter', 'roll'])
        why = 'enchaînement rapide'
    elif b['intro'] >= 8:
        style = 'roll' if dE > 1.25 and random.random() < 0.35 else 'fade'
        why = f"intro de {b['intro']} mesures"
    elif dE > 1.15:
        style = random.choice(['roll', 'roll', 'riser', 'cut'])
        why = 'le suivant a plus d\'énergie'
    elif dE < 0.8:
        style = random.choice(['echo', 'filter'])
        why = 'le suivant est plus calme'
    else:
        style = random.choice(['filter', 'fade', 'cut', 'echo'])
        why = 'énergies proches'
    if chosen == 'smart' and style == last_style:
        style = {'fade': 'filter', 'filter': 'fade', 'echo': 'filter' if can_sync else 'brake', 'roll': 'riser',
                 'riser': 'roll', 'cut': 'echo', 'brake': 'echo', 'spin': 'echo', 'loop': 'fade', 'beatdrop': 'cut', 'layer': 'filter', 'swap': 'fade'}[style]
    if not can_sync and style in ('fade', 'filter', 'roll', 'riser', 'cut', 'loop', 'beatdrop', 'layer', 'swap'):
        style = 'echo' if style != 'filter' else 'filter'
    # Mix IA, tempos calés : l'IA choisit la technique et la durée (8 ou 12 mesures pour un mélange)
    long_ai = ai and can_sync and not quick
    bars = {'fade': min(max_bars, b['intro'] // 4 * 4) if b['intro'] >= 8 else min(max_bars, 8),
            'filter': min(max_bars, 8), 'layer': max(8, min(max_bars, 12)), 'swap': max(4, min(max_bars, 8)), 'echo': 1, 'roll': 2, 'riser': 4, 'cut': 0, 'brake': 1, 'spin': 1,
            'loop': 4, 'beatdrop': 0}[style]
    if long_ai and style in ('fade', 'filter', 'layer'):  # 8 ou 12 mesures, toujours le même choix pour un même enchaînement
        h = 0
        for ch in str(ai):
            h = (h * 31 + ord(ch)) & 0xFFFFFFFF
        bars = min(max_bars, ai_bars if ai_bars >= 8 else [8, 12, 8, 12, 4][h % 5])
    if long_ai and style == 'riser' and ai_bars >= 8:
        bars = 8
    if long_ai and style == 'loop' and ai_bars >= 8:
        bars = 8
    if quick:
        bars = min(bars, 2)
    overlap = style in ('fade', 'filter', 'loop', 'layer', 'swap')
    db = a['db']
    last_bar = int((a['end'] - db) / B - 0.001)
    outro_bar = int(round((a['outroAt'] - db) / B))
    if overlap:
        entry_bar = outro_bar if a['outro'] >= bars else last_bar - bars
    else:
        entry_bar = min(outro_bar, last_bar) if a['outro'] >= 1 else last_bar
    pre = 0 if overlap else bars
    at = db + (entry_bar - pre) * B
    margin = 0.3
    if quick or at < now + margin:
        k = int(np.ceil((now + margin - db) / B))
        at = db + k * B
        k4 = -(-k // 4) * 4
        if quick and k4 != k and db + k4 * B - now <= 4.5 and db + (k4 + 1) * B < a['end']:
            at = db + k4 * B  # SUIVANT : début de la prochaine phrase de 4 mesures si elle arrive vite
        if overlap:
            bars = max(1, min(bars, int((a['end'] - at) / B)))
    bdb, BT = b['db'], 4 * 60 / (b['bpm'] or 120)
    in_at = bdb
    if style in ('roll', 'riser', 'cut') and b['intro'] >= 4:
        in_at = b['drop']
    elif style == 'beatdrop':  # le suivant arrive directement sur son passage fort
        in_at = b['drop'] if b.get('drop') else b['db'] + round(((b['end'] - b['db']) / 3) / BT) * BT
    elif style == 'loop':
        in_at = bdb
    elif overlap and b['intro'] >= bars:
        in_at = b['drop'] - bars * BT
    return dict(style=style, bars=bars, pre=pre, at=at, in_at=max(0.0, in_at), why=why, T=T)


def render(style, A, B, T, bars):
    """Fabrique la transition. Retourne (audio, échantillons du suivant déjà joués)."""
    beat = int(T * SR)
    bar = 4 * beat
    if style == 'layer':
        # Intro filtrée : le suivant entre tôt, sans basses et très filtré, sous l'ancien ; le filtre s'ouvre, puis échange des basses
        n = bars * bar
        A, Bx = fit(A, n), fit(B, n)
        t = np.linspace(0, 1, n, dtype=np.float32)[:, None]
        k = int(n * 0.7)
        b = np.empty_like(Bx)
        b[:k] = sweep(Bx[:k], 'highpass', 2500, 450)
        b[k:] = sweep(Bx[k:], 'highpass', 450, 30)
        alo, ahi = band_split(A)
        swap = np.clip((t * n - n * 0.85) / beat, 0, 1)
        ga = np.clip((1 - t) / 0.15, 0, 1)
        gb = 0.45 + 0.55 * np.clip((t - 0.7) / 0.3, 0, 1)
        y = (ahi + alo * (1 - swap)) * ga + b * gb
        return np.clip(y * 0.9, -1, 1).astype(np.float32), n
    if style == 'swap':
        # Inversion des basses : les deux ensemble, échange des basses d'un coup à la moitié (sur un 1er temps), puis l'ancien sort
        n = bars * bar
        A, Bx = fit(A, n), fit(B, n)
        t = np.linspace(0, 1, n, dtype=np.float32)[:, None]
        alo, ahi = band_split(A)
        blo, bhi = band_split(Bx)
        swap = np.clip((t * n - n // 2) / (SR * 0.01), 0, 1)
        ga = np.clip((1 - t) / 0.5, 0, 1)
        gb = np.clip(t / 0.25, 0, 1)
        y = ahi * np.sqrt(ga) + alo * (1 - swap) + bhi * np.sqrt(gb) + blo * swap
        return np.clip(y * 0.9, -1, 1).astype(np.float32), n
    if style in ('fade', 'filter'):
        n = bars * bar
        A, Bx = fit(A, n), fit(B, n)
        t = np.linspace(0, 1, n, dtype=np.float32)[:, None]
        if style == 'filter':
            a = sweep(A, 'lowpass', 18000, 250, 0.6) * np.cos(t * np.pi / 2)
            k = int(n * 0.6)
            b = Bx.copy()
            b[:k] = sweep(Bx[:k], 'highpass', 1500, 30)
            y = a + b * np.sin(np.minimum(1, t * 1.6) * np.pi / 2)
        else:
            # EQ mixing : le nouveau entre sans basses, échange des basses à la moitié (sur 1 temps), l'ancien sort
            alo, ahi = band_split(A)
            blo, bhi = band_split(Bx)
            swap = np.clip((t * n - n / 2) / beat, 0, 1)
            ga = np.clip(2 - 2 * t, 0, 1)        # l'ancien reste plein jusqu'à la moitié
            gb = np.clip(2 * t, 0, 1)            # le nouveau monte jusqu'à la moitié
            y = ahi * np.sqrt(ga) + alo * (1 - swap) + bhi * np.sqrt(gb) + blo * swap
            y *= 0.9
        return np.clip(y, -1, 1).astype(np.float32), n
    if style == 'loop':
        # Boucle de transition : la dernière mesure de l'ancien tourne en boucle (de plus en plus filtrée)
        # pendant que le suivant monte, puis la boucle s'efface.
        n = bars * bar
        Bx = fit(B, n)
        piece = fit(A, bar)
        L = np.tile(piece, (bars, 1))[:n]
        t = np.linspace(0, 1, n, dtype=np.float32)[:, None]
        L = sweep(L, 'highpass', 30, 900, 1.5)
        y = L * np.cos(t * np.pi / 2) + Bx * np.sin(np.minimum(1, t * 1.4) * np.pi / 2)
        return np.clip(y, -1, 1).astype(np.float32), n
    if style == 'beatdrop':
        m = min(len(B), len(drop_boom()))
        k = min(m, 441)
        Bx = B[:m].copy()
        Bx[:k] *= np.linspace(0, 1, k, dtype=np.float32)[:, None]
        return np.clip(Bx, -1, 1).astype(np.float32), m
    if style == 'cut':
        k = min(len(B), 441)
        return (B[:k] * np.linspace(0, 1, k, dtype=np.float32)[:, None]).astype(np.float32), k
    pre = bars * bar
    A = fit(A, pre)
    if style == 'echo':
        out = A.copy()
        src = A[2 * beat:3 * beat]
        out[3 * beat:] = 0
        tail = echo_tail(src, T, beat + 2 * bar)
        out[3 * beat:] += tail[:beat]
        m = 2 * bar
        Bx = fit(B, m)
        g = np.linspace(0.6, 1, m, dtype=np.float32)[:, None]
        y = np.concatenate([out, Bx * g + tail[beat:beat + m] * np.linspace(1, 0, m, dtype=np.float32)[:, None]])
        return np.clip(y, -1, 1).astype(np.float32), m
    if style in ('roll', 'riser'):
        if style == 'roll':
            out = np.zeros_like(A)
            pos = 0
            for nb, frac in ((4, 1), (2, 0.5), (1, 0.25), (1, 0.125)):
                L = max(64, int(beat * frac))
                piece = A[:L]
                for _ in range(int(nb * beat / L)):
                    m = min(L, pre - pos)
                    if m <= 0:
                        break
                    out[pos:pos + m] = piece[:m]
                    pos += m
        else:
            out = A
        out = sweep(out, 'highpass', 30, 1200, 2.0)
        out = out + riser(pre)
        m = min(len(B), len(drop_boom()))
        y = np.concatenate([out, fit(B, m)])
        return np.clip(y, -1, 1).astype(np.float32), m
    if style == 'brake':
        out = A.copy()
        out[2 * beat:] = brake(A[2 * beat:3 * beat], pre - 2 * beat)
        return out, 0
    if style == 'spin':
        out = A.copy()
        k = int(2.5 * beat)
        out[k:] = backspin(A[:k], pre - k)
        return out, 0
    return np.zeros((0, 2), np.float32), 0


# ---------------------------------------------------------------- session de mix
class Session:
    def __init__(self, share, folder, shuffle, style, beats, first='', first_at=0.0, gain=1.0, only=None, dur=0):
        self.id = uuid.uuid4().hex[:10]
        self.dir = os.path.join(ROOT, self.id)
        os.makedirs(self.dir, exist_ok=True)
        self.share, self.folder, self.shuffle, self.style, self.beats = share, folder, shuffle, style, beats
        self.stop_ev = threading.Event()
        self.skip = False
        self.now = self.next = ''
        self.state = 'démarrage'
        self.error = ''
        self.played = 0.0
        self.plan = ''
        self.first, self.first_at = first, first_at
        self.only = only or []
        self.gain = self.gain_now = gain
        self.ai_styles = {}
        self.dur = dur
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def status(self):
        pos = 0.0
        pp = getattr(self, 'ppos', None)
        if pp:
            p, tw, t0, wr = pp
            ahead = wr / SR - (tw - t0)  # avance du flux sur le temps réel au moment de l'écriture
            pos = max(0.0, p / SR - ahead - 6 + (time.time() - tw))  # ~6 s de tampon HLS côté iPhone
        return dict(id=self.id, state=self.state, now=self.now, next=self.next, error=self.error, plan=self.plan, pos=round(pos, 1),
                    stream=f'live/{self.id}/index.m3u8', ready=os.path.exists(os.path.join(self.dir, 'index.m3u8')))

    def set_shuffle(self, on):
        """Change l'ordre des titres pas encore joués (le titre en cours et le suivant déjà prêt ne bougent pas)."""
        self.shuffle = on
        items = getattr(self, 'items', None)
        k = getattr(self, 'pos', 0) + 2
        if not items or k >= len(items):
            return
        rest = items[k:]
        if on:
            random.shuffle(rest)
        else:
            rest.sort(key=lambda it: it[0].lower())
        items[k:] = rest

    def apply_ai(self, tracks):
        """Suit l'ordre du Mix IA à partir du titre suivant, avec la transition choisie pour chaque titre."""
        self.ai_styles = {t['name']: t['style'] for t in tracks if t.get('style')}
        log('Mix IA appliqué à la session', self.id)
        items = getattr(self, 'items', None)
        k = getattr(self, 'pos', 0) + 2
        if not items or k >= len(items):
            return
        names = [t['name'] for t in tracks]
        fixed = {it[0] for it in items[:k]}
        anchor = items[k - 1][0]
        seq = names[names.index(anchor) + 1:] + names[:names.index(anchor)] if anchor in names else names
        by = {it[0]: it for it in items[k:]}
        rest = [by.pop(n) for n in seq if n in by and n not in fixed]
        items[k:] = rest + sorted(by.values(), key=lambda it: it[0].lower())

    def run(self):
        enc = None
        try:
            items = list_share(self.share, self.folder)
            if getattr(self, 'only', None):  # playlist Spotify : seulement ces titres, dans cet ordre
                by = {it[0]: it for it in items}
                items = [by[n] for n in self.only if n in by] or items
            self.items = items
            if not items:
                raise RuntimeError('aucun MP3 trouvé dans ce partage')
            if self.shuffle:
                random.shuffle(items)
            # on reprend le titre qui jouait sur l'iPhone, là où il en était
            names = [it[0] for it in items]
            if self.first in names:
                k = names.index(self.first)
                items[:] = items[k:] + items[:k]
            log('session', self.id, len(items), 'titres')
            enc = subprocess.Popen(['ffmpeg', '-v', 'error', '-f', 's16le', '-ar', str(SR), '-ac', '2', '-i', 'pipe:0',
                                    '-c:a', 'aac', '-b:a', '192k', '-f', 'hls', '-hls_time', '2', '-hls_list_size', '40',
                                    '-hls_flags', 'delete_segments+omit_endlist+independent_segments',
                                    '-hls_segment_filename', os.path.join(self.dir, 'seg%05d.ts'),
                                    os.path.join(self.dir, 'index.m3u8')], stdin=subprocess.PIPE)
            self.mix(items, enc)
        except Exception as e:  # noqa
            self.error = str(e)
            self.state = 'erreur'
            log('erreur', self.id, e)
        finally:
            if enc:
                try:
                    enc.stdin.close()
                except Exception:
                    pass
                enc.wait(timeout=10)

    def mix(self, items, enc):
        tmp = os.path.join(self.dir, 'tmp')
        os.makedirs(tmp, exist_ok=True)
        i = 0
        cur = Track(*items[0]).load(0, tmp)
        holder = {}
        last_style = ''

        def prefetch(idx, bpm):
            try:
                holder['t'] = Track(*items[idx % len(items)]).load(bpm, tmp)
            except Exception as e:  # noqa
                log('échec chargement', items[idx % len(items)][0], e)
                holder['err'] = idx

        t0 = time.time()
        written = 0  # échantillons envoyés
        chunk = int(SR * 0.5)

        def write(block):
            nonlocal written
            while not self.stop_ev.is_set():
                ahead = written / SR - (time.time() - t0)
                if ahead < LEAD:
                    break
                time.sleep(0.05)
            if time.time() - LAST['t'] > 900:
                log('plus personne n\'écoute, arrêt', self.id)
                self.stop_ev.set()
            if self.stop_ev.is_set():
                raise StopIteration
            if len(block):
                g0, g1 = self.gain_now, self.gain
                if g0 != g1 or g1 != 1.0:
                    block = block * np.linspace(g0, g1, len(block), dtype=np.float32)[:, None]
                    self.gain_now = g1
                enc.stdin.write((np.clip(limit(block), -1, 1) * 32767).astype('<i2').tobytes())
                written += len(block)

        qm = self.style == 'quick' or self.dur != 0
        qm_target = self.dur if self.dur > 0 else 20
        qm_hist, qm_st = [], {'gap': 1}
        p = int(cur.info['start'] * SR)  # Quick Mix aussi : le 1er titre part toujours du début
        frm = p / SR
        if cur.name == self.first and self.first_at > 0:
            p = max(p, min(int(self.first_at * SR), int(cur.info['end'] * SR) - 30 * SR))
            frm = p / SR
        self.state = 'lecture'
        max_bars = min(12, max(4, self.beats // 4))  # jamais plus de 12 mesures
        last_len = last_dur = 0
        try:
            while not self.stop_ev.is_set():
                self.now = cur.title
                self.pos = i % len(items)
                nidx = i + 1
                holder.clear()
                th = threading.Thread(target=prefetch, args=(nidx, cur.info['bpm']), daemon=True)
                th.start()
                self.next = items[nidx % len(items)][0].rsplit('.', 1)[0]
                endp = int(cur.info['end'] * SR)
                pl = None
                quick = False
                # on joue en attendant que le suivant soit prêt (on garde 20 s de marge avant la fin)
                while not self.stop_ev.is_set():
                    if 't' in holder or 'err' in holder:
                        break
                    if self.skip or p >= endp - 20 * SR:
                        th.join()
                        break
                    n = min(chunk, endp - p)
                    write(cur.x[p:p + n])
                    p += n
                    self.ppos = (p, time.time(), t0, written)
                nt = holder.get('t')
                if nt is None:
                    # suivant illisible : on finit le morceau puis on passe à celui d'après
                    write(cur.x[p:endp])
                    i += 2
                    cur = Track(*items[i % len(items)]).load(0, tmp)
                    p = int(cur.info['start'] * SR)
                    continue
                while True:
                    if self.beats == 0 and pl is None:  # « Aléatoire » : 4, 8 ou 12 mesures, jamais deux fois la même
                        max_bars = random.choice([v for v in (4, 8, 12) if v != last_len])
                        last_len = max_bars
                    if self.dur < 0 and pl is None:  # Quick Mix « Aléatoire » : 20, 30, 40 ou 60 s
                        qm_target = random.choice([v for v in (20, 30, 40, 60, 80) if v != last_dur])
                        last_dur = qm_target
                    if qm and (pl is None or self.skip):
                        quick = quick or self.skip
                        self.skip = False
                        pl = qm_plan(cur.info, nt.info, p / SR, quick, frm, qm_hist, hot_of(nt.x, nt.info), qm_st, qm_target,
                                     bar_energy(cur.x, cur.info), bar_energy(nt.x, nt.info))
                        if pl['fx'] == 'scratch':
                            add_scratch(cur, nt, pl, p)
                        self.plan = TECH[pl['style']] + (f" sur {pl['bars']} mesure{'s' if pl['bars'] > 1 else ''}" if pl['bars'] else '') + f" ({pl['why']})"
                    if pl is None or self.skip:
                        quick = quick or self.skip
                        self.skip = False
                        tp = (self.ai_styles.get(nt.name) or '').split('/')
                        chosen = tp[0] if tp[0] in TECH else self.style
                        ai_bars = int(tp[1]) if len(tp) > 1 and tp[1].isdigit() else 0
                        pl = plan(cur.info, nt.info, p / SR, quick, chosen, max_bars, last_style, (cur.name + '>' + nt.name) if nt.name in self.ai_styles else '', ai_bars)
                        if nt.name in self.ai_styles:
                            pl['why'] = 'choix du Mix IA' + (f" : {tp[3]}" if len(tp) > 3 and tp[3] else '')
                            if len(tp) > 2 and tp[2] == 'tease' and not quick and add_tease(cur, nt, pl, p):
                                pl['why'] += ', teaser vocal'
                                log('teaser', nt.title, '->', cur.title)
                            if len(tp) > 2 and tp[2] == 'scratch' and not quick and add_scratch(cur, nt, pl, p):
                                pl['why'] += ', scratch'
                                log('scratch', nt.title)
                        self.plan = TECH[pl['style']] + (f" sur {pl['bars']} mesure{'s' if pl['bars'] > 1 else ''}" if pl['bars'] else '') + (f" ({pl['why']})" if pl['why'] else '')
                    ap = int(pl['at'] * SR)
                    if p >= ap:
                        break
                    n = min(chunk, ap - p)
                    write(cur.x[p:p + n])
                    p += n
                    self.ppos = (p, time.time(), t0, written)
                # p est pile sur le 1er temps de la mesure choisie
                self.state = 'transition'
                beat = pl['T']
                q = int(pl['in_at'] * SR)
                span = (pl['bars'] + 2) * 4 * int(beat * SR) + SR
                y, used = render(pl['style'], cur.x[p:p + span], nt.x[q:q + span], beat, pl['bars'])
                for k in range(0, len(y), chunk):
                    write(y[k:k + chunk])
                log('transition', pl['style'], pl['bars'], 'mesures', cur.title, '->', nt.title, pl['why'])
                last_style = pl['style']
                self.state = 'lecture'
                if qm:
                    qm_hist.append(pl['style'])
                    qm_st.update(gap=0, fx=pl['fx']) if pl.get('fx') else qm_st.update(gap=qm_st.get('gap', 0) + 1)
                    frm = pl.get('start', pl['in_at'])
                p = q + used
                cur.x = None
                cur, i = nt, nidx
        except StopIteration:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


DUR = {}  # url -> durée en secondes (gardée sur disque avec les analyses)


def probe(url):
    try:
        if url in INFO and INFO[url].get('dur'):
            return float(INFO[url]['dur'])
        local = file_path(url)
        if os.path.exists(local):
            src, gate = local, contextlib.nullcontext()
        else:
            src, gate = urllib.parse.quote(url, safe=":/%?=&#+@,;!$()*~"), freebox_turn()
        with gate:
            out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0',
                                  '-user_agent', 'DJMix', src], capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out) if out else 0.0
    except Exception:  # noqa
        return 0.0


def durations(share):
    """Durée de chaque MP3 du partage, lue dans l'en-tête du fichier (quelques Ko seulement)."""
    from concurrent.futures import ThreadPoolExecutor
    items = list_share(share)
    todo = [u for _, u, _ in items if u not in DUR]
    with ThreadPoolExecutor(4) as ex:
        for u, d in zip(todo, ex.map(probe, todo)):
            if d > 0:
                DUR[u] = d
    if todo:
        cache_save()
    bg_analyse(items)
    return {n: round(DUR[u], 1) for n, u, _ in items if u in DUR}


BG = {'on': False}


def bg_analyse(items):
    """En fond, un titre à la fois : écoute les titres jamais analysés (BPM, tonalité), gardés sur disque."""
    todo = [it for it in items if it[1] not in INFO]
    if BG['on'] or not todo:
        return
    BG['on'] = True

    def run():
        tmp = os.path.join(ROOT, 'bg-' + uuid.uuid4().hex[:6])
        os.makedirs(tmp, exist_ok=True)
        try:
            for n, u, _ in todo:
                try:
                    analyse_url(n, u, tmp)
                except Exception as e:  # noqa
                    log('analyse impossible', n, e)
        finally:
            BG['on'] = False
            shutil.rmtree(tmp, ignore_errors=True)
    threading.Thread(target=run, daemon=True).start()


def known(share):
    """Analyses déjà faites : nom -> [bpm, tonalité, Camelot]."""
    return {n: [round(INFO[u]['bpm'], 1), INFO[u].get('key', ''), INFO[u].get('camelot', '')] for n, u, _ in list_share(share) if u in INFO}


# ---------------------------------------------------------------- Mix IA
NOTES = ['C', 'C#', 'D', 'Eb', 'E', 'F', 'F#', 'G', 'Ab', 'A', 'Bb', 'B']
# roue de Camelot : majeur = B, mineur = A
CAM_MAJ = {0: 8, 7: 9, 2: 10, 9: 11, 4: 12, 11: 1, 6: 2, 1: 3, 8: 4, 3: 5, 10: 6, 5: 7}
CAM_MIN = {9: 8, 4: 9, 11: 10, 6: 11, 1: 12, 8: 1, 3: 2, 10: 3, 5: 4, 0: 5, 7: 6, 2: 7}
PROF_MAJ = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
PROF_MIN = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


def detect_key(x, info):
    """Tonalité (Krumhansl) sur 60 s du milieu du morceau -> (nom, code Camelot ex. '8A').
    On mesure l'énergie exactement sur la fréquence de chaque note (E2 à B6), et non sur des bandes de largeur
    inégale : sinon le bruit (batterie, souffle) favorise toujours les mêmes notes et tout sort dans la même tonalité."""
    mono = x.mean(axis=1) if x.ndim > 1 else x
    a = int(max(info['start'], (info['start'] + info['end']) / 2 - 30) * SR)
    D = 4
    seg = mono[a:a + 60 * SR]
    seg = seg[:len(seg) // D * D].reshape(-1, D).mean(axis=1)  # 11 025 Hz
    sr = SR / D
    n = 8192
    if len(seg) < n * 4:
        return '', ''
    win = np.hanning(n)
    df = sr / n
    midi = np.arange(40, 96)
    f = 440 * 2 ** ((midi - 69) / 12)
    k = np.round(f / df).astype(int)
    pcs = midi % 12
    chroma = np.zeros(12)
    for s in range(0, len(seg) - n, n // 2):
        mag = np.abs(np.fft.rfft(seg[s:s + n] * win))
        v = np.maximum(np.maximum(mag[k - 1], mag[k]), mag[k + 1])
        # on retire le « fond » local (bruit) autour de chaque note
        bg = np.array([np.median(mag[max(1, j - 6):j + 7]) for j in k])
        v = np.maximum(0, v - bg)
        c = np.bincount(pcs, weights=v, minlength=12)
        t = c.sum()
        if t > 0:
            chroma += c / t
    if not chroma.any():
        return '', ''
    best, key = -2.0, (0, True)
    for r in range(12):
        for maj, prof in ((True, PROF_MAJ), (False, PROF_MIN)):
            c = np.corrcoef(chroma, np.roll(prof, r))[0, 1]
            if c > best:
                best, key = c, (r, maj)
    r, maj = key
    return NOTES[r] + ('' if maj else 'm'), f"{(CAM_MAJ if maj else CAM_MIN)[r]}{'B' if maj else 'A'}"


def cam_dist(a, b):
    """0 = même tonalité, 1 = voisine (±1 ou relative), plus = moins compatible."""
    if not a or not b:
        return 2
    na, la, nb, lb = int(a[:-1]), a[-1], int(b[:-1]), b[-1]
    d = min((na - nb) % 12, (nb - na) % 12)
    return d + (0 if la == lb else (0 if d == 0 else 1)) + (0.5 if la != lb and d == 0 else 0)


INFO = {}  # url -> analyse (sans l'audio), gardée tant que le serveur tourne
JOBS = {}
AI_KEY = os.environ.get('DJMIX_GROQ_KEY', '').strip()
AI_MODEL = os.environ.get('DJMIX_GROQ_MODEL', 'openai/gpt-oss-20b')


# analyses gardées sur disque entre deux mises à jour (volume Docker) : on ne réécoute que les nouveaux titres
CACHE_DIR = os.environ.get('DJMIX_CACHE', '')
ANALYSE_V = 2  # à augmenter quand l'analyse change (tous les titres seront réécoutés une fois)
CACHE_LOCK = threading.Lock()


# ---------------------------------------------------------------- MP3 gardés sur le VPS + Freebox ménagée
# Le partage de la Freebox supporte mal plusieurs téléchargements à la fois. Tout passe donc par ici :
#  - un titre lu une fois sur la Freebox (analyse, mix, téléphone) est gardé sur le disque du VPS ;
#  - au plus 2 connexions de fond vers la Freebox, et elles attendent quand le téléphone télécharge.
FILES_DIR = os.path.join(CACHE_DIR or ROOT, 'mp3')
FILES_MB = int(os.environ.get('DJMIX_FILES_MB', '6000'))
GATE = threading.BoundedSemaphore(int(os.environ.get('DJMIX_FREEBOX_MAX', '2')))
PHONE = {'n': 0, 't': 0.0}
FLOCKS, FLOCK = {}, threading.Lock()
STATS = {'vps': 0, 'freebox': 0, 'err': 0}


def file_path(url):
    return os.path.join(FILES_DIR, hashlib.sha1(url.encode()).hexdigest() + '.mp3')


def files_max():
    try:
        free = shutil.disk_usage(FILES_DIR).free
    except OSError:
        free = 0
    used = sum(e.stat().st_size for e in os.scandir(FILES_DIR)) if os.path.isdir(FILES_DIR) else 0
    return min(FILES_MB * 1048576, used + int(free * 0.6))  # jamais plus de 60 % de la place libre


def files_trim():
    try:
        ents = [e for e in os.scandir(FILES_DIR) if e.name.endswith('.mp3')]
    except OSError:
        return
    total, lim = sum(e.stat().st_size for e in ents), files_max()
    for e in sorted(ents, key=lambda e: e.stat().st_mtime):
        if total <= lim:
            break
        try:
            total -= e.stat().st_size
            os.remove(e.path)
        except OSError:
            pass


@contextlib.contextmanager
def freebox_turn(live=False):
    """Une connexion de fond vers la Freebox : attend que le téléphone ait fini, puis une place parmi 2."""
    if not live:
        phone_first()
    GATE.acquire()
    try:
        yield
    finally:
        GATE.release()


def phone_first():
    """Laisse passer les téléchargements du téléphone (2 min au plus)."""
    t = time.time()
    while (PHONE['n'] > 0 or time.time() - PHONE['t'] < 3) and time.time() - t < 120:
        time.sleep(0.5)


def freebox_open(url, timeout):
    safe = urllib.parse.quote(url, safe=":/%?=&#+@,;!$()*~")
    return urllib.request.urlopen(urllib.request.Request(safe, headers={'User-Agent': 'DJMix'}), timeout=timeout)


def file_lock(url):
    with FLOCK:
        return FLOCKS.setdefault(url, threading.Lock())


def get_file(url, live=False, timeout=180):
    """Chemin du MP3 sur le disque du VPS (téléchargé une seule fois depuis la Freebox)."""
    p = file_path(url)
    if os.path.exists(p):
        os.utime(p)
        return p
    # attendre le téléphone AVANT de réserver le titre : sinon, si le téléphone veut ce même titre,
    # chacun attend l'autre et le téléphone n'a rien (« ne se télécharge pas »)
    if not live:
        phone_first()
    with file_lock(url):
        if os.path.exists(p):
            return p
        os.makedirs(FILES_DIR, exist_ok=True)
        tmp = p + '.' + uuid.uuid4().hex[:6] + '.part'
        try:
            with freebox_turn(True), freebox_open(url, timeout) as r, open(tmp, 'wb') as f:
                shutil.copyfileobj(r, f, 256 * 1024)
            if os.path.getsize(tmp) < 2000:
                raise IOError('fichier trop petit')
            os.replace(tmp, p)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    files_trim()
    return p


def send_file(h, url):
    """/api/file : le téléphone passe en priorité. Déjà sur le VPS → envoi immédiat ; sinon lu sur la Freebox,
    envoyé au téléphone au fur et à mesure et gardé au passage."""
    p = file_path(url)
    PHONE['n'] += 1
    try:
        lk = file_lock(url)
        if not os.path.exists(p):
            # déjà en cours de lecture ailleurs : on l'attend un peu (le téléphone abandonne au bout de 15 s), sinon on lit nous-mêmes
            got = lk.acquire(timeout=8)
            try:
                if not os.path.exists(p):
                    return tee(h, url, p)
            finally:
                if got:
                    lk.release()
        os.utime(p)
        STATS['vps'] += 1
        size = os.path.getsize(p)
        h.send_response(200)
        h.send_header('Content-Type', 'audio/mpeg')
        h.send_header('Content-Length', str(size))
        h.send_header('Access-Control-Allow-Origin', '*')
        h.send_header('Access-Control-Expose-Headers', 'X-DJMix-Source')
        h.send_header('X-DJMix-Source', 'vps')
        h.send_header('Cache-Control', 'no-store')
        h.end_headers()
        with open(p, 'rb') as f:
            shutil.copyfileobj(f, h.wfile, 256 * 1024)
    finally:
        PHONE['n'] -= 1
        PHONE['t'] = time.time()


def tee(h, url, p):
    os.makedirs(FILES_DIR, exist_ok=True)
    tmp = p + '.' + uuid.uuid4().hex[:6] + '.part'
    try:
        r = freebox_open(url, 60)
    except Exception:
        STATS['err'] += 1
        raise
    STATS['freebox'] += 1
    with r, open(tmp, 'wb') as f:
        h.send_response(200)
        h.send_header('Content-Type', 'audio/mpeg')
        ln = r.headers.get('Content-Length')
        if ln:
            h.send_header('Content-Length', ln)
        h.send_header('Access-Control-Allow-Origin', '*')
        h.send_header('Access-Control-Expose-Headers', 'X-DJMix-Source')
        h.send_header('X-DJMix-Source', 'freebox')
        h.send_header('Cache-Control', 'no-store')
        h.end_headers()
        n = 0
        try:
            while True:
                b = r.read(256 * 1024)
                if not b:
                    break
                f.write(b)
                n += len(b)
                h.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError):  # le téléphone a abandonné : on termine quand même pour garder le titre
            for b in iter(lambda: r.read(256 * 1024), b''):
                f.write(b)
                n += len(b)
    try:
        if n >= 2000 and (not ln or n == int(ln)):
            os.replace(tmp, p)
            files_trim()
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def cache_load():
    if not CACHE_DIR:
        return
    try:
        with open(os.path.join(CACHE_DIR, 'analyses.json')) as f:
            d = json.load(f)
        DUR.update(d.get('dur', {}))
        if d.get('v') == ANALYSE_V:
            INFO.update(d.get('info', {}))
            log('analyses retrouvées :', len(INFO), '· durées :', len(DUR))
    except (OSError, ValueError):
        pass


def cache_save():
    if not CACHE_DIR:
        return
    with CACHE_LOCK:
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            p = os.path.join(CACHE_DIR, 'analyses.json')
            with open(p + '.tmp', 'w') as f:
                json.dump({'v': ANALYSE_V, 'info': dict(INFO), 'dur': dict(DUR)}, f, default=lambda o: o.item() if hasattr(o, 'item') else str(o))
            os.replace(p + '.tmp', p)
        except OSError as e:
            log('cache non enregistré', e)


def analyse_url(name, url, tmpdir):
    if url in INFO:
        return INFO[url]
    x = decode(get_file(url))
    info = analyse(x)
    info['key'], info['camelot'] = detect_key(x, info)
    info['dur'] = len(x) / SR
    INFO[url] = info
    cache_save()
    return info


def cost(a, b):
    bd = bpm_match(a['bpm'], b['bpm']) if a['bpm'] and b['bpm'] else 0.2
    return min(bd, 0.3) * 10 + cam_dist(a.get('camelot'), b.get('camelot')) * 0.6


def best_order(tr, first=None):
    """Ordre calculé : tempos proches, tonalités compatibles, énergie qui monte jusqu'aux 2/3 puis redescend un peu."""
    n = len(tr)
    if n < 3:
        return list(range(n))
    en = np.array([t['info']['energy'] or 0 for t in tr])
    rank = en.argsort().argsort() / max(1, n - 1)  # 0 = plus calme, 1 = plus fort
    target = lambda k: 0.25 + 0.75 * min(1, k / (0.7 * (n - 1))) - 0.3 * max(0, (k - 0.7 * (n - 1)) / (0.3 * (n - 1) + 1e-9))
    start = first if first is not None else int(np.argmin(np.abs(rank - 0.25)))
    order, left = [start], set(range(n)) - {start}
    while left:
        k = len(order)
        cur = tr[order[-1]]['info']
        nxt = min(left, key=lambda j: cost(cur, tr[j]['info']) + 2.5 * abs(rank[j] - target(k)))
        order.append(nxt)
        left.remove(nxt)
    return order


AI_GEMINI = os.environ.get('DJMIX_GEMINI_KEY', '').strip()
GEMINI_MODELS = [m for m in os.environ.get('DJMIX_GEMINI_MODELS', 'gemini-3.6-flash,gemini-3.5-flash-lite,gemini-3.8-flash,gemini-flash-latest').split(',') if m]


class ApiError(RuntimeError):
    """Refus d'une IA : code HTTP (0 = pas de réponse) et attente demandée en secondes."""
    def __init__(self, code, msg, wait=0):
        super().__init__(f'HTTP {code} {msg}' if code else f'pas de réponse ({msg})')
        self.code, self.wait = code, wait


def post_json(url, body, headers, timeout=90):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST',
                                 headers=dict({'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0 DJMix'}, **headers))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        msg = e.read()[:300].decode('utf-8', 'replace')
        try:
            wait = float(e.headers.get('Retry-After') or 0)
        except ValueError:
            wait = 0
        raise ApiError(e.code, msg, wait)
    except OSError as e:
        raise ApiError(0, str(e)[:120])


AI_TPM = 8000  # offre gratuite de Groq : jetons par minute, question + réponse comprises
AI_MAX = 80    # titres envoyés à l'IA au plus ; au-delà, la suite garde l'ordre calculé


# forme imposée à l'IA : sans elle, le petit modèle de Groq renvoie parfois « ordre » vide ou en texte
AI_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['ordre', 'transitions', 'histoire'], 'properties': {
    'ordre': {'type': 'array', 'items': {'type': 'integer'}},
    'transitions': {'type': 'array', 'items': {'type': 'string'}},
    'histoire': {'type': 'string'}}}


def ai_groq(prompt, check):
    hdr = {'Authorization': 'Bearer ' + AI_KEY}
    # la place réservée à la réponse compte dans la limite par minute : on demande seulement ce qui reste
    room = max(1500, min(6000, int(AI_TPM - 300 - len(prompt) / 2.8)))
    last = None
    for model in dict.fromkeys((AI_MODEL, 'openai/gpt-oss-20b', 'openai/gpt-oss-120b')):
        body = {'model': model, 'messages': [{'role': 'user', 'content': prompt}], 'temperature': 0.4,
                'max_completion_tokens': room, 'reasoning_effort': 'low',
                'response_format': {'type': 'json_schema', 'json_schema': {'name': 'mix', 'strict': True, 'schema': AI_SCHEMA}}}
        waited = False
        while True:
            try:
                out = post_json('https://api.groq.com/openai/v1/chat/completions', body, hdr)
                ch = out['choices'][0]
                if ch.get('finish_reason') == 'length':
                    raise RuntimeError('réponse coupée (trop longue)')
                return check(ch['message']['content'])
            except ApiError as e:
                last = e
                if e.code in (0, 401, 403):
                    raise  # clé refusée ou réseau : un autre modèle n'y changera rien
                if e.code == 400 and 'response_format' in body:
                    body.pop('response_format')  # forme refusée : on redemande sans contrainte
                    continue
                if e.code == 429 and not waited and 0 < e.wait <= 65:
                    waited = True
                    log('IA Groq : limite par minute, nouvel essai dans', round(e.wait), 's')
                    time.sleep(e.wait + 1)
                    continue
            except (RuntimeError, ValueError, LookupError, TypeError) as e:
                last = e
                log('IA Groq', model, 'réponse inutilisable :', str(e)[:300])
            break  # modèle suivant
    raise last


def ai_reason(e):
    """La raison d'un refus, en mots simples pour l'écran du téléphone."""
    c = getattr(e, 'code', None)
    if c == 0:
        return 'pas de réponse'
    if c in (401, 403) or (c == 400 and 'api key' in str(e).lower()):
        return 'clé refusée, à renouveler'
    if c == 429:
        return 'limite gratuite atteinte, réessaie plus tard'
    if c == 413:
        return 'liste trop longue pour l\'offre gratuite'
    if c == 404:
        return 'modèle retiré'
    if c:
        return f'erreur {c}'
    return 'réponse inutilisable'


def ai_order(out, n):
    """Retrouve l'ordre dans la réponse de l'IA, quelle que soit sa forme : nombres, « 12|Titre », texte « 3, 7, 1 », liste de listes…"""
    def nums(v):
        if isinstance(v, bool) or v is None:
            return []
        if isinstance(v, (int, float)):
            return [int(v)]
        if isinstance(v, str):
            if re.fullmatch(r'[\s\[\]]*\d+(?:[\s,;>→\-\[\]]+\d+)*[\s\[\]]*', v):
                return [int(x) for x in re.findall(r'\d+', v)]
            m = re.match(r'\s*(\d+)\s*[|:.)]', v)
            return [int(m.group(1))] if m else []
        if isinstance(v, dict):
            return nums(next((v[k] for k in ('i', 'index', 'numero', 'numéro', 'n', 'id') if k in v), None))
        return [x for w in v for x in nums(w)]
    best = []
    for v in ([out.get(k) for k in ('ordre', 'order', 'ordre_de_passage', 'playlist', 'morceaux')] + list(out.values())
              if isinstance(out, dict) else [out]):
        r = list(dict.fromkeys(x for x in nums(v) if 0 <= x < n))
        if len(r) > len(best):
            best = r
    return best


def ai_parse(txt, n):
    """Réponse de l'IA -> (ordre, dictionnaire). Erreur si l'ordre est inutilisable : le modèle suivant est alors essayé."""
    txt = txt or ''
    try:
        out = json.loads(txt[txt.find('{'):txt.rfind('}') + 1])
    except ValueError:  # JSON abîmé ou coupé : on sauve au moins l'ordre
        m = re.search(r'"(?:ordre|order)"\s*:\s*\[([^\]]*)', txt)
        out = {'ordre': re.findall(r'\d+', m.group(1)) if m else []}
    o = ai_order(out, n)
    if len(o) < n * 0.6:
        raise RuntimeError(f'ordre incomplet ({len(o)}/{n}), début reçu : {" ".join(txt.split())[:120]}')
    return o, out if isinstance(out, dict) else {}


def ai_gemini(prompt, check):
    last = None
    for m in GEMINI_MODELS:
        for conf in ({'responseMimeType': 'application/json', 'responseJsonSchema': AI_SCHEMA}, {'responseMimeType': 'application/json'}):
            try:
                out = post_json(f'https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent',
                                {'contents': [{'parts': [{'text': prompt}]}], 'generationConfig': conf}, {'x-goog-api-key': AI_GEMINI})
                parts = out['candidates'][0]['content']['parts']
                return check(''.join(p.get('text', '') for p in parts if not p.get('thought')))
            except ApiError as e:
                last = e
                if e.code in (0, 401, 403) or ai_reason(e).startswith('clé'):
                    raise
                if e.code == 400:
                    continue  # forme refusée : on redemande sans
            except (RuntimeError, ValueError, LookupError, TypeError) as e:
                last = e
            log('IA Gemini', m, ':', str(last)[:300])
            break  # modèle suivant
    raise last or RuntimeError('aucun modèle Gemini')


AI_MISTRAL = os.environ.get('DJMIX_MISTRAL_KEY', '').strip()
MISTRAL_MODELS = [m for m in os.environ.get('DJMIX_MISTRAL_MODELS', 'mistral-medium-latest,mistral-small-latest,ministral-8b-latest').split(',') if m]


def ai_mistral(prompt, check):
    last = None
    for m in MISTRAL_MODELS:
        for fmt in ({'type': 'json_schema', 'json_schema': {'name': 'mix', 'strict': True, 'schema': AI_SCHEMA}}, {'type': 'json_object'}):
            try:
                out = post_json('https://api.mistral.ai/v1/chat/completions',
                                {'model': m, 'messages': [{'role': 'user', 'content': prompt}], 'temperature': 0.4, 'max_tokens': 6000,
                                 'response_format': fmt}, {'Authorization': 'Bearer ' + AI_MISTRAL})
                c = out['choices'][0]['message']['content']
                if isinstance(c, list):  # réponse en morceaux
                    c = ''.join(x.get('text', '') for x in c if isinstance(x, dict) and isinstance(x.get('text'), str))
                return check(c)
            except ApiError as e:
                last = e
                if e.code in (0, 401):
                    raise
                if e.code in (400, 422):
                    continue  # forme refusée : on redemande plus simplement
            except (RuntimeError, ValueError, LookupError, TypeError) as e:
                last = e
            log('IA Mistral', m, ':', str(last)[:300])
            break  # modèle suivant (403 = modèle absent de l'offre gratuite)
    raise last or RuntimeError('aucun modèle Mistral')


def ai_providers():
    out = []
    if AI_KEY:
        out.append(('Groq', ai_groq))
    if AI_MISTRAL:
        out.append(('Mistral', ai_mistral))
    if AI_GEMINI:
        out.append(('Gemini', ai_gemini))
    return out


def ask_ai(tr, order, journal=None, why=None):
    """IA gratuites en cascade (Groq, Mistral puis Gemini) : ordre + transition de chaque enchaînement. None si aucune ne répond."""
    if journal is None:
        journal = []
    why = [] if why is None else why
    if not ai_providers():
        why.append('aucune clé d\'IA sur le serveur')
        return None
    if len(tr) > AI_MAX:  # grande liste : l'IA travaille le début, la suite garde l'ordre calculé
        head, rest = order[:AI_MAX], order[AI_MAX:]
        r = ask_ai([tr[k] for k in head], list(range(len(head))), journal, why)
        if not r:
            return None
        o = [head[k] for k in r['order']] + rest
        tx = [x for x in r['trans']] + [''] * len(rest)
        r.update(order=o, trans=vary(tx, [tr[k]['info'] for k in o], r['by']))
        return r
    mx = max(1e-9, max(x['info']['energy'] for x in tr))
    # une ligne courte par titre : l'offre gratuite de Groq limite la taille question + réponse
    clean = lambda t: ' '.join(t.rsplit('.', 1)[0].replace('|', ' ').split())[:45]  # noqa
    rows = [f"{i}|{clean(t['name'])}|{round(t['info']['bpm'] or 0)}|{t['info'].get('camelot') or '?'}|"
            f"{round(10 * t['info']['energy'] / mx)}|{t['info']['intro']}|{t['info']['outro']}" for i, t in enumerate(tr)]
    n = len(tr)
    prompt = (
        "Tu es un DJ de club professionnel, inventif. Voici les morceaux, un par ligne : numéro|titre|BPM|Camelot|énergie sur 10|mesures d'intro|mesures de fin. Propose l'ordre de passage du meilleur mix : "
        "tempos proches, tonalités compatibles sur la roue de Camelot (même numéro, ±1, ou A/B du même numéro), "
        "énergie qui monte jusqu'aux deux tiers puis redescend légèrement. Pour chaque enchaînement choisis : "
        "une technique parmi fade (mix EQ, échange des basses), filter (mix au filtre), layer (Intro filtrée : le suivant entre tôt, filtré et sans basses, "
        "sous le titre en cours, puis le filtre s'ouvre ; tempos proches seulement), swap (inversion des basses d'un coup sur le temps fort), echo (sortie en écho), "
        "roll (boucle qui accélère puis drop, quand l'énergie monte), riser (montée puis drop), cut (coupe nette sur le temps), "
        "loop (Loop Transition : la dernière mesure tourne en boucle pendant que le suivant arrive), "
        "beatdrop (Beat Drop : coupe sur le temps et le suivant arrive directement sur son refrain ou son drop), "
        "brake ou spin (arrêt vinyle ou backspin, surtout si les tempos diffèrent de plus de 8 %) ; "
        "une durée en mesures pour fade et filter : 8 ou 12 (jamais plus de 12), pour loop : 4 ou 8 ; "
        "et un effet parmi reverb (réverb sur le titre qui part), delay (delay en sortie), "
        "phaser ou flanger (sur le titre qui part pendant le mélange), hpf (filtre passe-haut qui vide le titre qui part), "
        "repeat (beat repeat : le dernier temps se répète avant l'arrivée du suivant), duck (jeu de volume : le titre en cours baisse juste avant l'arrivée), scratch (Scratch Intro : petit scratch d'un extrait du suivant juste avant son arrivée), "
        "tease (vocal tease : 8 mesures avant le passage, un court extrait du refrain suivant annonce la suite ; seulement si tempos proches et tonalités compatibles), ou \"\" pour aucun (au plus un enchaînement sur trois). "
        "Utilise toute la palette (Echo Out = echo, Filter Sweep = filter, Quick Cut = cut, Loop Transition = loop, Beat Drop = beatdrop), "
        "mais RÉFLÉCHIS chaque passage comme un DJ pro, jamais au hasard : regarde l'écart de tempo, la compatibilité des tonalités, "
        "la différence d'énergie et la structure (intro du suivant, fin du titre en cours). Repères : longue intro + tonalités compatibles = fade long ; "
        "tonalités qui frottent = filter ; titre sans outro = loop ; énergie qui monte et drop = roll, riser ou beatdrop ; "
        "suivant sans intro = cut ; suivant plus calme = echo ; tempos très différents = echo, brake ou spin ; "
        "tease seulement si tonalités compatibles ; scratch avant une entrée franche (cut, beatdrop, echo). "
        "Varie au maximum : jamais deux fois de suite la même technique, ni la même combinaison technique et durée sur trois enchaînements, "
        "environ la moitié de mélanges longs (fade ou filter) et l'autre moitié d'effets variés. "
        f"Ordre calculé de départ : {order}. L'ordre doit contenir les {n} numéros de 0 à {n - 1}, chacun une seule fois. "
        "Réponds UNIQUEMENT en JSON compact, sans explication : {\"ordre\": [liste des numéros, en nombres entiers], \"transitions\": [une chaîne « technique/mesures/effet » par enchaînement, par exemple \"fade/12/\" ou \"cut/0/scratch\"], "
        "\"histoire\": \"une phrase simple en français qui décrit le mix\"}.\n" + '\n'.join(rows))
    for name, fn in ai_providers():
        try:
            o, out = fn(prompt, lambda txt: ai_parse(txt, n))
            got, seen = len(o), set(o)
            # les titres oubliés par l'IA reprennent leur place de l'ordre calculé
            for v in order:
                if v not in seen:
                    pos = order.index(v)
                    prev = next((order[j] for j in range(pos - 1, -1, -1) if order[j] in seen), None)
                    o.insert(o.index(prev) + 1 if prev is not None else 0, v)
                    seen.add(v)
            trs = out.get('transitions') or out.get('transition') or []
            tx = [ai_trans(x) for x in trs][:n - 1] if isinstance(trs, list) else []
            tx = vary(tx + [''] * (n - 1 - len(tx)), [tr[k]['info'] for k in o], name)
            journal.append(f'{name} : OK')
            log('IA', name, 'OK', got, 'numéros rendus')
            return dict(order=o, trans=tx + [''] * (n - 1 - len(tx)), story=str(out.get('histoire', ''))[:200], by=name)
        except Exception as e:  # noqa
            journal.append(f'{name} : {str(e)[:260]}')
            why.append(f'{name} : {ai_reason(e)}')
            log('IA', name, 'indisponible :', e)
    return None


FXS = ('tease', 'scratch', 'reverb', 'delay', 'phaser', 'flanger', 'hpf', 'repeat', 'duck')


def ai_trans(x):
    """Une transition de l'IA -> « technique/mesures/effet » (ex. « fade/12/laser »)."""
    if isinstance(x, dict):
        t = str(x.get('technique') or x.get('tech') or '').strip().lower()
        try:
            m = int(x.get('mesures') or 0)
        except (TypeError, ValueError):
            m = 0
        fx = str(x.get('effet') or '').strip().lower()
        why = clean_why(x.get('raison') or x.get('pourquoi') or '')
    else:
        p = [v.strip() for v in str(x).lower().split('/')] + ['', '']
        t, m, fx, why = p[0], int(p[1]) if p[1].isdigit() else 0, p[2], ''
    if t not in TECH:
        return ''
    return f"{t}/{m if m in (4, 8, 12) else (12 if m > 12 else 0)}/{fx if fx in FXS else ''}/{why}"


def judge(a, b, quick=False):
    """Le regard du DJ sur un passage : note chaque technique selon le tempo, la tonalité, l'énergie et la structure
    (intro du suivant, outro du titre en cours, drop). Retourne {technique: (note, raison)}."""
    d = bpm_match(a.get('bpm'), b.get('bpm'))
    sync = d <= 0.08
    cam = cam_dist(a.get('camelot'), b.get('camelot'))
    ck = cam <= 1
    dE = b['energy'] / a['energy'] if a.get('energy') and b.get('energy') else 1
    bi, ao, drop = b.get('intro', 0), a.get('outro', 0), bool(b.get('drop'))
    up, down = dE > 1.12, dE < 0.85
    r = {}
    if sync:
        r['fade'] = ((3.2 if bi >= 8 and ck else 2.4 if bi >= 8 else 1.6 if ck else 1.0) - (1.5 if quick else 0),
                     f"intro de {bi} mesures et tonalités compatibles : long mélange des basses" if bi >= 8 and ck
                     else f"intro de {bi} mesures : mélange progressif" if bi >= 8 else "tempos calés : mélange en douceur")
        r['swap'] = ((2.6 if ck else 1.9) + (0.3 if dE > 1.05 else 0) - (0.3 if quick else 0), "inversion des basses d'un coup sur le temps fort : le suivant prend la place")
        r['layer'] = ((2.75 if ck else 2.2) + (0.2 if bi >= 8 else 0) - (0.6 if quick else 0),
                      "le suivant entre filtré, sans basses, sous le titre en cours bien avant la transition, puis le filtre s'ouvre")
        r['filter'] = ((2.8 if not ck else 2.0) - (0.8 if quick else 0),
                       "tonalités qui ne vont pas ensemble : le filtre masque le frottement" if not ck else "transition filtrée, toute en souplesse")
        r['loop'] = (2.9 if ao < 4 else 1.4, "le titre finit sans outro : on fait tourner sa dernière mesure pendant que le suivant arrive"
                     if ao < 4 else "on boucle la dernière mesure pour tenir le groove")
        r['roll'] = (3.0 if up and drop else 1.0, "le suivant a plus d'énergie : boucle qui accélère puis on lâche son drop"
                     if up and drop else "boucle qui accélère")
        r['riser'] = (2.6 if up and bi >= 4 else 0.9, "énergie qui monte : montée puis drop" if up else "montée puis drop")
        r['beatdrop'] = (3.1 if drop and up else 2.0 if drop and quick else 1.3 if drop else 0.0,
                         "le suivant arrive direct sur son drop, plus fort que le titre en cours" if drop and up
                         else "on tombe directement sur le refrain du suivant")
        r['cut'] = (2.6 if bi < 4 else 2.2 if quick else 1.0, "le suivant démarre fort sans intro : coupure nette sur le temps"
                    if bi < 4 else "coupure franche sur le temps")
        r['echo'] = (2.7 if down else 1.0, "le suivant est plus calme : le titre s'éteint en écho" if down else "sortie en écho")
    else:
        why = f"tempos trop éloignés ({round(a.get('bpm') or 0)} → {round(b.get('bpm') or 0)} BPM)"
        r['echo'] = (3.0 if not up else 2.4, why + " : le titre s'éteint en écho et le suivant repart propre")
        r['brake'] = (2.8 if down else 2.0, why + " : arrêt vinyle, puis le suivant démarre")
        r['spin'] = (2.9 if up else 2.0, why + " : backspin énergique avant le suivant")
        r['filter'] = (2.0, why + " : le filtre cache la différence de tempo")
    return r


def judge_fx(a, b, t, avoid=''):
    """Effet ajouté seulement quand il apporte quelque chose. Retourne (effet, note, raison)."""
    sync = bpm_match(a.get('bpm'), b.get('bpm')) <= 0.08
    ck = cam_dist(a.get('camelot'), b.get('camelot')) <= 1
    dE = b['energy'] / a['energy'] if a.get('energy') and b.get('energy') else 1
    c = []
    if sync and ck and t in ('fade', 'filter', 'loop') and dE >= 0.9:
        c.append(('tease', 2.8, 'teaser vocal du refrain suivant'))
    if t in ('cut', 'beatdrop', 'echo', 'brake'):
        c.append(('scratch', 2.5, 'scratch du suivant avant son entrée'))
    if t in ('roll', 'riser', 'beatdrop') and dE > 1.25:
        c.append(('horn', 2.2, 'gros moment d\'énergie : corne'))
    if t in ('fade', 'loop') and dE > 1.15:
        c.append(('drop', 2.0, 'impact au moment où les basses changent'))
    if t == 'spin':
        c.append(('laser', 2.0, 'laser sur le backspin'))
    if t == 'riser' and dE > 1.4:
        c.append(('siren', 1.9, 'sirène pour la montée'))
    if t in ('cut', 'beatdrop'):
        c.append(('repeat', 2.6 if dE >= 1 else 2.3, 'beat repeat juste avant la coupure'))
    if t == 'brake':
        c.append(('reverb', 2.6, 'réverb qui fait traîner la fin du titre'))
    if t == 'echo' and not sync:
        c.append(('delay', 2.4, 'delay sur la sortie, les tempos ne collent pas'))
    if t == 'fade' and dE < 0.95:
        c.append(('hpf', 2.1, 'passe-haut sur le titre qui part, le suivant est plus calme'))
    if t == 'fade' and sync and ck and 0.95 <= dE <= 1.05:
        c.append(('phaser', 1.9, 'phaser léger pendant le mélange'))
    if t == 'filter' and sync:
        c.append(('flanger', 2.0, 'flanger dans le filtre'))
    if t == 'loop':
        c.append(('delay', 2.2, 'delay en sortie de boucle'))
    if t == 'spin':
        c.append(('reverb', 1.8, 'réverb sur le backspin'))
    # Samuel veut beaucoup d'effets : chaque technique a toujours un effet qui lui va
    base = {'fade': ('phaser', 'phaser pendant le mélange'), 'filter': ('flanger', 'flanger dans le filtre'), 'echo': ('reverb', 'réverb sur la sortie en écho'),
            'loop': ('delay', 'delay en sortie de boucle'), 'roll': ('horn', 'corne sur le roll'), 'riser': ('siren', 'sirène pour la montée'),
            'cut': ('repeat', 'beat repeat avant la coupure'), 'beatdrop': ('drop', 'impact sur le drop'), 'brake': ('reverb', 'réverb qui fait traîner la fin'),
            'spin': ('laser', 'laser sur le backspin')}
    if t in base:
        c.append((base[t][0], 1.7, base[t][1]))
    for alt, why in (('reverb', 'réverb sur le titre qui part'), ('delay', 'delay sur la sortie'), ('hpf', 'passe-haut sur le titre qui part')):
        c.append((alt, 1.6, why))
    if t in ('cut', 'beatdrop', 'swap', 'riser', 'roll'):
        c.append(('duck', 1.75, "jeu de volume : le titre baisse juste avant pour faire exploser l'arrivée"))
    c = [x for x in c if x[0] != avoid and x[0] not in ('horn', 'siren', 'laser', 'drop')]  # Samuel : pas de sons ajoutés
    return max(c, key=lambda x: x[1]) if c else ('', 0, '')


def hot_of(x, info):
    """Quick Mix : le passage le plus « reconnaissable » (fenêtre de 8 mesures la plus forte et brillante, qui revient
    ailleurs dans le titre = refrain). Retourne des secondes, sur un 1er temps."""
    dur = len(x) / SR
    if not info.get('bpm'):
        return dur * 0.35
    B, db = 4 * 60 / info['bpm'], info.get('db', 0)
    m = x[::4].mean(axis=1).astype(np.float32)
    sr = SR / 4
    lo = lfilter([0.02], [1, -0.98], m)
    hi = np.diff(m, prepend=0)
    nb = int((dur - db) / B)
    E, H, L = np.zeros(nb), np.zeros(nb), np.zeros(nb)
    for k in range(nb):
        a, b = int((db + k * B) * sr), int((db + (k + 1) * B) * sr)
        if b <= a:
            continue
        E[k], H[k], L[k] = np.sqrt(np.mean(m[a:b] ** 2)), np.sqrt(np.mean(hi[a:b] ** 2)), np.sqrt(np.mean(lo[a:b] ** 2))
    E, H, L = E / (E.max() or 1), H / (H.max() or 1), L / (L.max() or 1)
    W = 8
    sig = lambda k: np.concatenate([E[k:k + W], H[k:k + W], L[k:k + W]])  # noqa
    sc = []
    for k in range(0, nb - W + 1, 2):
        at = db + k * B
        if at < dur * 0.08 or at + W * B > dur * 0.85:
            continue
        v = np.mean(E[k:k + W] + 0.6 * H[k:k + W] + 0.5 * L[k:k + W])
        me, rep = sig(k), 0.0
        for q in range(0, nb - W + 1, 4):
            if abs(q - k) >= 16:
                o = sig(q)
                rep = max(rep, float(me @ o / (np.linalg.norm(me) * np.linalg.norm(o) or 1)))
        sc.append((k, v * (1 + 0.35 * max(0.0, rep - 0.9) * 10), at))
    if not sc:
        return dur * 0.35
    best = max(c[1] for c in sc)
    pick = next((c for c in sc if c[1] >= best * 0.94 and c[0] % 4 == 0), max(sc, key=lambda c: c[1]))
    return pick[2]


QM_BARS = {'swap': 4, 'layer': 8, 'fade': 4, 'filter': 4, 'loop': 2, 'echo': 1, 'roll': 2, 'riser': 2, 'cut': 0, 'beatdrop': 0, 'brake': 1, 'spin': 1}
QM_BARS_LONG = {'swap': 8, 'layer': 12, 'fade': 8, 'filter': 8, 'loop': 4, 'echo': 1, 'roll': 2, 'riser': 4, 'cut': 0, 'beatdrop': 0, 'brake': 1, 'spin': 1}


_BE = {}


def bar_energy(x, info):
    """Énergie de chaque mesure (à partir du 1er temps), gardée en mémoire pour les titres en cours."""
    k = id(x)
    if k in _BE:
        return _BE[k]
    B, db = 4 * 60 / info['bpm'], info.get('db', 0)
    m = x[::8].mean(axis=1)
    sr = SR / 8
    nb = max(0, int((len(x) / SR - db) / B))
    E = np.zeros(nb)
    for i in range(nb):
        seg = m[int((db + i * B) * sr):int((db + (i + 1) * B) * sr)]
        E[i] = float(np.sqrt(np.mean(seg * seg))) if len(seg) else 0.0
    if len(_BE) > 6:
        _BE.clear()
    _BE[k] = E
    return E


def exit_point(E, a, frm, goal, bars, now, B):
    """Le meilleur moment pour sortir d'un extrait, à quelques secondes de la durée voulue : fin de phrase,
    changement de section, titre qui retombe (même logique que le téléphone)."""
    if E is None or not len(E):
        return None
    db, w, mx = a['db'], 7.0, max(float(E.max()), 1e-9)  # ±7 s autour de la durée voulue, comme le téléphone
    k0, best = round((frm - db) / B), None
    for k in range(4, 65):
        sec = k * B
        off = sec - goal
        if abs(off) > w:
            continue
        ke = k0 + k
        e = db + ke * B
        at = e - bars * B
        if at < now + 0.3 or e + B > a['end'] or ke < 1 or ke >= len(E):
            continue
        cur, prev = E[ke] / mx, E[ke - 1] / mx
        prev2 = E[ke - 2] / mx if ke > 1 else prev
        phrase = 1.4 if ke % 16 == 0 else 1.2 if ke % 8 == 0 else 0.6 if ke % 4 == 0 else -0.4
        change = abs(cur - prev) * 2.5
        dip = 0.9 if cur < prev * 0.75 and prev2 > cur else 0
        peak = -0.6 if cur > prev * 1.3 else 0
        sc = phrase + change + dip + peak - abs(off) / w * 1.2
        why = ('fin de phrase de 8 mesures' if ke % 8 == 0 else 'fin de phrase de 4 mesures' if ke % 4 == 0 else 'sur la mesure') + \
              (', juste quand le titre retombe' if dip else ', au changement de section' if change > 0.6 else '')
        if best is None or sc > best[0]:
            best = (sc, at, sec, why)
    return best


def entry_point(E, b, h):
    """L'entrée du suivant : le début de son passage fort, sur la mesure où l'énergie décolle."""
    if E is None or not len(E):
        return h, 1.0
    BT, db = 4 * 60 / b['bpm'], b.get('db', 0)
    kh, best = round((h - db) / BT), None
    for k in range(kh - 4, kh + 5):
        if k < 1 or k >= len(E) - 8:
            continue
        rise = E[k] / max(E[k - 1], 1e-9)
        sc = min(2, rise - 1) * 1.5 + (0.6 if k % 8 == 0 else 0.35 if k % 4 == 0 else -0.5) - abs(k - kh) * 0.08
        if best is None or sc > best[0]:
            best = (sc, db + k * BT, rise)
    return (best[1], best[2]) if best else (h, 1.0)


def qm_plan(a, b, now, quick, frm, hist, hot_b, st, target=20, Ea=None, Eb=None):
    """Quick Mix : extrait de 8 ou 12 mesures (au plus près de 17 s) à partir de frm, puis transition courte et réfléchie
    vers le passage fort du suivant."""
    T = 60 / a['bpm']
    B = 4 * T
    db = a['db']
    long, mid = target >= 40, target >= 30
    notes = judge(a, b, quick or not mid)
    last, rec = (hist[-1] if hist else ''), hist[-4:]
    f = 1 if target <= 20 else 0.5 if target <= 30 else 0
    boost = {'cut': 0.5 * f, 'beatdrop': 0.6 * f, 'roll': 0.4 * f, 'echo': 0.2 * f, 'spin': 0.3 * f, 'loop': 0.2,
             'filter': 0.1 + (0.3 if long else 0), 'riser': 0.1, 'fade': -0.6 * f + (0.4 if long else 0)}
    style = max(notes, key=lambda k: notes[k][0] + boost.get(k, 0) - (9 if k == last else 0) - 0.8 * rec.count(k))
    if bpm_match(a['bpm'], b['bpm']) > 0.01 and style in ('fade', 'filter', 'roll', 'riser', 'cut', 'loop', 'beatdrop', 'layer', 'swap'):
        style = 'echo' if style != 'filter' else 'filter'
    why = notes.get(style, (0, ''))[1]
    fx, sc, fwhy = judge_fx(a, b, style)
    if fx == st.get('fx'):
        fx, sc, fwhy = judge_fx(a, b, style, avoid=fx)
    fx = fx if fx and fx != 'tease' and sc >= 1.6 else ''
    if fx:
        why += ' + ' + fwhy
    bars = (QM_BARS_LONG if mid else QM_BARS)[style]
    goal = 17 if target <= 20 else target
    nb = min(range(4, 49, 4), key=lambda n: abs(n * B - goal))
    f0 = db + round((frm - db) / B) * B
    at = f0 + nb * B - bars * B
    if not quick:
        x = exit_point(Ea, a, frm, goal, bars, now, B)
        if x:
            at = x[1]
            why += f' · sortie à {round(x[2])} s, {x[3]}'
    if quick or at < now + 0.3:
        at = db + np.ceil((now + 0.3 - db) / B) * B
    if at + (bars + 1) * B > a['end']:
        at = max(now + 0.3, a['end'] - (bars + 1) * B)
    overlap = style in ('fade', 'filter', 'loop', 'layer', 'swap')
    BT = 4 * 60 / b['bpm']
    lead = min(8, (nb - 8) // 8 * 4) if long else 0  # extrait long : on commence avant le passage fort
    hot_b, rise = entry_point(Eb, b, hot_b)
    if rise > 1.25:
        why += ' · entrée pile quand le suivant décolle'
    s0 = max(b.get('db', 0), hot_b - lead * BT)
    in_at = max(0.0, s0 - bars * BT) if overlap else s0
    return dict(style=style, bars=bars, pre=0 if overlap else bars, at=float(at), in_at=float(in_at),
                why=f'Quick Mix IA {target} s : ' + why, T=T, fx=fx, start=float(s0))


def clean_why(w):
    return ' '.join(str(w or '').replace('/', ' ').split())[:140]


def vary(tx, infos, seed=''):
    """Choix réfléchi de chaque enchaînement : on garde l'idée de l'IA si elle colle au passage, sinon la technique la
    mieux notée pour ce passage. Variété : jamais deux fois la même technique de suite, ni la même technique + durée
    sur 3 enchaînements, jamais plus de 12 mesures, un effet au plus un enchaînement sur trois (là où il sert le plus)."""
    rnd = random.Random(seed + str(len(tx)))
    out, hist = [], []
    for j, x in enumerate(tx):
        t, m, fx, why = (x.split('/') + ['', '', '', ''])[:4] if x else ('', '0', '', '')
        m = int(m) if str(m).isdigit() else 0
        a, b = (infos[j], infos[j + 1]) if j + 1 < len(infos) else ({}, {})
        if not a or not b:
            out.append((t or 'fade', m, '', clean_why(why)))
            hist.append((t, m))
            continue
        notes = judge(a, b)
        last = out[-1][0] if out else ''
        recent = [h[0] for h in hist[-3:]]

        def total(k):
            return notes[k][0] - (9 if k == last else 0) - 0.6 * recent.count(k) + rnd.random() * 0.3

        if t in notes and t != last and notes[t][0] >= 1.5:
            why = why or notes[t][1]  # l'IA a fait un choix qui tient la route : on le garde
        else:
            t = max(notes, key=total)
            why = notes[t][1]
        if t in ('fade', 'filter', 'layer', 'swap'):
            bi = b.get('intro', 0)
            if m not in (8, 12):
                m = 12 if bi >= 12 else 8
            same = [h for h in hist[-3:] if h[0] == t]
            if any(h[1] == m for h in same):
                m = next((v for v in (12, 8) if all(h[1] != v for h in same)), 8)
            if m == 16 and any(h[1] == 16 for h in hist[-3:]):  # 16 mesures : plus rare
                m = 12 if all(h != (t, 12) for h in hist[-3:]) else 8
        elif t == 'loop':
            m = m if m in (4, 8) else (8 if b['energy'] <= a['energy'] else 4)
        else:
            m = 0
        best = judge_fx(a, b, t)
        if fx not in FXS or (fx == 'tease' and best[0] != 'tease' and bpm_match(a['bpm'], b['bpm']) > 0.08):
            fx = ''
        if not fx and best[1] >= 1.7:
            fx = best[0]
        if fx and out and fx == out[-1][2]:
            alt = judge_fx(a, b, t, avoid=fx)
            fx = alt[0] if alt[1] >= 1.7 else ''
        if fx == best[0] and best[2] and best[2] not in why:
            why += ' + ' + best[2]
        out.append((t, m, fx, clean_why(why)))
        hist.append((t, m))
    return [f'{t}/{m}/{fx}/{w}' for t, m, fx, w in out]


def ai_job(key, share, folder, only=(), limit=0):
    job = JOBS[key]
    tmp = os.path.join(ROOT, 'ia-' + uuid.uuid4().hex[:6])
    os.makedirs(tmp, exist_ok=True)
    try:
        items = list_share(share, folder)
        if only:  # playlist Spotify : seulement ses titres
            names = set(only)
            items = [it for it in items if it[0] in names] or items
        if limit:  # test rapide
            items = items[:limit]
        job['total'] = len(items)
        tr = []
        from concurrent.futures import ThreadPoolExecutor

        def one(it):
            try:
                return dict(name=it[0], url=it[1], info=analyse_url(it[0], it[1], tmp))
            except Exception as e:  # noqa
                log('analyse impossible', it[0], e)
                return None

        with ThreadPoolExecutor(3) as ex:
            for r in ex.map(one, items):
                job['done'] += 1
                if r:
                    tr.append(r)
        if not tr:
            raise RuntimeError('aucun titre lisible')
        order = best_order(tr)
        job['state'] = 'ia'
        journal, why = [], []
        ai = ask_ai(tr, order, journal, why)
        job['journal'] = journal
        if ai:
            order, trans, story, by = ai['order'], ai['trans'], ai['story'], 'ia'
            job['ia_name'] = ai['by']
        else:
            trans, by = vary([''] * (len(order) - 1), [tr[k]['info'] for k in order], 'calcul'), 'calcul'
            story = ' ; '.join(why) + '. Ordre calculé : tempos proches, tonalités compatibles, énergie qui monte puis redescend.'
        tracks = [dict(name=tr[k]['name'], bpm=round(tr[k]['info']['bpm'], 1), key=tr[k]['info'].get('key'),
                       camelot=tr[k]['info'].get('camelot'), kv=2, dur=round(tr[k]['info']['dur'], 1),
                       style=(trans[j - 1] if j else '')) for j, k in enumerate(order)]
        job.update(state='prêt', fin=time.time(), by=by, story=story, tracks=tracks)
        log('Mix IA prêt', len(tracks), 'titres, par', by)
    except Exception as e:  # noqa
        job.update(state='erreur', error=str(e))
        log('Mix IA erreur', e)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def ai_mix(share, folder, only=(), limit=0):
    key = share + '|' + folder + '|' + '\n'.join(only) + '|' + str(limit)
    job = JOBS.get(key)
    # sans IA, le résultat n'est gardé qu'une minute : relancer Mix IA redemande à l'IA (les titres déjà écoutés restent en mémoire)
    if not job or job['state'] == 'erreur' or (job['state'] == 'prêt' and time.time() - job.get('fin', job['t']) > (600 if job.get('by') == 'ia' else 60)):
        job = JOBS[key] = dict(state='analyse', done=0, total=0, t=time.time(), ai=bool(ai_providers()))
        threading.Thread(target=ai_job, args=(key, share, folder, only, limit), daemon=True).start()
    return {k: v for k, v in job.items() if k not in ('t', 'fin')}


SESSION = {'s': None}
LAST = {'t': time.time()}  # dernière visite de l'appli (arrêt auto après 15 min sans écoute)
LOCK = threading.Lock()


def start_session(q):
    share = q.get('share', '')
    if not share_ok(share):
        raise ValueError('lien de partage refusé')
    with LOCK:
        old = SESSION['s']
        if old:
            old.stop_ev.set()
            threading.Timer(30, lambda: shutil.rmtree(old.dir, ignore_errors=True)).start()
        def num(k, d):
            try:
                return float(q.get(k, d))
            except ValueError:
                return float(d)
        vol = max(0.0, min(1.0, num('vol', 1)))
        s = Session(share, q.get('folder', ''), q.get('shuffle') == '1', q.get('style', 'smart'),
                    0 if q.get('beats') == 'rand' else int(q.get('beats', '32')) if q.get('beats', '32').isdigit() else 32,
                    q.get('first', ''), max(0.0, num('at', 0)), vol * vol, [n for n in q.get('only', '').split('\n') if n],
                    -1 if q.get('dur') == 'rand' else int(max(0, min(90, num('dur', 0)))))
        SESSION['s'] = s
        return s


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype='application/json', cache='no-store'):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', cache)
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send(204, b'')

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        if path.startswith('/djmix/'):
            path = path[6:]
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        LAST['t'] = time.time()
        s = SESSION['s']
        try:
            if path == '/api/health':
                nf = [e.stat().st_size for e in os.scandir(FILES_DIR) if e.name.endswith('.mp3')] if os.path.isdir(FILES_DIR) else []
                return self.send(200, {'ok': True, 'version': 32, 'analyses': len(INFO), 'ia': [n for n, _ in ai_providers()],
                                       'mp3': len(nf), 'mp3_mo': round(sum(nf) / 1048576), 'envois': STATS})
            if path == '/api/start':
                s = start_session(q)
                return self.send(200, s.status())
            if path == '/api/next':
                if s:
                    s.skip = True
                return self.send(200, s.status() if s else {'state': 'arrêt'})
            if path == '/api/stop':
                if s:
                    s.stop_ev.set()
                    SESSION['s'] = None
                return self.send(200, {'state': 'arrêt'})
            if path == '/api/volume':
                if s:
                    try:
                        v = max(0.0, min(1.0, float(q.get('v', '1'))))
                    except ValueError:
                        v = 1.0
                    s.gain = v * v  # courbe d'oreille
                return self.send(200, s.status() if s else {'state': 'arrêt'})
            if path == '/api/shuffle':
                if s:
                    s.set_shuffle(q.get('on') == '1')
                return self.send(200, s.status() if s else {'state': 'arrêt'})
            if path == '/api/aimix':
                share = q.get('share', '')
                if not share_ok(share):
                    raise ValueError('lien de partage refusé')
                j = ai_mix(share, q.get('folder', ''), [n for n in q.get('only', '').split('\n') if n], int(q.get('limit', '0')) if q.get('limit', '0').isdigit() else 0)
                if q.get('apply') == '1' and s and j.get('state') == 'prêt':
                    s.apply_ai(j['tracks'])
                if q.get('apply') == '0' and s:
                    s.ai_styles = {}
                return self.send(200, j)
            if path == '/api/file':  # l'iPhone télécharge ses MP3 par ici (gardés sur le VPS)
                url = q.get('url', '')
                if not share_ok(url):
                    raise ValueError('lien refusé')
                return send_file(self, url)
            if path == '/api/spotify':
                return self.send(200, spotify_playlist(q.get('url', ''), q.get('fresh') == '1'))
            if path == '/api/durations':
                share = q.get('share', '')
                if not share_ok(share):
                    raise ValueError('lien de partage refusé')
                return self.send(200, {'durations': durations(share), 'known': known(share), 'kv': 2})
            if path == '/api/status':
                return self.send(200, s.status() if s else {'state': 'arrêt'})
            m = re.match(r'^/live/([0-9a-f]{10})/(index\.m3u8|seg\d{5}\.ts)$', path)
            if m:
                f = os.path.join(ROOT, m.group(1), m.group(2))
                if not os.path.exists(f):
                    return self.send(404, {'error': 'absent'})
                with open(f, 'rb') as fh:
                    data = fh.read()
                if f.endswith('.m3u8'):
                    return self.send(200, data, 'application/vnd.apple.mpegurl')
                return self.send(200, data, 'video/mp2t', 'max-age=60')
            return self.send(404, {'error': 'inconnu'})
        except ValueError as e:
            return self.send(400, {'error': str(e)})
        except Exception as e:  # noqa
            return self.send(500, {'error': str(e)})


def test_ia(n=66):
    """docker exec djmix python3 /app/djmix_server.py testia : la même demande qu'une vraie playlist, sans rien écouter."""
    rnd = random.Random(4)
    tr = [dict(name=f'Artiste {i} - Une chanson des annees 80 numero {i}.mp3',
               info=dict(bpm=rnd.uniform(88, 140), camelot=f'{rnd.randint(1, 12)}{rnd.choice("AB")}', energy=rnd.uniform(0.1, 0.3),
                         intro=rnd.choice((0, 4, 8, 16)), outro=rnd.choice((0, 4, 8)), drop=rnd.random() > 0.5)) for i in range(n)]
    ok = False
    if not ai_providers():
        print("❌ aucune clé d'IA sur le serveur")
    for prov in ai_providers():
        journal = []
        globals()['ai_providers'] = lambda p=prov: [p]
        r = ask_ai(tr, best_order(tr), journal)
        ok = ok or bool(r)
        print('✅' if r else '❌', f'{prov[0]} : {n} titres classés' if r else ' ; '.join(journal))
    return ok


if __name__ == '__main__' and sys.argv[1:2] == ['testia']:
    sys.exit(0 if test_ia() else 1)

if __name__ == '__main__':
    os.makedirs(ROOT, exist_ok=True)
    port = int(os.environ.get('PORT', '8080'))
    cache_load()
    log('DJMix serveur sur le port', port)
    ThreadingHTTPServer(('', port), H).serve_forever()
