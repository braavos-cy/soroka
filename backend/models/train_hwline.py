# Training of soroka/pipeline/hwline.onnx, the handwriting line classifier (pipeline/handwriting.py). Not run by any
# build: the weights are trained once and kept in the repository (6 MB). Run in a container with torch, torchvision,
# pillow and numpy, with /w/data holding: pos_ru/ (Russian handwritten essay pages of Limerencii/russian-handwriting-ocr,
# cut into lines by the app's own Tesseract line finding), iam/ (IAM lines, Teklia/IAM-line), neg/ (lines of this
# archive's pages without handwriting); /w/pform the handwritten lines of a Greek/English form; /w/c + lab_*.json the
# test lines (labelled by hand, their pages not used in training). Then export to ONNX: input "image" N x 1 x 64 x 512
# grey in [0, 1], output "handwriting" N probabilities (sigmoid of the network's logit; the grey repeated to 3 channels).
# Result (2500 steps, 2026-12-17): AUC 0.92 on 60 handwritten lines vs 495 others; at 0.5 it finds 55 of 60.
"""Handwriting / not-handwriting classifier for line cut-outs. MobileNetV3-small (ImageNet weights), grey line on a
64 x 512 white canvas. Positives: Russian essays (cut the way the app cuts lines), IAM English lines, the Greek/English
form's handwritten lines, and printed lines with a piece of handwriting pasted in (forms). Negatives: lines from the
app's own pages that have no handwriting. Test: the labelled lines of 21 handwritten pages + 400 weak lines of other
pages (none of them, nor their pages, in training)."""
import glob, io, json, os, random, sys, time
import numpy as np, torch, torch.nn as nn, torchvision
from PIL import Image, ImageFilter, ImageOps
torch.set_num_threads(int(os.environ.get("THREADS", 3))); random.seed(0); torch.manual_seed(0)
H, W = 64, 512
D = "/w/data"
pos = sorted(glob.glob(f"{D}/pos_ru/*.png")) + sorted(glob.glob(f"{D}/iam/*.png")) + sorted(glob.glob("/w/pform/*.png"))
neg = sorted(glob.glob(f"{D}/neg/*.png"))
print(len(pos), "pos", len(neg), "neg", flush=True)
def load(p):
    im = Image.open(p).convert("L"); im.thumbnail((3000, 300)); return im
def cap(im):
    im.thumbnail((3000, 400)); return im

