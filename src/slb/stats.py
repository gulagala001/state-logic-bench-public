"""Zero-cost deterministic statistical inference and psychometric cohort audit for StateLogic-Bench.

Implements pure-stdlib statistical diagnostics over archived black-box verifier reports:
  - 95% Wilson score confidence intervals for single-trial binomial pass rates
  - Exact two-sided McNemar tests (exact integer binomial arithmetic + consistent rational decision)
  - Exact discrete-convolution paired bootstrap 95% difference CIs (200x+ faster than Monte Carlo)
  - Internal consistency (KR-20 / Cronbach's alpha) overall and per track
  - Overflow-safe scaled Pearson correlation, corrected item-rest discrimination (r_ir),
    within-track r_ir, upper-lower discrimination (D), Guttman inversions, and convergent
    alternating-Newton 1PL Rasch IRT with backtracking line search
  - Automated triage flags: floor (0%), ceiling (100%), and negative discrimination (r_ir < 0)
"""

from __future__ import annotations

import json
import math
import random
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_Z_95 = 1.959963984540054
_VALID_VERDICTS = frozenset({"PASS", "FAIL", "INVALID", "INCONCLUSIVE"})


def _strict_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an int (not bool), got {val!r}")
    return val


def _strict_binary(val: Any, ctx: str) -> int:
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, int) and val in (0, 1):
        return val
    raise ValueError(f"{ctx} must contain strictly binary values (bool or 0/1 int), got {val!r}")


def _validate_binary_vector(vec: Sequence[Any], name: str) -> List[int]:
    if isinstance(vec, (str, bytes)):
        raise ValueError(f"{name} must be a sequence of binary values, not {type(vec).__name__}")
    return [_strict_binary(v, f"{name}[{i}]") for i, v in enumerate(vec)]


def _validate_binary_matrix(matrix: Sequence[Sequence[Any]], name: str = "matrix") -> List[List[int]]:
    if isinstance(matrix, (str, bytes)):
        raise ValueError(f"{name} must be a 2D sequence of binary values")
    rows = [_validate_binary_vector(row, f"{name}[{r}]") for r, row in enumerate(matrix)]
    if rows:
        width = len(rows[0])
        for r, row in enumerate(rows):
            if len(row) != width:
                raise ValueError(f"{name} must be rectangular: row 0 has len {width}, row {r} has len {len(row)}")
    return rows


def wilson_ci95(passed: int, total: int) -> Optional[Dict[str, float]]:
    """Compute the exact 95% Wilson score confidence interval (both [0, 1] and percentage endpoints)."""
    total = _strict_int(total, "total")
    passed = _strict_int(passed, "passed")
    if total < 0:
        raise ValueError(f"total must be non-negative, got {total}")
    if passed < 0 or passed > total:
        raise ValueError(f"passed={passed} must be within [0, {total}]")
    if total == 0:
        return None
    p = passed / total
    z = _Z_95
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    half = (z / denom) * math.sqrt(p * (1.0 - p) / total + z2 / (4.0 * total * total))
    low = 0.0 if passed == 0 else min(p, max(0.0, center - half))
    high = 1.0 if passed == total else max(p, min(1.0, center + half))
    hw = (high - low) / 2.0
    return {
        "confidence": 0.95,
        "low": low,
        "high": high,
        "half_width": hw,
        "low_pct": round(low * 100.0, 2),
        "high_pct": round(high * 100.0, 2),
        "half_width_pct": round(hw * 100.0, 2),
    }


def _exact_binomial_two_sided_integer(k: int, n: int) -> Tuple[int, int]:
    """Return exact integer fraction (num, denom) for two-sided Binomial(n, 0.5) p-value at <= k.

    Uses exact integer recurrence C(n, i+1) = C(n, i) * (n - i) // (i + 1) so arbitrarily large n
    is exact with zero floating-point overflow or central-symmetry drift.
    """
    if n <= 0:
        return (1, 1)
    k = min(k, n - k)
    c = 1
    tail = 1
    for i in range(k):
        c = (c * (n - i)) // (i + 1)
        tail += c
    denom = 1 << n
    num = min(denom, tail << 1)
    return (num, denom)


