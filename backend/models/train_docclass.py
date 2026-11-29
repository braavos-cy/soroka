"""Train the document classifier (soroka/pipeline/docclass.json) on labelled photos.

Runs in the backend image (needs /models/docclass_int8.onnx): the embeddings come from the app's own code
(docclass.embedding), so the classifier is trained on exactly what it will see. scikit-learn is installed on the
fly; it is not an app dependency.

Input: a CSV with columns path, label (1 = document, 0 = not), group (photos that belong together, e.g. the pages
of one document: kept on the same side of each cross-validation split), source (for the report: app, coco, meme,
web, gui, text ...). Prints a 5-fold grouped cross-validation, then fits on everything and writes the JSON.

Usage: python train_docclass.py labels.csv OUT.json [version]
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

from soroka.pipeline import docclass as D  # noqa: E402

rows = list(csv.DictReader(open(sys.argv[1], encoding="utf-8")))
X = np.array([D.embedding(cv2.imread(r["path"], cv2.IMREAD_COLOR)) for r in rows], np.float32)
y = np.array([int(r["label"]) for r in rows])
groups = np.array([r["group"] for r in rows])
src = np.array([r["source"] for r in rows])
clf = lambda: LogisticRegression(C=1.0, max_iter=5000, class_weight="balanced")  # noqa: E731

p = np.zeros(len(y))
for tr, te in GroupKFold(5).split(X, y, groups):
    p[te] = clf().fit(X[tr], y[tr]).predict_proba(X[te])[:, 1]
print("cross-validation (each photo judged by a classifier that never saw it):")
for s in sorted(set(src)):
    for lab in (1, 0):
        m = (src == s) & (y == lab)
        if m.any():
            wrong = int(((p[m] >= 0.5) != (lab == 1)).sum())
            print(f"  {s:6} {'documents' if lab else 'non-docs ':9}: {wrong:3} wrong of {int(m.sum())}")
errs = sorted(((round(float(p[i]), 3), rows[i]["path"]) for i in range(len(y)) if (p[i] >= 0.5) != (y[i] == 1)))
print("  errors:", errs)

final = clf().fit(X, y)
json.dump({"version": sys.argv[3] if len(sys.argv) > 3 else f"v1-{date.today()}",
           "encoder": D.MODEL, "trained_on": {s: {"documents": int(((src == s) & (y == 1)).sum()),
                                                  "non_documents": int(((src == s) & (y == 0)).sum())}
                                              for s in sorted(set(src))},
           "bias": float(final.intercept_[0]), "weights": [round(float(w), 6) for w in final.coef_[0]]},
          open(sys.argv[2], "w", encoding="utf-8"))
print("written", sys.argv[2])
