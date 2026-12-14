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
import html as html_mod, json, os, random, re, shutil, subprocess, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi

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

    crawl(share if share.endswith('/') else share + '/', '', 0)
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
        path = os.path.join(tmpdir, uuid.uuid4().hex + os.path.splitext(self.name)[1])
        with open(path, 'wb') as f:
            f.write(fetch(self.url, 180))
        try:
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
        finally:
            os.remove(path)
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
        'riser': 'Montée + drop', 'cut': 'Cut sur le temps', 'brake': 'Arrêt vinyle', 'spin': 'Backspin'}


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
                 'riser': 'roll', 'cut': 'echo', 'brake': 'echo', 'spin': 'echo'}[style]
    if not can_sync and style in ('fade', 'filter', 'roll', 'riser', 'cut'):
        style = 'echo' if style != 'filter' else 'filter'
    # Mix IA, tempos calés : l'IA choisit la technique et la durée (8, 12 ou 16 mesures pour un mélange)
    long_ai = ai and can_sync and not quick
    bars = {'fade': min(max_bars, b['intro'] // 4 * 4) if b['intro'] >= 8 else min(max_bars, 8),
            'filter': min(max_bars, 8), 'echo': 1, 'roll': 2, 'riser': 4, 'cut': 0, 'brake': 1, 'spin': 1}[style]
    if long_ai and style in ('fade', 'filter'):  # 8, 12 ou 16 mesures, toujours le même choix pour un même enchaînement
        h = 0
        for ch in str(ai):
            h = (h * 31 + ord(ch)) & 0xFFFFFFFF
        bars = min(max_bars, ai_bars if ai_bars >= 8 else [8, 12, 8, 12, 16][h % 5])
    if long_ai and style == 'riser' and ai_bars >= 8:
        bars = 8
    if quick:
        bars = min(bars, 2)
    overlap = style in ('fade', 'filter')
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
        if overlap:
            bars = max(1, min(bars, int((a['end'] - at) / B)))
    bdb, BT = b['db'], 4 * 60 / (b['bpm'] or 120)
    in_at = bdb
    if style in ('roll', 'riser', 'cut') and b['intro'] >= 4:
        in_at = b['drop']
    elif overlap and b['intro'] >= bars:
        in_at = b['drop'] - bars * BT
    return dict(style=style, bars=bars, pre=pre, at=at, in_at=max(0.0, in_at), why=why, T=T)


def render(style, A, B, T, bars):
    """Fabrique la transition. Retourne (audio, échantillons du suivant déjà joués)."""
    beat = int(T * SR)
    bar = 4 * beat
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
        y = np.concatenate([out, fit(B, m) + drop_boom()[:m]])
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
    def __init__(self, share, folder, shuffle, style, beats, first='', first_at=0.0, gain=1.0, only=None):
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

        p = int(cur.info['start'] * SR)
        if cur.name == self.first and self.first_at > 0:
            p = max(p, min(int(self.first_at * SR), int(cur.info['end'] * SR) - 30 * SR))
        self.state = 'lecture'
        max_bars = max(4, self.beats // 4)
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
                    if pl is None or self.skip:
                        quick = quick or self.skip
                        self.skip = False
                        tp = (self.ai_styles.get(nt.name) or '').split('/')
                        chosen = tp[0] if tp[0] in TECH else self.style
                        ai_bars = int(tp[1]) if len(tp) > 1 and tp[1].isdigit() else 0
                        pl = plan(cur.info, nt.info, p / SR, quick, chosen, max_bars, last_style, (cur.name + '>' + nt.name) if nt.name in self.ai_styles else '', ai_bars)
                        if nt.name in self.ai_styles:
                            pl['why'] = 'choix du Mix IA'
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
                p = q + used
                cur.x = None
                cur, i = nt, nidx
        except StopIteration:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


DUR = {}  # url -> durée en secondes (gardée tant que le serveur tourne)


def probe(url):
    try:
        out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0',
                              '-user_agent', 'DJMix', url], capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out) if out else 0.0
    except Exception:  # noqa
        return 0.0


def durations(share):
    """Durée de chaque MP3 du partage, lue dans l'en-tête du fichier (quelques Ko seulement)."""
    from concurrent.futures import ThreadPoolExecutor
    items = list_share(share)
    todo = [u for _, u, _ in items if u not in DUR]
    with ThreadPoolExecutor(8) as ex:
        for u, d in zip(todo, ex.map(probe, todo)):
            if d > 0:
                DUR[u] = d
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


