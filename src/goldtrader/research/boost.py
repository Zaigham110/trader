"""A small gradient-boosted tree regressor in numpy (D-093).

The project has no machine-learning library and the trading machine should not grow one for an
experiment, so this is the plain textbook method: features are cut into quantile bins, shallow
trees are fitted one after another to what the trees before them left unexplained, and each tree
is built on a random half of the rows. Everything is deterministic for a given seed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


@dataclass
class Booster:
    n_trees: int = 120
    depth: int = 3
    learning_rate: float = 0.05
    bins: int = 32
    min_leaf: int = 200
    subsample: float = 0.5
    l2: float = 50.0  # shrinks small leaves toward zero
    seed: int = 7
    edges: list[np.ndarray] = field(default_factory=list)
    base: float = 0.0
    feat: np.ndarray | None = None  # [tree, inner node] feature index
    cut: np.ndarray | None = None  # [tree, inner node] go right when bin > cut
    leaf: np.ndarray | None = None  # [tree, leaf] value

    # ------------------------------------------------------------------ bins
    def _bin(self, x: np.ndarray) -> np.ndarray:
        out = np.empty(x.shape, dtype=np.uint8)
        for j, e in enumerate(self.edges):
            out[:, j] = np.searchsorted(e, x[:, j], side="right")
        return out

    def fit(self, x: np.ndarray, y: np.ndarray) -> Booster:
        x = np.asarray(x, dtype=float)
        y = np.asarray(y, dtype=float)
        n, f = x.shape
        qs = np.linspace(0, 1, self.bins + 1)[1:-1]
        self.edges = [np.unique(np.quantile(x[:, j], qs)) for j in range(f)]
        xb = self._bin(x)
        inner, leaves = 2**self.depth - 1, 2**self.depth
        self.feat = np.zeros((self.n_trees, inner), dtype=np.int32)
        self.cut = np.full((self.n_trees, inner), 255, dtype=np.int32)  # 255: everything left
        self.leaf = np.zeros((self.n_trees, leaves))
        self.base = float(y.mean()) if n else 0.0
        pred = np.full(n, self.base)
        rng = np.random.default_rng(self.seed)
        take = max(1, int(n * self.subsample))
        for t in range(self.n_trees):
            rows = rng.choice(n, size=take, replace=False) if take < n else np.arange(n)
            g = y[rows] - pred[rows]
            b = xb[rows]
            node = np.zeros(len(rows), dtype=np.int64)  # position within the current level
            for level in range(self.depth):
                width = 2**level
                first = width - 1  # index of this level's first node in the tree arrays
                tot_s = np.bincount(node, weights=g, minlength=width)
                tot_n = np.bincount(node, minlength=width).astype(float)
                best_gain = np.zeros(width)
                best_f = np.zeros(width, dtype=np.int32)
                best_c = np.full(width, 255, dtype=np.int32)
                for j in range(f):
                    key = node * self.bins + b[:, j]
                    s = np.bincount(key, weights=g, minlength=width * self.bins)
                    c = np.bincount(key, minlength=width * self.bins).astype(float)
                    sl = s.reshape(width, self.bins).cumsum(axis=1)
                    nl = c.reshape(width, self.bins).cumsum(axis=1)
                    sr, nr = tot_s[:, None] - sl, tot_n[:, None] - nl
                    ok = (nl >= self.min_leaf) & (nr >= self.min_leaf)
                    gain = np.where(
                        ok,
                        sl**2 / (nl + self.l2)
                        + sr**2 / (nr + self.l2)
                        - (tot_s**2 / (tot_n + self.l2))[:, None],
                        0.0,
                    )
                    k = gain.argmax(axis=1)
                    top = gain[np.arange(width), k]
                    better = top > best_gain
                    best_gain[better], best_f[better], best_c[better] = top[better], j, k[better]
                self.feat[t, first : first + width] = best_f
                self.cut[t, first : first + width] = best_c
                right = b[np.arange(len(rows)), best_f[node]] > best_c[node]
                node = node * 2 + right
            s = np.bincount(node, weights=g, minlength=leaves)
            c = np.bincount(node, minlength=leaves).astype(float)
            self.leaf[t] = self.learning_rate * s / (c + self.l2)
            pred += self._tree(xb, t)
        return self

    def _tree(self, xb: np.ndarray, t: int) -> np.ndarray:
        assert self.feat is not None and self.cut is not None and self.leaf is not None
        node = np.zeros(len(xb), dtype=np.int64)
        rows = np.arange(len(xb))
        for level in range(self.depth):
            at = node + 2**level - 1
            node = node * 2 + (xb[rows, self.feat[t, at]] > self.cut[t, at])
        return self.leaf[t, node]

    def predict(self, x: np.ndarray) -> np.ndarray:
        xb = self._bin(np.asarray(x, dtype=float))
        out = np.full(len(xb), self.base)
        for t in range(self.n_trees):
            out += self._tree(xb, t)
        return out
