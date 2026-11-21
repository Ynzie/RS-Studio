"""lyric_fa.py - forced alignment of known lyric lines to an isolated vocal stem.

Run by lyrics_align.forced_align_lines() in the external Python that has
torch/torchaudio (the one demucs uses):
    python lyric_fa.py <vocals.wav> <lines.json> <out.json>
Uses torchaudio's MMS_FA aligner (multilingual wav2vec2, downloads ~1.2 GB on
first use). Writes {"lines": [{"t": start, "words": [[start, end] | null per
word], "score": average letter confidence}]} and prints @@FA_OK@@.
"""
import sys, json, re, wave, unicodedata, os
import numpy as np
import torch
import torchaudio

stem, lines_path, out_path = sys.argv[1:4]
torch.set_num_threads(max(1, os.cpu_count() or 1))
lines = json.load(open(lines_path, encoding="utf-8"))
ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen").split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def num_words(n):
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10])
    if n < 1000:
        return ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + num_words(n % 100))
    if n < 10000:
        return num_words(n // 1000) + " thousand" + ("" if n % 1000 == 0 else " " + num_words(n % 1000))
    return " ".join(ONES[int(d)] for d in str(n))


def spoken(tok):
    t = unicodedata.normalize("NFKD", tok)
    t = "".join(c for c in t if not unicodedata.combining(c)).lower().replace("’", "'")
    t = re.sub(r"\d+", lambda m: " " + num_words(int(m.group())) + " ", t)
    out = []
    for w in re.split(r"[\s\-–—/]+", t):
        w = re.sub(r"[^a-z']", "", w).strip("'")
        if w:
            out.append(w)
    return out


# audio: demucs writes 16-bit PCM wav
with wave.open(stem, "rb") as wf:
    sr, sw, ch, n = wf.getframerate(), wf.getsampwidth(), wf.getnchannels(), wf.getnframes()
    raw = wf.readframes(n)
dt = {1: np.uint8, 2: np.int16, 4: np.int32}[sw]
x = np.frombuffer(raw, dtype=dt).astype(np.float32)
if sw == 1:
    x = (x - 128.0) / 128.0
else:
    x /= float(2 ** (8 * sw - 1))
x = x.reshape(-1, ch).mean(1)
wav = torchaudio.functional.resample(torch.from_numpy(x), sr, 16000)

bundle = torchaudio.pipelines.MMS_FA
model = bundle.get_model(with_star=True).eval()
dic = bundle.get_dict(star="*")

SR = 16000
step, pad = 15 * SR, 1 * SR
outs = []
with torch.inference_mode():
    N = len(wav)
    for s in range(0, N, step):
        a, b = max(0, s - pad), min(N, s + step + pad)
        em, _ = model(wav[a:b].unsqueeze(0))
        em = em[0]
        fps = em.shape[0] / ((b - a) / SR)
        i0 = int(round((s - a) / SR * fps))
        i1 = i0 + int(round(min(step, N - s) / SR * fps))
        outs.append(em[i0:i1])
em = torch.cat(outs)
spf = len(wav) / SR / em.shape[0]

words, owner = [], []          # owner: (line, token) or None for "*"
for li, ln in enumerate(lines):
    words.append("*"); owner.append(None)
    for ti, tok in enumerate(ln.split()):
        for w in spoken(tok):
            if all(c in dic for c in w):
                words.append(w); owner.append((li, ti))
words.append("*"); owner.append(None)
tokens = [[dic[c] for c in w] for w in words]
flat = torch.tensor([t for w in tokens for t in w], dtype=torch.int32).unsqueeze(0)
ali, sc = torchaudio.functional.forced_align(em.unsqueeze(0).float(), flat, blank=0)
spans = torchaudio.functional.merge_tokens(ali[0], sc[0].exp())

res = [{"t": None, "words": [None] * len(ln.split()), "score": None} for ln in lines]
acc = [[] for _ in lines]
k = 0
for wi, tk in enumerate(tokens):
    sp = spans[k:k + len(tk)]
    k += len(tk)
    if owner[wi] is None or not sp:
        continue
    li, ti = owner[wi]
    t0, t1 = sp[0].start * spf, sp[-1].end * spf
    cur = res[li]["words"][ti]
    res[li]["words"][ti] = [t0, t1] if cur is None else [cur[0], t1]
    if res[li]["t"] is None:
        res[li]["t"] = t0
    acc[li] += [s.score for s in sp]
for li in range(len(lines)):
    if acc[li]:
        res[li]["score"] = float(sum(acc[li]) / len(acc[li]))
json.dump({"lines": res}, open(out_path, "w", encoding="utf-8"))
print("@@FA_OK@@")
