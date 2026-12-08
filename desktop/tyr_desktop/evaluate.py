"""Evaluate recommendations on an explicit JSON manifest, not user folders.

Manifest: [{"path": "relative/file.pdf", "label": "SQL", "split": "train|test"}].
Exact duplicate hashes across splits are rejected. Related versions must be
grouped manually before splitting. No content is sent to external APIs.
"""
from __future__ import annotations

import argparse
import json
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score

from .core import Recommender, Store, training_examples


def selective_metrics(truth: list[str], results: list[dict]) -> dict:
    """Measure coverage and accuracy specifically on non-review predictions."""
    accepted = [
        (gold, res["folder"])
        for gold, res in zip(truth, results)
        if not res["review"]
    ]
    total = len(truth)
    coverage = float(len(accepted) / total) if total else 0.0
    accepted_accuracy = (
        float(accuracy_score([g for g, _ in accepted], [p for _, p in accepted]))
        if accepted else None
    )
    return {
        "review_rate": float(np.mean([r["review"] for r in results])) if results else 0.0,
        "coverage": coverage,
        "accepted_n": len(accepted),
        "accepted_accuracy": accepted_accuracy,
    }


def sweep_thresholds(
    truth: list[str],
    results: list[dict],
    score_grid: list[float],
    margin_grid: list[float],
) -> list[dict]:
    """Grid-search heuristic review thresholds on a validation split (never tune on final test)."""
    table = []
    for min_score in score_grid:
        for min_margin in margin_grid:
            gated = [
                {**r, "review": r["score"] < min_score or r["margin"] < min_margin}
                for r in results
            ]
            stats = selective_metrics(truth, gated)
            table.append({
                "min_score": min_score,
                "min_margin": min_margin,
                **stats,
            })
    return table


def evaluate(manifest: Path, semantic: bool = False, sweep: bool = False):
    rows = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if not rows or any(r.get("split") not in {"train", "test"} for r in rows):
        raise ValueError("Every record needs a train/test split")
    with tempfile.TemporaryDirectory() as temp:
        store = Store(Path(temp) / "cache.db")
        partitions = {"train": [], "test": []}
        for row in rows:
            doc = store.document(manifest.parent / row["path"], row["label"])
            partitions[row["split"]].append(doc)
        train, test = partitions["train"], partitions["test"]
        if not train or not test:
            raise ValueError("Both train and test must be nonempty")
        if {d.digest for d in train} & {d.digest for d in test}:
            raise ValueError("Exact duplicate content crosses train/test")
        train = training_examples(train, [])
        labels = sorted({d.folder for d in train})
        if len(labels) < 2 or not {d.folder for d in test} <= set(labels):
            raise ValueError("Need >=2 training labels and all test labels represented in train")
        truth = [d.folder for d in test]
        extensions = defaultdict(Counter)
        majority = Counter(d.folder for d in train).most_common(1)[0][0]
        for doc in train:
            extensions[Path(doc.path).suffix.lower()][doc.folder] += 1
        baseline = [extensions[Path(doc.path).suffix.lower()].most_common(1)[0][0]
                    if extensions[Path(doc.path).suffix.lower()] else majority for doc in test]
        output = []

        def metric(name, predicted, **extra):
            output.append(dict(
                model=name,
                accuracy=float(accuracy_score(truth, predicted)),
                macro_f1=float(f1_score(truth, predicted, average="macro")),
                **extra,
            ))

        metric("extension_majority", baseline)
        vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), max_features=30000, sublinear_tf=True)
        x = vec.fit_transform([d.text for d in train])
        classifier = LogisticRegression(max_iter=1000, random_state=42).fit(x, [d.folder for d in train])
        metric("tfidf_logistic", classifier.predict(vec.transform([d.text for d in test])).tolist())

        sweeps = {}
        for mode in ([False, True] if semantic else [False]):
            name = "e5_examples" if mode else "tfidf_examples"
            model = Recommender(train, mode, store=store)
            results = model.recommend_batch(test)
            sel = selective_metrics(truth, results)
            metric(
                name,
                [r["folder"] for r in results],
                top3_accuracy=float(np.mean([
                    d.folder in [f for _, f in r["alternatives"]]
                    for d, r in zip(test, results)
                ])),
                **sel,
            )
            if sweep:
                score_grid = [0.70, 0.75, 0.78, 0.82, 0.86] if mode else [0.12, 0.18, 0.25, 0.35]
                margin_grid = [0.01, 0.025, 0.04, 0.06]
                sweeps[name] = sweep_thresholds(truth, results, score_grid, margin_grid)

        report = {
            "train_n": len(train),
            "test_n": len(test),
            "models": output,
            "limitations": [
                "No automatic protection against near-duplicate document versions",
                "Review thresholds are heuristic unless calibrated on a separate validation split",
                "This is a fixed split; no tuning on test allowed",
                "Original Rust Tyr is not executed by this benchmark",
            ],
        }
        if sweep:
            report["threshold_sweep"] = sweeps
        return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--semantic", action="store_true")
    parser.add_argument("--sweep", action="store_true", help="Output selective-accuracy grid for threshold tuning")
    args = parser.parse_args()
    print(json.dumps(evaluate(args.manifest, args.semantic, args.sweep), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
