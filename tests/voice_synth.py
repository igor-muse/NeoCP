"""Synthetic spoken-voice test signal with known defects (sibilants, plosives, breaths, clicks, a loud phrase,
clipping, 50 Hz hum) at known times."""
import numpy as np, soundfile as sf
def band_noise(n, sr, lo, hi, rng):
    x = rng.standard_normal(n)
    X = np.fft.rfft(x); f = np.fft.rfftfreq(n, 1/sr)
    X[(f < lo) | (f > hi)] = 0
    y = np.fft.irfft(X, n)
    return y / (np.sqrt(np.mean(y**2)) + 1e-12)
def vowel(n, sr, f0=120.0):
    t = np.arange(n)/sr
    y = np.zeros(n)
    for h in range(1, int(4000/f0)):
        f = f0*h
        g = sum(np.exp(-((f-F)/bw)**2) for F, bw in ((700,150),(1200,200),(2500,300))) + 0.05
        y += g*np.sin(2*np.pi*f*t + h)
    env = 0.6 + 0.4*np.sin(2*np.pi*4*t)
    y *= env
    w = int(0.02*sr); ramp = np.linspace(0,1,w); y[:w]*=ramp; y[-w:]*=ramp[::-1]
    return y / np.sqrt(np.mean(y**2))
def make(path, sr=48000, dur=40.0, seed=1):
    rng = np.random.default_rng(seed)
    n = int(sr*dur)
    x = rng.standard_normal(n) * 10**(-65/20)
    t = np.arange(n)/sr
    x += 10**(-70/20)*np.sqrt(2)*(np.sin(2*np.pi*50*t)+0.5*np.sin(2*np.pi*150*t))
    truth = {"phrases": [], "sib": [], "plo": [], "breath": [], "click": [], "loud": None, "clip": None}
    pos = 1.0
    k = 0
    while pos < dur - 4:
        L = 2.5
        lvl = -20.0
        if k == 6: lvl = -12.5; truth["loud"] = pos
        s = int(pos*sr); e = s + int(L*sr)
        x[s:e] += vowel(e-s, sr) * 10**(lvl/20)
        truth["phrases"].append(pos)
        if k % 2 == 0:
            ts = pos + 1.2; ss = int(ts*sr); se = ss + int(0.12*sr)
            env = np.hanning(se-ss)
            x[ss:se] += band_noise(se-ss, sr, 5500, 9000, rng)*env*10**((lvl+2)/20)*1.5
            truth["sib"].append(ts)
        if k % 3 == 1:
            ps = s; pe = ps + int(0.05*sr); tt = np.arange(pe-ps)/sr
            x[ps:pe] += 0.5*np.sin(2*np.pi*50*tt)*np.hanning(pe-ps)
            truth["plo"].append(pos)
        if k == 8:
            cs = s + int(1.0*sr); x[cs:cs+40] = 1.0; truth["clip"] = pos + 1.0
        gap_start = pos + L
        bs = int((gap_start + 0.35)*sr); be = bs + int(0.45*sr)
        if k % 2 == 1:
            x[bs:be] += band_noise(be-bs, sr, 400, 7000, rng)*np.hanning(be-bs)*10**(-34/20)
            truth["breath"].append(gap_start + 0.35)
        else:
            ci = int((gap_start + 0.6)*sr); x[ci] += 0.25; x[ci+1] -= 0.2
            truth["click"].append(gap_start + 0.6)
        pos += L + 1.3
        k += 1
    x = np.clip(x, -1, 1)
    sf.write(path, np.stack([x, x], axis=1).astype(np.float32), sr, subtype="FLOAT")
    return truth
