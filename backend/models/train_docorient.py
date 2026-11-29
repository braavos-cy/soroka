"""Train the "lying on its side?" classifier (soroka/pipeline/docorient.json) and score the whole orientation
decision (docorient.decide) by cross-validation.

Runs in the backend image (needs /models: the OpenCLIP encoder and PP-LCNet): embeddings and PP-LCNet come from
the app's own code. scikit-learn is installed on the fly; it is not an app dependency.

Input: a CSV with columns path (an upright page), group (pages that belong together stay on the same side of each
split), set (for the report: e.g. easy = text documents, passport = passport pages). Every page is used turned
0 / 90 / 180 / 270 degrees clockwise.

Usage: python train_docorient.py pages.csv OUT.json [version]
"""
import csv
import json
import subprocess
import sys
from datetime import date

import cv2
import numpy as np

subprocess.run([sys.executable, "-m", "pip", "install", "-q", "scikit-learn==1.6.1"], check=True)
from sklearn.linear_model import LogisticRegression  # noqa: E402
from sklearn.model_selection import GroupKFold  # noqa: E402

from soroka.pipeline import cv as C  # noqa: E402
from soroka.pipeline import docclass as D  # noqa: E402
from soroka.pipeline import docorient as O  # noqa: E402

rows = list(csv.DictReader(open(sys.argv[1], encoding="utf-8")))
E, P = [], []  # per page: embeddings of the page turned 0..3 quarters clockwise; PP-LCNet on each turn
for r in rows:
    img = cv2.imread(r["path"], cv2.IMREAD_COLOR)
    turns = [C.rotate90(img, 90 * k) for k in range(4)]
    E.append(np.stack([D.embedding(t) for t in turns]))
    P.append(np.stack([O.pplcnet(t) for t in turns]))
E, P = np.array(E), np.array(P)
groups = np.array([r["group"] for r in rows])
sets = np.array([r["set"] for r in rows])
clf = lambda: LogisticRegression(C=1.0, max_iter=5000, class_weight="balanced")  # noqa: E731
side_y = np.array([0, 1, 0, 1])


def side_prob(m, e4, k):
    """sideways(): the page turned by k, and by k + 1 (whose answer is the opposite), averaged."""
    a = m.predict_proba(e4[k][None])[0, 1]
    b = m.predict_proba(e4[(k + 1) % 4][None])[0, 1]
    return (a + 1 - b) / 2


ok_axis = {s: 0 for s in set(sets)}
ok_all = {s: 0 for s in set(sets)}
ok_pp = {s: 0 for s in set(sets)}
ok_up = {s: 0 for s in set(sets)}  # as uploaded (not turned): what real uploads mostly are
tiers = {s: {} for s in set(sets)}
for tr, te in GroupKFold(5).split(E, groups=groups):
    m = clf().fit(E[tr].reshape(-1, E.shape[-1]), np.tile(side_y, len(tr)))
    for i in te:
        for k in range(4):  # the page turned k quarters clockwise: right if the answer turns it back
            side = side_prob(m, E[i], k)
            angle, tier, _ = O.decide(P[i][k], side)
            s = sets[i]
            ok_axis[s] += (side >= 0.5) == bool(k % 2)
            ok_all[s] += angle == (4 - k) % 4 * 90
            ok_pp[s] += int(np.argmax(P[i][k])) == k
            ok_up[s] += k == 0 and angle == 0
            tiers[s][tier] = tiers[s].get(tier, 0) + 1
print("cross-validation (pages turned 0/90/180/270; each judged by a classifier that never saw it):")
for s in sorted(set(sets)):
    n = 4 * int((sets == s).sum())
    print(f"  {s:9}: whole decision {ok_all[s]}/{n} right, axis {ok_axis[s]}/{n}, PP-LCNet alone {ok_pp[s]}/{n};"
          f" tiers {tiers[s]}")
for s in sorted(set(sets)):
    print(f"  {s:9}: as uploaded (not turned) left upright {ok_up[s]}/{int((sets == s).sum())}")

final = clf().fit(E.reshape(-1, E.shape[-1]), np.tile(side_y, len(rows)))
json.dump({"version": sys.argv[3] if len(sys.argv) > 3 else f"v1-{date.today()}", "encoder": D.MODEL,
           "trained_on": {s: int((sets == s).sum()) for s in sorted(set(sets))},
           "bias": float(final.intercept_[0]), "weights": [round(float(w), 6) for w in final.coef_[0]]},
          open(sys.argv[2], "w", encoding="utf-8"))
print("written", sys.argv[2])
