"""Pure-numpy scorer for the Buy Radar model (no ML library needed on prod).

The model is a gradient-boosted tree ensemble trained offline
(train_opportunity_model.py) and exported to JSON (src/models/
opportunity_model.json). This file loads that JSON and:

  * predict_win() / predict_ret() — the two ensembles' outputs
  * contributions() — per-feature push up/down for each stock (path
                      attribution), which is where the plain-English "why" on
                      every row comes from: the reasons shown are the model's
                      own, not a second hand-written story.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

MODEL_PATH = Path(__file__).parent / 'models' / 'opportunity_model.json'

_MISS_NONE, _MISS_ZERO, _MISS_NAN = 0, 1, 2


def _prep(trees: list) -> list:
    out = []
    for t in trees:
        out.append({
            'f': np.asarray(t['f'], dtype=np.int32),
            't': np.asarray(t['t'], dtype=np.float64),
            'l': np.asarray(t['l'], dtype=np.int32),
            'r': np.asarray(t['r'], dtype=np.int32),
            'd': np.asarray(t['d'], dtype=bool),
            'm': np.asarray(t['m'], dtype=np.int8),
            'iv': np.asarray(t['iv'], dtype=np.float64),
            'lv': np.asarray(t['lv'], dtype=np.float64),
        })
    return out


def _walk(trees: list, X: np.ndarray, want_contrib: bool):
    """Vectorised tree walk. Returns (raw score, contributions | None, bias)."""
    n, nf = X.shape
    raw = np.zeros(n)
    contrib = np.zeros((n, nf)) if want_contrib else None
    bias = 0.0
    rows = np.arange(n)
    for t in trees:
        if len(t['f']) == 0:                       # single-leaf tree
            raw += t['lv'][0]
            bias += t['lv'][0]
            continue
        node = np.zeros(n, dtype=np.int32)
        val = np.full(n, t['iv'][0])
        bias += t['iv'][0]
        active = np.ones(n, dtype=bool)
        while active.any():
            a = rows[active]
            nd = node[a]
            f = t['f'][nd]
            x = X[a, f]
            isnan = np.isnan(x)
            m = t['m'][nd]
            x0 = np.where(isnan & (m != _MISS_NAN), 0.0, x)
            with np.errstate(invalid='ignore'):
                left = x0 <= t['t'][nd]
            miss = (isnan & (m == _MISS_NAN)) | ((m == _MISS_ZERO) & (isnan | (x == 0)))
            left = np.where(miss, t['d'][nd], left)
            nxt = np.where(left, t['l'][nd], t['r'][nd])
            is_leaf = nxt < 0
            new_val = np.where(is_leaf, t['lv'][np.where(is_leaf, ~nxt, 0)],
                               t['iv'][np.where(is_leaf, 0, nxt)])
            if want_contrib:
                np.add.at(contrib, (a, f), new_val - val[a])
            val[a] = new_val
            node[a] = nxt
            active[a] = ~is_leaf
        raw += val
    return raw, contrib, bias


class OppModel:
    """The two exported ensembles: `win` (probability) and `ret` (net return)."""

    def __init__(self, blob: dict):
        self.meta = {k: v for k, v in blob.items() if k != 'models'}
        self.features: list = blob['features']
        self.win_trees = _prep(blob['models']['win']['trees'])
        self.ret_trees = _prep(blob['models']['ret']['trees'])

    @classmethod
    def load(cls, path: Path | str | None = None) -> 'OppModel':
        with open(path or MODEL_PATH, 'r', encoding='utf-8') as fh:
            return cls(json.load(fh))

    def predict_win(self, X: np.ndarray) -> np.ndarray:
        raw = _walk(self.win_trees, np.asarray(X, dtype=np.float64), False)[0]
        return 1.0 / (1.0 + np.exp(-raw))

    def predict_ret(self, X: np.ndarray) -> np.ndarray:
        return _walk(self.ret_trees, np.asarray(X, dtype=np.float64), False)[0]

    def contributions(self, X: np.ndarray):
        """(win probability, contrib[n, n_features] in log-odds, bias) — each
        feature's push on the win model, summing exactly to the score."""
        raw, contrib, bias = _walk(self.win_trees, np.asarray(X, dtype=np.float64), True)
        return 1.0 / (1.0 + np.exp(-raw)), contrib, bias


def flatten_lightgbm(booster) -> list:
    """LightGBM Booster -> the compact per-tree arrays OppModel reads."""
    miss_code = {'None': _MISS_NONE, 'Zero': _MISS_ZERO, 'NaN': _MISS_NAN}
    out = []
    for ti in booster.dump_model()['tree_info']:
        root = ti['tree_structure']
        n_int = ti['num_leaves'] - 1
        if n_int <= 0:
            out.append({'f': [], 't': [], 'l': [], 'r': [], 'd': [], 'm': [],
                        'iv': [], 'lv': [float(root['leaf_value'])]})
            continue
        f = [0] * n_int; t = [0.0] * n_int; lft = [0] * n_int; rgt = [0] * n_int
        d = [False] * n_int; m = [0] * n_int; iv = [0.0] * n_int
        lv = [0.0] * ti['num_leaves']

        def ref(node):
            if 'leaf_index' in node or 'split_index' not in node:
                li = node.get('leaf_index', 0)
                lv[li] = float(node['leaf_value'])
                return ~li
            i = node['split_index']
            if node.get('decision_type', '<=') != '<=':
                raise ValueError('only numerical <= splits are supported')
            f[i] = int(node['split_feature'])
            t[i] = float(node['threshold'])
            d[i] = bool(node['default_left'])
            m[i] = miss_code.get(node.get('missing_type', 'None'), _MISS_NONE)
            iv[i] = float(node['internal_value'])
            lft[i] = ref(node['left_child'])
            rgt[i] = ref(node['right_child'])
            return i

        ref(root)
        out.append({'f': f, 't': t, 'l': lft, 'r': rgt, 'd': d, 'm': m, 'iv': iv, 'lv': lv})
    return out