def cache_load():
    if not CACHE_DIR:
        return
    try:
        with open(os.path.join(CACHE_DIR, 'analyses.json')) as f:
            d = json.load(f)
        if d.get('v') == ANALYSE_V:
            INFO.update(d.get('info', {}))
            log('analyses retrouvées :', len(INFO))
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
                json.dump({'v': ANALYSE_V, 'info': dict(INFO)}, f, default=lambda o: o.item() if hasattr(o, 'item') else str(o))
            os.replace(p + '.tmp', p)
        except OSError as e:
            log('cache non enregistré', e)


def analyse_url(name, url, tmpdir):
    if url in INFO:
        return INFO[url]
    path = os.path.join(tmpdir, uuid.uuid4().hex + os.path.splitext(name)[1])
    with open(path, 'wb') as f:
        f.write(fetch(url, 180))
    try:
        x = decode(path)
    finally:
        os.remove(path)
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
GEMINI_MODELS = [m for m in os.environ.get('DJMIX_GEMINI_MODELS', 'gemini-3.6-flash,gemini-3.5-flash,gemini-3.5-flash-lite,gemini-flash-latest').split(',') if m]


def post_json(url, body, headers, timeout=90):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST',
                                 headers=dict({'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0 DJMix'}, **headers))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        msg = e.read()[:300].decode('utf-8', 'replace')
        raise RuntimeError(f'HTTP {e.code} {msg}')


def ai_groq(prompt):
    body = {'model': AI_MODEL, 'messages': [{'role': 'user', 'content': prompt}], 'temperature': 0.4,
            'max_completion_tokens': 16000, 'reasoning_effort': 'low', 'response_format': {'type': 'json_object'}}
    hdr = {'Authorization': 'Bearer ' + AI_KEY}
    try:
        out = post_json('https://api.groq.com/openai/v1/chat/completions', body, hdr)
    except RuntimeError as e:
        if 'HTTP 400' not in str(e):
            raise
        # Groq refuse parfois son propre JSON (« Failed to validate JSON ») : on redemande sans contrainte de format
        body.pop('response_format', None)
        out = post_json('https://api.groq.com/openai/v1/chat/completions', body, hdr)
    ch = out['choices'][0]
    if ch.get('finish_reason') == 'length':
        raise RuntimeError('réponse coupée (trop longue)')
    return ch['message']['content']


def ai_order(out):
    """Retrouve l'ordre dans la réponse de l'IA, quelle que soit sa forme (ordre, order, liste d'objets…)."""
    def num(v):
        if isinstance(v, dict):
            v = next((v[k] for k in ('i', 'index', 'numero', 'numéro', 'n', 'id') if k in v), None)
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return int(v)
        if isinstance(v, str) and v.strip().lstrip('-').isdigit():
            return int(v.strip())
        return None
    cands = []
    if isinstance(out, list):
        cands.append(out)
    elif isinstance(out, dict):
        for k in ('ordre', 'order', 'ordre_de_passage', 'playlist', 'morceaux'):
            if isinstance(out.get(k), list):
                cands.append(out[k])
        cands += [v for v in out.values() if isinstance(v, list)]
    for c in cands:
        r = [num(v) for v in c]
        r = [v for v in r if v is not None]
        if len(r) >= max(2, len(c) * 0.6):
            return r
    return []


def ai_gemini(prompt):
    last = None
    for m in GEMINI_MODELS:
        try:
            out = post_json(f'https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent',
                            {'contents': [{'parts': [{'text': prompt}]}], 'generationConfig': {'responseMimeType': 'application/json'}},
                            {'x-goog-api-key': AI_GEMINI})
            parts = out['candidates'][0]['content']['parts']
            return ''.join(p.get('text', '') for p in parts if not p.get('thought'))
        except RuntimeError as e:
            last = e
            if 'HTTP 404' in str(e) or 'HTTP 400' in str(e):
                continue  # modèle retiré : on essaie le suivant
            raise
    raise last or RuntimeError('aucun modèle Gemini')


def ai_providers():
    out = []
    if AI_KEY:
        out.append(('Groq', ai_groq))
    if AI_GEMINI:
        out.append(('Gemini', ai_gemini))
    return out