def exact_mcnemar(vec_a: Sequence[Any], vec_b: Sequence[Any]) -> Dict[str, Any]:
    """Compute exact two-sided McNemar test on paired binary outcomes with exact rational thresholds."""
    va = _validate_binary_vector(vec_a, "vec_a")
    vb = _validate_binary_vector(vec_b, "vec_b")
    if len(va) != len(vb):
        raise ValueError(f"Paired vectors must have equal length ({len(va)} != {len(vb)})")
    both_pass = both_fail = wins_a = wins_b = 0
    for ia, ib in zip(va, vb):
        if ia == 1 and ib == 1:
            both_pass += 1
        elif ia == 0 and ib == 0:
            both_fail += 1
        elif ia == 1 and ib == 0:
            wins_a += 1
        else:
            wins_b += 1
    discordant = wins_a + wins_b
    num, denom = _exact_binomial_two_sided_integer(min(wins_a, wins_b), discordant)
    # Exact IEEE-754 rounded ratio even for arbitrarily large n (represents down to 2**-1074 without premature underflow)
    if num == denom:
        p_exact = 1.0
    else:
        p_exact = min(1.0, float(Fraction(num, denom)))
    sig_05 = (20 * num) < denom
    sig_01 = (100 * num) < denom
    return {
        "n_tasks": len(va),
        "wins_a": wins_a,
        "wins_b": wins_b,
        "both_pass": both_pass,
        "both_fail": both_fail,
        "discordant": discordant,
        "p_value_exact": p_exact,
        "p_value": round(p_exact, 6),
        "significant_05": sig_05,
        "significant_01": sig_01,
    }


def _convolve_probs(a: List[float], b: List[float]) -> List[float]:
    out = [0.0] * (len(a) + len(b) - 1)
    for i, pa in enumerate(a):
        if pa == 0.0:
            continue
        for j, pb in enumerate(b):
            out[i + j] += pa * pb
    return out


def _exact_paired_bootstrap_ci(wins_a: int, ties: int, wins_b: int, n: int) -> Tuple[float, float]:
    """Compute exact 95% paired bootstrap percentile CI for sum of n i.i.d. draws in {-1, 0, +1}.

    Index k in polynomial represents value (k - offset), starting with base [p(-1), p(0), p(+1)].
    Uses O(log n) binary polynomial exponentiation — exact and ~200x faster than 10k Monte Carlo.
    """
    base = [wins_b / n, ties / n, wins_a / n]
    dist = [1.0]
    exp = n
    power = base
    while exp > 0:
        if exp & 1:
            dist = _convolve_probs(dist, power)
        exp >>= 1
        if exp > 0:
            power = _convolve_probs(power, power)

    # dist[s] = P(sum == s - n) for s in 0..2n
    cdf = 0.0
    lo_val: Optional[int] = None
    hi_val: Optional[int] = None
    for s, prob in enumerate(dist):
        cdf += prob
        if lo_val is None and cdf >= 0.025:
            lo_val = s - n
        if hi_val is None and cdf >= 0.975:
            hi_val = s - n
            break
    if lo_val is None:
        lo_val = -n
    if hi_val is None:
        hi_val = n
    return (lo_val / n, hi_val / n)


def paired_bootstrap_diff_ci(
    vec_a: Sequence[Any],
    vec_b: Sequence[Any],
    *,
    n_boot: Optional[int] = None,
    seed: int = 20261208,
    exact: bool = True,
) -> Dict[str, Any]:
    """Compute 95% paired bootstrap difference CI on mean(vec_a - vec_b) in pp.

    Defaults to exact discrete convolution over {-1, 0, +1} (exact distribution, zero RNG variance).
    When `exact=False`, runs deterministic Monte Carlo resampling and requires `n_boot >= 1`.
    """
    va = _validate_binary_vector(vec_a, "vec_a")
    vb = _validate_binary_vector(vec_b, "vec_b")
    if len(va) != len(vb):
        raise ValueError(f"Paired vectors must have equal length ({len(va)} != {len(vb)})")
    n = len(va)
    if n == 0:
        raise ValueError("Paired vectors must be non-empty")
    if n_boot is not None:
        n_boot = _strict_int(n_boot, "n_boot")
        if n_boot <= 0:
            raise ValueError(f"n_boot must be positive, got {n_boot}")

    wins_a = sum(1 for a, b in zip(va, vb) if a == 1 and b == 0)
    wins_b = sum(1 for a, b in zip(va, vb) if a == 0 and b == 1)
    ties = n - wins_a - wins_b
    obs = (wins_a - wins_b) / n

    if exact:
        lo, hi = _exact_paired_bootstrap_ci(wins_a, ties, wins_b, n)
        method = "exact_convolution"
    else:
        draws = n_boot if n_boot is not None else 10000
        diffs = [a - b for a, b in zip(va, vb)]
        rng = random.Random(seed)
        samples = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(draws))
        lo_idx = max(0, min(draws - 1, int(0.025 * draws)))
        hi_idx = max(0, min(draws - 1, int(0.975 * draws)))
        lo, hi = samples[lo_idx], samples[hi_idx]
        method = "monte_carlo"

    return {
        "method": method,
        "diff_pct": round(obs * 100.0, 2),
        "ci_low_pct": round(lo * 100.0, 2),
        "ci_high_pct": round(hi * 100.0, 2),
    }


