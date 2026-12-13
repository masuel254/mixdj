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
import json, os, random, re, shutil, subprocess, threading, time, urllib.parse, urllib.request, uuid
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
    req = urllib.request.Request(u, headers={'User-Agent': 'DJMix'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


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
            href = href.replace('&amp;', '&')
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
            self.x, self.info, self.tempo = x, info, r
        finally:
            os.remove(path)
        log('chargé', self.title, f"{self.info['bpm']:.2f} BPM", f'x{self.tempo:.3f}',
            f"intro {self.info['intro']} outro {self.info['outro']} mesures")
        return self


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


def plan(a, b, now, quick, chosen, max_bars, last_style):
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
    bars = {'fade': min(max_bars, b['intro'] // 4 * 4) if b['intro'] >= 8 else min(max_bars, 8),
            'filter': min(max_bars, 8), 'echo': 1, 'roll': 2, 'riser': 4, 'cut': 0, 'brake': 1, 'spin': 1}[style]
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
    def __init__(self, share, folder, shuffle, style, beats):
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
        self.gain = self.gain_now = 1.0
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

    def run(self):
        enc = None
        try:
            items = list_share(self.share, self.folder)
            self.items = items
            if not items:
                raise RuntimeError('aucun MP3 trouvé dans ce partage')
            if self.shuffle:
                random.shuffle(items)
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
                enc.stdin.write((np.clip(block, -1, 1) * 32767).astype('<i2').tobytes())
                written += len(block)

        p = int(cur.info['start'] * SR)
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
                        pl = plan(cur.info, nt.info, p / SR, quick, self.style, max_bars, last_style)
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
    return {n: round(DUR[u], 1) for n, u, _ in items if u in DUR}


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
        s = Session(share, q.get('folder', ''), q.get('shuffle') == '1', q.get('style', 'smart'),
                    int(q.get('beats', '32')) if q.get('beats', '32').isdigit() else 32)
        try:
            v = max(0.0, min(1.0, float(q.get('vol', '1'))))
            s.gain = s.gain_now = v * v
        except ValueError:
            pass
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
                return self.send(200, {'ok': True, 'version': 3})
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
            if path == '/api/durations':
                share = q.get('share', '')
                if not share_ok(share):
                    raise ValueError('lien de partage refusé')
                return self.send(200, {'durations': durations(share)})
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
    log('DJMix serveur sur le port', port)
    ThreadingHTTPServer(('', port), H).serve_forever()