def fit(im, train):
    """The line scaled to 64 px tall; wider than 512: a window of it (random in training)."""
    s = H / im.height * (random.uniform(0.8, 1.15) if train else 1)
    im = im.resize((max(8, round(im.width * s)), max(8, round(im.height * s))), Image.BILINEAR)
    if im.height > H: y = random.randint(0, im.height - H) if train else (im.height - H) // 2; im = im.crop((0, y, im.width, y + H))
    out = []
    if im.width <= W: xs = [0]
    elif train: xs = [random.randint(0, im.width - W)]
    else: xs = list(range(0, im.width - W, W // 2)) + [im.width - W]
    for x in xs:
        c = Image.new("L", (W, H), 255); piece = im.crop((x, 0, x + min(W, im.width), im.height))
        c.paste(piece, (random.randint(0, W - piece.width) if train else 0, (H - piece.height) // 2)); out.append(c)
    return out

def degrade(im):
    a = np.asarray(im, np.float32)
    if random.random() < 0.5: a = 255 - (255 - a) * random.uniform(0.4, 1.3)  # fainter / darker ink
    if random.random() < 0.3: a = a * random.uniform(0.7, 1.0) + random.uniform(0, 40)  # grey paper
    if random.random() < 0.4: a = a + np.random.normal(0, random.uniform(3, 15), a.shape)
    im = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))
    if random.random() < 0.4: im = im.filter(ImageFilter.GaussianBlur(random.uniform(0.3, 1.2)))
    if random.random() < 0.3: im = im.rotate(random.uniform(-2, 2), fillcolor=255, resample=Image.BILINEAR)
    if random.random() < 0.5:
        b = io.BytesIO(); im.save(b, "JPEG", quality=random.randint(15, 85)); im = Image.open(b).convert("L")
    if random.random() < 0.15: im = im.point(lambda v: 0 if v < random.randint(110, 170) else 255)  # photocopy-black
    return im

def mixed():
    """A printed line with a stretch of handwriting pasted into it, as on a filled-in form."""
    base = load(random.choice(neg)); hw = load(random.choice(pos))
    s = base.height / hw.height * random.uniform(0.8, 1.6); hw = hw.resize((max(8, int(hw.width * s)), max(8, int(hw.height * s))))
    w = random.randint(min(hw.width, max(40, base.width // 4)), max(min(hw.width, base.width), 41))
    x = random.randint(0, max(0, hw.width - w)); hw = hw.crop((x, 0, x + w, hw.height))
    keep = random.randint(base.width // 4, base.width)  # how much of the printed line comes first
    c = Image.new("L", (keep + hw.width, max(base.height, hw.height)), 255)
    c.paste(base.crop((0, 0, keep, base.height)), (0, (c.height - base.height) // 2))
    c.paste(hw, (keep, (c.height - hw.height) // 2)); return cap(c)

def stacked():
    """Printed lines above and/or below a line with some handwriting: a cut-out that caught its neighbours."""
    mid = mixed() if random.random() < 0.6 else load(random.choice(pos))
    parts = [mid]
    for _ in range(random.randint(1, 2)):
        p = load(random.choice(neg)); s = mid.height / p.height * random.uniform(0.5, 1.0)
        p = p.resize((max(8, int(p.width * s)), max(8, int(p.height * s))))
        parts.insert(0, p) if random.random() < 0.5 else parts.append(p)
    c = Image.new("L", (max(p.width for p in parts), sum(p.height for p in parts)), 255); y = 0
    for p in parts: c.paste(p, (random.randint(0, c.width - p.width), y)); y += p.height
    return cap(c)

def sample(train=True):
    y = random.random() < 0.5
    if y:
        r = random.random(); im = mixed() if r < 0.3 else stacked() if r < 0.55 else load(random.choice(pos))
    else: im = load(random.choice(neg))
    return fit(degrade(im), True)[0], y

def tens(ims): return torch.from_numpy(np.stack([np.asarray(i, np.float32) / 255 for i in ims]))[:, None].repeat(1, 3, 1, 1)

def model():
    m = torchvision.models.mobilenet_v3_small(weights="IMAGENET1K_V1")
    m.classifier[3] = nn.Linear(m.classifier[3].in_features, 1); return m

TEST = {**json.load(open("/w/lab_h.json")), **json.load(open("/w/lab_n.json"))}
def score(m, names):
    m.eval(); out = {}
    with torch.no_grad():
        for n in names:
            t = time.time(); wins = fit(load(f"/w/c/{n}.png"), False)
            out[n] = {"max": float(torch.sigmoid(m(tens(wins))).max()), "t": round(time.time() - t, 4)}
    m.train(); return out
def auc(r):
    Hs = [r[n]["max"] for n in r if TEST[n] == "H"]; Ps = [r[n]["max"] for n in r if TEST[n] != "H"]
    return sum((p > q) + 0.5 * (p == q) for p in Hs for q in Ps) / (len(Hs) * len(Ps))

if __name__ == "__main__":
    m = model(); opt = torch.optim.AdamW(m.parameters(), 1e-3, weight_decay=1e-4)
    steps, bs = int(os.environ.get("STEPS", 1500)), 32
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, 1e-3, total_steps=steps); lossf = nn.BCEWithLogitsLoss(); t0 = time.time()
    for s in range(1, steps + 1):
        b = [sample() for _ in range(bs)]
        loss = lossf(m(tens([x for x, _ in b]))[:, 0], torch.tensor([float(y) for _, y in b]))
        opt.zero_grad(); loss.backward(); opt.step(); sched.step()
        if s % 100 == 0: print(s, round(loss.item(), 3), round(time.time() - t0), "s", flush=True)
        if s % 500 == 0 or s == steps: print("test AUC", round(auc(score(m, TEST)), 3), flush=True)
    torch.save(m.state_dict(), "/w/hwcls2.pt")
    json.dump(score(m, TEST), open("/w/res_cnn2.json", "w"))