def _to_exact_fraction(val: Any) -> Fraction:
    if isinstance(val, bool) or not isinstance(val, (int, float, Fraction)):
        raise ValueError(f"pearson_corr requires finite numeric inputs, got {val!r}")
    if isinstance(val, float) and not math.isfinite(val):
        raise ValueError("pearson_corr requires finite numeric inputs")
    return Fraction(val)


def pearson_corr(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    """Compute exact-centered, overflow-safe scaled Pearson correlation; returns None if either series is constant."""
    n = len(xs)
    if n != len(ys) or n < 2:
        return None
    qxs = [_to_exact_fraction(x) for x in xs]
    qys = [_to_exact_fraction(y) for y in ys]
    mx = sum(qxs, Fraction(0)) / n
    my = sum(qys, Fraction(0)) / n
    dxs = [x - mx for x in qxs]
    dys = [y - my for y in qys]
    sx = max(abs(d) for d in dxs)
    sy = max(abs(d) for d in dys)
    if sx == 0 or sy == 0:
        return None
    nxs = [float(d / sx) for d in dxs]
    nys = [float(d / sy) for d in dys]
    vx = math.fsum(u * u for u in nxs)
    vy = math.fsum(v * v for v in nys)
    if vx <= 0.0 or vy <= 0.0:
        return None
    cov = math.fsum(u * v for u, v in zip(nxs, nys))
    return max(-1.0, min(1.0, cov / math.sqrt(vx * vy)))


def kr20_reliability(matrix: Sequence[Sequence[Any]]) -> Optional[float]:
    """Compute Kuder-Richardson Formula 20 (Cronbach's alpha for binary items).

    `matrix` must be rectangular with strictly binary values (shape M models x K items).
    Returns None when M < 2, K < 2, or total-score variance == 0.
    """
    rows = _validate_binary_matrix(matrix, "matrix")
    m_count = len(rows)
    if m_count < 2:
        return None
    k_count = len(rows[0])
    if k_count < 2:
        return None
    totals = [sum(row) for row in rows]
    mean_tot = sum(totals) / m_count
    var_tot = sum((t - mean_tot) ** 2 for t in totals) / m_count
    if var_tot <= 0.0:
        return None
    sum_item_vars = 0.0
    for i in range(k_count):
        p_i = sum(rows[m][i] for m in range(m_count)) / m_count
        sum_item_vars += p_i * (1.0 - p_i)
    return (k_count / (k_count - 1.0)) * (1.0 - sum_item_vars / var_tot)


def _rasch_penalized_loglik(
    rows: List[List[int]], theta: List[float], b: List[float], lam: float
) -> float:
    total = 0.0
    for m, row in enumerate(rows):
        tm = theta[m]
        for i, y in enumerate(row):
            z = tm - b[i]
            # Numerically stable log(1 + exp(z))
            if z > 0.0:
                log1p_exp = z + math.log1p(math.exp(-z))
            else:
                log1p_exp = math.log1p(math.exp(z))
            total += (y * z) - log1p_exp
    pen = 0.5 * lam * (math.fsum(t * t for t in theta) + math.fsum(bi * bi for bi in b))
    return total - pen


def fit_rasch_1pl(
    matrix: Sequence[Sequence[Any]],
    *,
    lam: float = 0.25,
    max_iters: int = 100,
    tol: float = 1e-9,
) -> Tuple[List[float], List[float]]:
    """Fit L2-regularized Joint MLE for 1PL Rasch via damped alternating Newton-Raphson.

    Strictly concave penalized objective (lam > 0) guarantees unique global optimum and strict
    dominance monotonicity (strictly higher raw total => strictly higher fitted theta) for any M x K.
    """
    rows = _validate_binary_matrix(matrix, "matrix")
    if lam <= 0.0 or not math.isfinite(lam):
        raise ValueError(f"lam must be finite and positive, got {lam!r}")
    m_count = len(rows)
    k_count = len(rows[0]) if m_count else 0
    if m_count == 0 or k_count == 0:
        return ([], [])

    theta = [0.0] * m_count
    b = [0.0] * k_count
    cur_obj = _rasch_penalized_loglik(rows, theta, b, lam)

    for _ in range(max_iters):
        # 1) Exact diagonal Newton step on theta (independent across respondents given b)
        dt = [0.0] * m_count
        max_grad = 0.0
        for m, row in enumerate(rows):
            tm = theta[m]
            g = -lam * tm
            h = lam
            for i, y in enumerate(row):
                z = tm - b[i]
                if z >= 0.0:
                    ez = math.exp(-z)
                    p = 1.0 / (1.0 + ez)
                else:
                    ez = math.exp(z)
                    p = ez / (1.0 + ez)
                g += y - p
                h += p * (1.0 - p)
            if abs(g) > max_grad:
                max_grad = abs(g)
            dt[m] = g / h

        # Backtracking line search for theta update
        step = 1.0
        while step >= 1e-6:
            cand_t = [t + step * d for t, d in zip(theta, dt)]
            cand_obj = _rasch_penalized_loglik(rows, cand_t, b, lam)
            if cand_obj >= cur_obj - 1e-12:
                theta = cand_t
                cur_obj = cand_obj
                break
            step *= 0.5

        # 2) Exact diagonal Newton step on b (independent across items given theta)
        db = [0.0] * k_count
        for i in range(k_count):
            bi = b[i]
            g = -lam * bi
            h = lam
            for m, row in enumerate(rows):
                z = theta[m] - bi
                if z >= 0.0:
                    ez = math.exp(-z)
                    p = 1.0 / (1.0 + ez)
                else:
                    ez = math.exp(z)
                    p = ez / (1.0 + ez)
                g += p - row[i]
                h += p * (1.0 - p)
            if abs(g) > max_grad:
                max_grad = abs(g)
            db[i] = g / h

        step = 1.0
        while step >= 1e-6:
            cand_b = [bi + step * d for bi, d in zip(b, db)]
            cand_obj = _rasch_penalized_loglik(rows, theta, cand_b, lam)
            if cand_obj >= cur_obj - 1e-12:
                b = cand_b
                cur_obj = cand_obj
                break
            step *= 0.5

        if max_grad < tol:
            break

    # Center item difficulties at 0 (pure translation preserves all theta_m - b_i differences and ordering)
    mean_b = math.fsum(b) / k_count
    b = [x - mean_b for x in b]
    theta = [x - mean_b for x in theta]
    return theta, b


def _infer_language_fallback(task_id: str) -> str:
    if "_ts_" in task_id or "_js_" in task_id or "undici" in task_id or "_ws_" in task_id or "_zod_" in task_id:
        return "typescript"
    if "_go_" in task_id or "_nats_" in task_id or "_quic_go_" in task_id or "_chi_" in task_id or "_compress_" in task_id:
        return "go"
    if any(tag in task_id for tag in ("_rs_", "_tokio_", "_bytes_", "_async_task_", "_hyper_")):
        return "rust"
    return "python"


def _infer_wave(task_id: str) -> str:
    if len(task_id) >= 3 and task_id[1:3] in ("21", "22", "23", "30", "31"):
        return f"v{task_id[1]}.{task_id[2]}"
    return "other"


def audit_cohort(
    model_outcomes: Mapping[str, Mapping[str, Any]],
    task_meta: Mapping[str, Mapping[str, Any]],
    *,
    n_boot: Optional[int] = None,
    seed: int = 20261208,
    exact_bootstrap: bool = True,
    snapshot_version: Optional[str] = None,
) -> Dict[str, Any]:
    """Run full statistical & psychometric audit on a common-task model cohort."""
    if len(model_outcomes) < 2:
        raise ValueError(f"Cohort audit requires at least 2 models, got {len(model_outcomes)}")
    task_ids = sorted(task_meta.keys())
    if len(task_ids) < 2:
        raise ValueError(f"Cohort audit requires at least 2 tasks, got {len(task_ids)}")

    coerced: Dict[str, Dict[str, int]] = {}
    for m, outcomes in model_outcomes.items():
        missing = [t for t in task_ids if t not in outcomes]
        if missing:
            raise ValueError(f"Model {m!r} is missing {len(missing)} task(s) from cohort roster: {missing[:5]}")
        coerced[m] = {t: _strict_binary(outcomes[t], f"model_outcomes[{m!r}][{t!r}]") for t in task_ids}

    ordered_models = sorted(
        coerced.keys(),
        key=lambda m: (-sum(coerced[m][t] for t in task_ids), m),
    )
    m_count = len(ordered_models)
    k_count = len(task_ids)
    matrix = [[coerced[m][t] for t in task_ids] for m in ordered_models]
    totals = [sum(row) for row in matrix]
    theta, rasch_b = fit_rasch_1pl(matrix)

    tracks_present = sorted({str(task_meta[t].get("track") or "unknown") for t in task_ids})
    idxs_by_track: Dict[str, List[int]] = {
        tr: [i for i, t in enumerate(task_ids) if str(task_meta[t].get("track") or "unknown") == tr]
        for tr in tracks_present
    }

    # 1. Model table + Wilson CIs + Rasch abilities
    model_rows: List[Dict[str, Any]] = []
    for m_idx, m in enumerate(ordered_models):
        passed = totals[m_idx]
        by_track: Dict[str, Any] = {}
        for tr, idxs in idxs_by_track.items():
            tp = sum(matrix[m_idx][i] for i in idxs)
            tt = len(idxs)
            by_track[tr] = {
                "passed": tp,
                "total": tt,
                "pct": round(100.0 * tp / tt, 2) if tt else None,
                "wilson_ci95": wilson_ci95(tp, tt),
            }
        model_rows.append({
            "rank": m_idx + 1,
            "model": m,
            "passed": passed,
            "total": k_count,
            "pct": round(100.0 * passed / k_count, 2),
            "wilson_ci95": wilson_ci95(passed, k_count),
            "rasch_theta": round(theta[m_idx], 3),
            "by_track": by_track,
        })

    # 2. Pairwise McNemar & Paired Bootstrap diff CI (single consistent unrounded decision!)
    pairwise: List[Dict[str, Any]] = []
    sig_lookup: Dict[Tuple[int, int], Tuple[bool, float]] = {}
    for i in range(m_count):
        for j in range(i + 1, m_count):
            mc = exact_mcnemar(matrix[i], matrix[j])
            boot = paired_bootstrap_diff_ci(
                matrix[i],
                matrix[j],
                n_boot=n_boot,
                seed=seed + i * 997 + j,
                exact=exact_bootstrap,
            )
            sig_lookup[(i, j)] = (mc["significant_05"], mc["p_value"])
            pairwise.append({
                "model_a": ordered_models[i],
                "model_b": ordered_models[j],
                **boot,
                **mc,
            })

    cliques: List[Dict[str, Any]] = []
    for i, m in enumerate(ordered_models):
        ties_below = []
        sig_below = []
        for j in range(i + 1, m_count):
            is_sig, pv_disp = sig_lookup[(i, j)]
            entry = {"model": ordered_models[j], "p_value": pv_disp}
            if is_sig:
                sig_below.append(entry)
            else:
                ties_below.append(entry)
        cliques.append({
            "model": m,
            "passed": totals[i],
            "total": k_count,
            "ties_below": ties_below,
            "first_significant_below": sig_below[0] if sig_below else None,
        })

    # 3. Internal consistency (KR-20) & inter-track correlations
    kr20_overall = kr20_reliability(matrix)
    kr20_by_track: Dict[str, Optional[float]] = {}
    track_scores_by_model: Dict[str, List[float]] = {}
    for tr, idxs in idxs_by_track.items():
        sub_mat = [[matrix[m][i] for i in idxs] for m in range(m_count)]
        val = kr20_reliability(sub_mat)
        kr20_by_track[tr] = round(val, 4) if val is not None else None
        track_scores_by_model[tr] = [float(sum(row)) for row in sub_mat]

    inter_track_corr: Dict[str, Optional[float]] = {}
    for idx_a, tr_a in enumerate(tracks_present):
        for tr_b in tracks_present[idx_a + 1:]:
            r = pearson_corr(track_scores_by_model[tr_a], track_scores_by_model[tr_b])
            inter_track_corr[f"{tr_a}_vs_{tr_b}"] = round(r, 4) if r is not None else None

    # 4. Item psychometrics
    ul_k = min(m_count // 2, max(1, round(m_count * 0.45)))
    top_idxs = list(range(ul_k))
    bot_idxs = list(range(m_count - ul_k, m_count))

    items: List[Dict[str, Any]] = []
    for i, tid in enumerate(task_ids):
        col = [matrix[m][i] for m in range(m_count)]
        passed = sum(col)
        rest_scores = [float(totals[m] - col[m]) for m in range(m_count)]
        r_ir = pearson_corr([float(v) for v in col], rest_scores)

        tr = str(task_meta[tid].get("track") or "unknown")
        tr_scores = track_scores_by_model[tr]
        r_within = pearson_corr([float(v) for v in col], [tr_scores[m] - col[m] for m in range(m_count)])

        p_top = sum(col[m] for m in top_idxs) / ul_k
        p_bot = sum(col[m] for m in bot_idxs) / ul_k
        d_ul = p_top - p_bot

        inv = 0
        elig = 0
        for m1 in range(m_count):
            for m2 in range(m_count):
                if totals[m1] > totals[m2]:
                    elig += 1
                    if col[m1] == 0 and col[m2] == 1:
                        inv += 1

        flags: List[str] = []
        if passed == 0:
            flags.append("floor_0pct")
        elif passed == m_count:
            flags.append("ceiling_100pct")
        if r_ir is not None and r_ir < 0.0:
            flags.append("negative_discrimination")
        elif r_ir is not None and r_ir >= 0.6:
            flags.append("high_discrimination")

        items.append({
            "task_id": tid,
            "track": tr,
            "language": str(task_meta[tid].get("language") or _infer_language_fallback(tid)),
            "quadrant": str(task_meta[tid].get("quadrant") or "unknown"),
            "wave": str(task_meta[tid].get("wave") or _infer_wave(tid)),
            "passed": passed,
            "total": m_count,
            "pass_pct": round(100.0 * passed / m_count, 2),
            "r_ir": round(r_ir, 4) if r_ir is not None else None,
            "r_within_track": round(r_within, 4) if r_within is not None else None,
            "d_upper_lower": round(d_ul, 4),
            "rasch_b": round(rasch_b[i], 3),
            "guttman_inversions": inv,
            "guttman_inversion_rate": round(inv / elig, 4) if elig else 0.0,
            "pattern": "".join("1" if v else "." for v in col),
            "flags": flags,
        })

    non_const_r = [it["r_ir"] for it in items if it["r_ir"] is not None]
    by_track_summary: Dict[str, Any] = {}
    for tr in tracks_present:
        tr_items = [it for it in items if it["track"] == tr]
        tr_rs = [it["r_ir"] for it in tr_items if it["r_ir"] is not None]
        by_track_summary[tr] = {
            "task_count": len(tr_items),
            "mean_pass_pct": round(sum(it["pass_pct"] for it in tr_items) / len(tr_items), 2),
            "mean_r_ir": round(sum(tr_rs) / len(tr_rs), 4) if tr_rs else None,
            "floor_count": sum("floor_0pct" in it["flags"] for it in tr_items),
            "ceiling_count": sum("ceiling_100pct" in it["flags"] for it in tr_items),
            "negative_disc_count": sum("negative_discrimination" in it["flags"] for it in tr_items),
            "kr20": kr20_by_track[tr],
        }

    return {
        "schema_version": "0.2",
        "snapshot_version": snapshot_version,
        "model_count": m_count,
        "task_count": k_count,
        "model_order": ordered_models,
        "bootstrap_method": "exact_convolution" if exact_bootstrap else "monte_carlo",
        "bootstrap_samples": None if exact_bootstrap else (n_boot if n_boot is not None else 10000),
        "models": model_rows,
        "pairwise": pairwise,
        "significance_cliques": cliques,
        "reliability": {
            "kr20_overall": round(kr20_overall, 4) if kr20_overall is not None else None,
            "kr20_by_track": kr20_by_track,
            "inter_track_correlation": inter_track_corr,
        },
        "item_summary": {
            "floor_0pct_count": sum("floor_0pct" in it["flags"] for it in items),
            "ceiling_100pct_count": sum("ceiling_100pct" in it["flags"] for it in items),
            "negative_discrimination_count": sum("negative_discrimination" in it["flags"] for it in items),
            "high_discrimination_count": sum("high_discrimination" in it["flags"] for it in items),
            "mean_r_ir_non_constant": round(sum(non_const_r) / len(non_const_r), 4) if non_const_r else None,
            "by_track": by_track_summary,
        },
        "items": items,
    }


def _discover_run_report_dirs(run_dir: Path) -> List[Path]:
    """Locate report directories inside a single archived model run directory."""
    manifest_path = run_dir / "summary.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        report_set = manifest.get("report_set")
        if isinstance(report_set, str) and report_set:
            selected = (run_dir / report_set).resolve()
            if selected.is_dir():
                return [selected]
    dirs = sorted(run_dir.glob("items/*/*/reports"))
    if (run_dir / "reports").is_dir():
        dirs.append(run_dir / "reports")
    return dirs if dirs else [run_dir]


def load_cohort_from_dirs(
    model_dirs: Mapping[str, Sequence[Path]],
    *,
    snapshot_path: Path,
    include_retired: bool = False,
    preserve_legacy_denominator: bool = False,
) -> Tuple[Dict[str, Dict[str, bool]], Dict[str, Dict[str, Any]], str]:
    """Load strictly complete binary task outcomes for a cohort of archived model runs.

    Missing Track C concurrent/crash_recovery profiles or missing Track A1/A2 halves are omitted
    together with inconclusive observations. Only an explicit replay of an old publication
    should preserve its historical treatment of inconclusive reports as non-passes.
    """
    from slb.profile import _infer_language, _load_reports_from_dirs
    from slb.snapshot import load_snapshot

    snap = load_snapshot(snapshot_path)
    roster = snap.expected_roster(include_retired=include_retired)
    task_meta: Dict[str, Dict[str, Any]] = {}
    for entry in snap.entries:
        if entry.is_private_anchor:
            continue
        if entry.retired and not include_retired:
            continue
        tr = "A" if entry.track in ("A1", "A2") else entry.track
        task_meta[entry.task_id] = {
            "track": tr,
            "language": _infer_language(entry.task_id),
            "quadrant": entry.quadrant,
            "origin_date": entry.origin_date,
            "wave": _infer_wave(entry.task_id),
            "retired": entry.retired,
        }

    model_outcomes: Dict[str, Dict[str, bool]] = {}
    for model_name, raw_dirs in model_dirs.items():
        expanded: List[Path] = []
        for d in raw_dirs:
            expanded.extend(_discover_run_report_dirs(Path(d)))
        buckets = _load_reports_from_dirs(expanded, preserve_legacy_denominator=preserve_legacy_denominator,
                                          expected_roster=roster)
        outcomes: Dict[str, bool] = {}
        for tid, meta in task_meta.items():
            tr = meta["track"]
            if tr == "B" and tid in buckets["B"]:
                vb = buckets["B"][tid].get("verdict")
                if vb in _VALID_VERDICTS:
                    outcomes[tid] = vb == "PASS"
            elif (
                tr == "C"
                and tid in buckets["C_functional"]
                and tid in buckets["C_concurrent"]
                and tid in buckets["C_crash_recovery"]
            ):
                vf = buckets["C_functional"][tid].get("verdict")
                vc = buckets["C_concurrent"][tid].get("verdict")
                vr = buckets["C_crash_recovery"][tid].get("verdict")
                if vf in _VALID_VERDICTS and vc in _VALID_VERDICTS and vr in _VALID_VERDICTS:
                    outcomes[tid] = (vf == "PASS") and (vc == "PASS") and (vr == "PASS")
            elif tr == "A" and tid in buckets["A1"] and tid in buckets["A2"]:
                v1 = buckets["A1"][tid].get("verdict")
                v2 = buckets["A2"][tid].get("verdict")
                if v1 in _VALID_VERDICTS and v2 in _VALID_VERDICTS:
                    outcomes[tid] = (v1 == "PASS") and (v2 == "PASS")
        model_outcomes[model_name] = outcomes

    return model_outcomes, task_meta, snap.snapshot_version


def format_cohort_audit_markdown(audit: Mapping[str, Any]) -> str:
    """Render a compact Markdown report from `audit_cohort()` output."""
    lines: List[str] = []
    ver = audit.get("snapshot_version") or "custom"
    lines.append(
        f"# StateLogic-Bench Cohort Statistical & Psychometric Audit "
        f"({ver} · {audit['model_count']} models × {audit['task_count']} tasks)"
    )
    lines.append("")
    lines.append("## 1. Model Scores, 95% Wilson CIs & 1PL Rasch Ability")
    lines.append("")
    lines.append("| Rank | Model | Pass | 95% Wilson CI | Rasch θ | Track B | Track C | Track A |")
    lines.append("|---:|---|---:|---|---:|---:|---:|---:|")
    for row in audit["models"]:
        ci = row["wilson_ci95"]
        ci_s = f"{ci['low_pct']:.1f}%–{ci['high_pct']:.1f}% (±{ci['half_width_pct']:.1f}pp)" if ci else "—"
        bt = row["by_track"]
        def _tf(tr: str) -> str:
            cell = bt.get(tr)
            return f"{cell['passed']}/{cell['total']} ({cell['pct']:.1f}%)" if cell else "—"
        lines.append(
            f"| {row['rank']} | `{row['model']}` | **{row['passed']}/{row['total']} ({row['pct']:.1f}%)** "
            f"| {ci_s} | {row['rasch_theta']:+.2f} | {_tf('B')} | {_tf('C')} | {_tf('A')} |"
        )

    lines.append("")
    lines.append("## 2. Internal Consistency (KR-20) & Inter-Track Orthogonality")
    lines.append("")
    rel = audit["reliability"]
    lines.append(f"- **Overall KR-20 ({audit['task_count']} items)**: `{rel['kr20_overall']}`")
    for tr, val in sorted(rel["kr20_by_track"].items()):
        lines.append(f"- **Track {tr} KR-20**: `{val}`")
    for pair, val in sorted(rel["inter_track_correlation"].items()):
        lines.append(f"- **Inter-track Pearson `{pair}`**: `{val}`")

    lines.append("")
    lines.append("## 3. Paired Significance Cliques (Exact McNemar p < 0.05)")
    lines.append("")
    lines.append("| Model | Score | Statistically Indistinguishable Below (`p ≥ 0.05`) | First Significant Drop (`p < 0.05`) |")
    lines.append("|---|---:|---|---|")
    for cl in audit["significance_cliques"]:
        ties = ", ".join(f"`{t['model']}` (p={t['p_value']:.2f})" for t in cl["ties_below"]) or "—"
        fsb = cl["first_significant_below"]
        fsb_s = f"`{fsb['model']}` (p={fsb['p_value']:.4f})" if fsb else "—"
        lines.append(f"| `{cl['model']}` | {cl['passed']}/{cl['total']} | {ties} | {fsb_s} |")

    lines.append("")
    lines.append("## 4. Item Psychometrics Summary & Flagged Tasks")
    lines.append("")
    isum = audit["item_summary"]
    lines.append(
        f"- Floor (`0%`): **{isum['floor_0pct_count']}** · Ceiling (`100%`): **{isum['ceiling_100pct_count']}** · "
        f"Negative discrimination (`r_ir < 0`): **{isum['negative_discrimination_count']}** · "
        f"High discrimination (`r_ir ≥ 0.60`): **{isum['high_discrimination_count']}** · "
        f"Mean non-constant `r_ir`: **`{isum['mean_r_ir_non_constant']}`**"
    )
    lines.append("")
    lines.append("| Task ID | Track | Lang | Pass | `r_ir` | `r_track` | `D_UL` | Rasch `b` | Inv | Flags |")
    lines.append("|---|---|---|---:|---:|---:|---:|---:|---:|---|")
    sorted_items = sorted(
        audit["items"],
        key=lambda x: (x["r_ir"] if x["r_ir"] is not None else -9.0, x["task_id"]),
    )
    for it in sorted_items:
        r_s = f"{it['r_ir']:+.3f}" if it["r_ir"] is not None else "N/A"
        rt_s = f"{it['r_within_track']:+.3f}" if it["r_within_track"] is not None else "N/A"
        fl = ", ".join(it["flags"]) or "—"
        lines.append(
            f"| `{it['task_id']}` | {it['track']} | {it['language']} | {it['passed']}/{it['total']} "
            f"| {r_s} | {rt_s} | {it['d_upper_lower']:+.2f} | {it['rasch_b']:+.2f} "
            f"| {it['guttman_inversions']} | {fl} |"
        )
    return "\n".join(lines) + "\n"