def ask_ai(tr, order, journal=None):
    """IA gratuites en cascade (Groq puis Gemini) : ordre + transition de chaque enchaînement. None si aucune ne répond."""
    if journal is None:
        journal = []
    if not ai_providers():
        return None
    mx = max(1e-9, max(x['info']['energy'] for x in tr))
    rows = [{'i': i, 'titre': t['name'].rsplit('.', 1)[0][:60], 'bpm': round(t['info']['bpm']), 'cle': t['info'].get('camelot'),
             'energie': round(10 * t['info']['energy'] / mx, 1),
             'intro': t['info']['intro'], 'fin': t['info']['outro']} for i, t in enumerate(tr)]
    n = len(tr)
    prompt = (
        "Tu es un DJ de club professionnel, inventif. Voici les morceaux (i = numéro). Propose l'ordre de passage du meilleur mix : "
        "tempos proches, tonalités compatibles sur la roue de Camelot (même numéro, ±1, ou A/B du même numéro), "
        "énergie qui monte jusqu'aux deux tiers puis redescend légèrement. Pour chaque enchaînement choisis : "
        "une technique parmi fade (mix EQ, échange des basses), filter (mix au filtre), echo (sortie en écho), "
        "roll (boucle qui accélère puis drop, quand l'énergie monte), riser (montée puis drop), cut (coupe nette sur le temps), "
        "brake ou spin (arrêt vinyle ou backspin, surtout si les tempos diffèrent de plus de 8 %) ; "
        "une durée en mesures pour fade et filter : 8, 12 ou 16 (16 plus rare) ; "
        "et un effet sonore parmi horn (corne), siren (sirène), laser, drop, ou \"\" pour aucun (au plus un enchaînement sur trois). "
        "Varie au maximum : jamais deux fois de suite la même technique, ni la même combinaison technique et durée sur trois enchaînements, "
        "environ la moitié de mélanges longs (fade ou filter) et l'autre moitié d'effets variés. "
        f"Ordre calculé de départ : {order}. L'ordre doit contenir les {n} numéros de 0 à {n - 1}, chacun une seule fois. "
        "Réponds UNIQUEMENT en JSON : {\"ordre\": [...], \"transitions\": [{\"technique\": \"fade\", \"mesures\": 12, \"effet\": \"\"}, ... un objet par enchaînement], "
        "\"histoire\": \"une phrase simple en français qui décrit le mix\"}.\n" + json.dumps(rows, ensure_ascii=False))
    for name, fn in ai_providers():
        try:
            txt = fn(prompt)
            txt = txt[txt.find('{'):txt.rfind('}') + 1]
            out = json.loads(txt)
            if not isinstance(out, dict):
                out = {'ordre': out}
            raw = ai_order(out)
            seen, o = set(), []
            for v in raw:
                if 0 <= v < n and v not in seen:
                    seen.add(v)
                    o.append(v)
            if len(o) < n * 0.6:
                keys = ', '.join(list(out)[:6]) if isinstance(out, dict) else type(out).__name__
                raise RuntimeError(f'ordre incomplet ({len(o)}/{n}, reçu : {keys})')
            # les titres oubliés par l'IA reprennent leur place de l'ordre calculé
            for v in order:
                if v not in seen:
                    pos = order.index(v)
                    prev = next((order[j] for j in range(pos - 1, -1, -1) if order[j] in seen), None)
                    o.insert(o.index(prev) + 1 if prev is not None else 0, v)
                    seen.add(v)
            trs = out.get('transitions') or out.get('transition') or [x for x in (out.get('ordre') or out.get('order') or [])[1:] if isinstance(x, dict)]
            tx = [ai_trans(x) for x in trs if isinstance(trs, list)][:n - 1]
            tx = vary(tx + [''] * (n - 1 - len(tx)), [tr[k]['info']['bpm'] for k in o], name)
            journal.append(f'{name} : OK')
            log('IA', name, 'OK', len(raw), 'numéros rendus')
            return dict(order=o, trans=tx + [''] * (n - 1 - len(tx)), story=str(out.get('histoire', ''))[:200], by=name)
        except Exception as e:  # noqa
            journal.append(f'{name} : {str(e)[:160]}')
            log('IA', name, 'indisponible :', e)
    return None


FXS = ('horn', 'siren', 'laser', 'drop')


def ai_trans(x):
    """Une transition de l'IA -> « technique/mesures/effet » (ex. « fade/12/laser »)."""
    if isinstance(x, dict):
        t = str(x.get('technique') or x.get('tech') or '').strip().lower()
        try:
            m = int(x.get('mesures') or 0)
        except (TypeError, ValueError):
            m = 0
        fx = str(x.get('effet') or '').strip().lower()
    else:
        t, m, fx = str(x).strip().lower(), 0, ''
    if t not in TECH:
        return ''
    return f"{t}/{m if m in (4, 8, 12, 16) else 0}/{fx if fx in FXS else ''}"


def vary(tx, bpms, seed=''):
    """Anti-répétition : jamais deux fois la même technique de suite, ni la même technique + durée sur 3 enchaînements,
    durées des mélanges variées (8, 12, 16 ; 16 plus rare), pas le même effet deux fois de suite, effets pas trop souvent."""
    rnd = random.Random(seed + str(len(tx)))
    out, hist = [], []
    for j, x in enumerate(tx):
        t, m, fx = (x.split('/') + ['', '', ''])[:3] if x else ('', '0', '')
        m = int(m or 0)
        sync = j + 1 < len(bpms) and bpm_match(bpms[j], bpms[j + 1]) <= 0.08
        ok = ['fade', 'filter', 'echo', 'roll', 'riser', 'cut', 'fade', 'filter'] if sync else ['echo', 'filter', 'brake', 'spin']
        if t not in ok:
            t = rnd.choice(ok)
        if out and t == out[-1][0]:
            t = rnd.choice([v for v in ok if v != t])
        if t in ('fade', 'filter'):
            if m not in (8, 12, 16):
                m = rnd.choice([8, 12, 8, 12, 16])
            recent = [h for h in hist[-3:] if h[0] == t]
            if any(h[1] == m for h in recent):
                m = rnd.choice([v for v in (8, 12, 16) if all(h[1] != v for h in recent)] or [8])
            if m == 16 and any(h[1] == 16 for h in hist[-3:]):  # 16 mesures : plus rare
                m = rnd.choice([v for v in (8, 12) if all(h != (t, v) for h in hist[-3:])] or [12])
        else:
            m = 0
        if fx and out and fx == out[-1][2]:
            fx = rnd.choice([f for f in FXS if f != fx])
        if fx and sum(1 for h in out[-2:] if h[2]) >= 1:
            fx = ''
        out.append((t, m, fx))
        hist.append((t, m))
    return [f'{t}/{m}/{fx}' for t, m, fx in out]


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
        journal = []
        ai = ask_ai(tr, order, journal)
        job['journal'] = journal
        if ai:
            order, trans, story, by = ai['order'], ai['trans'], ai['story'], 'ia'
            job['ia_name'] = ai['by']
        else:
            trans, by = vary([''] * (len(order) - 1), [tr[k]['info']['bpm'] for k in order], 'calcul'), 'calcul'
            story = 'Ordre calculé : tempos proches, tonalités compatibles, énergie qui monte puis redescend.'
        tracks = [dict(name=tr[k]['name'], bpm=round(tr[k]['info']['bpm'], 1), key=tr[k]['info'].get('key'),
                       camelot=tr[k]['info'].get('camelot'), kv=2, dur=round(tr[k]['info']['dur'], 1),
                       style=(trans[j - 1] if j else '')) for j, k in enumerate(order)]
        job.update(state='prêt', by=by, story=story, tracks=tracks)
        log('Mix IA prêt', len(tracks), 'titres, par', by)
    except Exception as e:  # noqa
        job.update(state='erreur', error=str(e))
        log('Mix IA erreur', e)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def ai_mix(share, folder, only=(), limit=0):
    key = share + '|' + folder + '|' + '\n'.join(only) + '|' + str(limit)
    job = JOBS.get(key)
    if not job or job['state'] == 'erreur' or (job['state'] == 'prêt' and time.time() - job['t'] > 600):
        job = JOBS[key] = dict(state='analyse', done=0, total=0, t=time.time(), ai=bool(ai_providers()))
        threading.Thread(target=ai_job, args=(key, share, folder, only, limit), daemon=True).start()
    return {k: v for k, v in job.items() if k != 't'}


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
                    int(q.get('beats', '32')) if q.get('beats', '32').isdigit() else 32,
                    q.get('first', ''), max(0.0, num('at', 0)), vol * vol, [n for n in q.get('only', '').split('\n') if n])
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
                return self.send(200, {'ok': True, 'version': 13, 'analyses': len(INFO), 'ia': [n for n, _ in ai_providers()]})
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
            if path == '/api/file':  # secours : l'iPhone télécharge un MP3 par le serveur quand le relais échoue
                url = q.get('url', '')
                if not share_ok(url):
                    raise ValueError('lien refusé')
                safe = urllib.parse.quote(url, safe=":/%?=&#+@,;!$()*~")
                req = urllib.request.Request(safe, headers={'User-Agent': 'DJMix'})
                with urllib.request.urlopen(req, timeout=120) as r:
                    self.send_response(200)
                    self.send_header('Content-Type', 'audio/mpeg')
                    ln = r.headers.get('Content-Length')
                    if ln:
                        self.send_header('Content-Length', ln)
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    shutil.copyfileobj(r, self.wfile, 256 * 1024)
                return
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


if __name__ == '__main__':
    os.makedirs(ROOT, exist_ok=True)
    port = int(os.environ.get('PORT', '8080'))
    cache_load()
    log('DJMix serveur sur le port', port)
    ThreadingHTTPServer(('', port), H).serve_forever()
