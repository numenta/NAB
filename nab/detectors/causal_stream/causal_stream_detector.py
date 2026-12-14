"""Strictly causal, zero-training streaming anomaly detector for NAB (v13).

Architecture (v13 — Unified Strictly-Causal Multi-Scale Streaming Engine):
1. Causal Linear Expanding Envelope (q_env): strictly past [min_seen, max_seen]
   unclipped relative excursion without log compression.
2. Adaptive NLMS AR(2) + Trend + Phase-Blended Diurnal Predictor with
   un-winsorized W_l=4000 rolling mean/std predictive tail likelihood (z_A, z_b, z_ce),
   delayed non-adjacent 32-point BlockCache normalization (a_mult=1.60), and
   timestamp-validated reliable-period split-calendar persistence (E125 + M6-E).
3. Long-memory block-peak local residual channel (M1_v2: 9-point local median +
   diurnal residual minimum over 125 delayed 32-point blocks with Q80^2/Q50
   heavy-tail scaling and soft saturation).
4. Physical-time multi-scale sustained level shift (M4_v3: de-seasonalized/raw
   trend-extrapolated block median contrasts with [Q05, Q95] delayed boundary
   exit, reliable phase protection, and unmasked V_n self-calibration).
5. Physical-time bounded micro-block spike-density expansion (M5_v3: 2- or 4-sample
   micro-blocks, [Q90, Q98] bounded evidence, over-dispersed variance + U2_K
   self-calibration, and anti-single-spike spatial separation gates).
6. Fast variance-pre-filtered sustained activity & spread collapse (M3_fast).
7. Coupled slow-channel event tiering, valley-recovery refractory gate (M2), and
   smooth C^1 bounded calibration map S(q).

Does NOT access self.probationaryPeriod, self.inputMin, self.inputMax, labels, or filenames.
"""

from __future__ import annotations

from collections import deque
import math
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np
import pandas

from nab.detectors.base import AnomalyDetector

# =====================================================================
# Global frozen hyperparameters (shared identically across all 58 files)
# =====================================================================

DT_SAMPLE_TARGET = 31
MIN_DT_SECONDS = 1.0
MAX_DT_SECONDS = 86400.0

PHASE_MIN = 4
PHASE_MAX = 1440

W_S_SECONDS = 3000.0
W_S_MIN = 3
W_S_MAX = 10

W_M_SECONDS = 9600.0
W_M_MIN = 8
W_M_MAX = 32

W_L_HISTORY = 4000
MIN_LONG_SAMPLES = 80

WARMUP_ENV_LIK = 120
MIN_Z_SAMPLES = 10
MIN_RESID_SAMPLES = 20
HUBER_START = 30
HUBER_SIGMA_CLIP = 4.0

ENV_MIN_EXCURSION = 0.04
RESID_CLIP = 8.0
CAL_SKILL_START = 0.85
CAL_SKILL_WIDTH = 0.40

BLOCK_SIZE = 32
HISTORY_BLOCKS = 125
MIN_BLOCKS = 16
Z_STAR = 3.480756404346204
A_MULT = 1.60
C_MULT = 1.25
LOG1P_250 = math.log1p(2.50)

# M1_v2 constants
M1_MULT = 1.10
M1_CAP_K = 10.0
M1_BASE = 0.61

# M3_fast constants
M3_SCORE = 0.65

# M4_v3 constants
M4_TMIN = 6.5
M4_U2M = 1.65
M4_CAP_K = 2.0

# M5_v3 constants
M5_Z = 5.0
M5_U2M = 1.20

# M2 coupled refractory gate constants
REST_STEPS = 150
EMIT_GATE = 0.35
STRONG_GATE = 0.60
STRONG_BREAK_SCORE = 0.80
STRONG_MIN_AGE = 30
STRONG_VALLEY_MAX = 0.45
STRONG_UPGRADE_STEP = 0.12
WEAK_UPGRADE_STEP = 0.10
ENV_BYPASS_LEVEL = 0.72

SQRT2 = math.sqrt(2.0)
LOG10 = math.log(10.0)
LOG2PI_HALF = 0.5 * math.log(2.0 * math.pi)

FAM_NONE = 0
FAM_PEAK = 1
FAM_LEVEL = 2
FAM_CAL = 3
FAM_COL = 4
FAM_DENSE = 5


def _g_soft(r: float, k: float) -> float:
    if r <= 1.0:
        return r
    d = r - 1.0
    return 1.0 + d / (1.0 + k * d)


def _z_to_q_unclipped(z: float) -> float:
    if z <= 0.0:
        return 0.0
    if z <= 6.0:
        p = 0.5 * math.erfc(z / SQRT2)
        if p > 0.0:
            return max(0.0, -math.log10(p) / 6.0)
    return (0.5 * z * z + LOG2PI_HALF + math.log(z)) / (6.0 * LOG10)


def _smooth_S(q: float) -> float:
    if q <= 0.0:
        return 0.0
    if q <= 0.61:
        return q
    d = q - 0.61
    return 0.61 + 0.39 * d / (0.39 + d)


def _tier_of(q: float) -> int:
    if q >= 0.75:
        return 3
    if q >= 0.61:
        return 2
    if q >= 0.50:
        return 1
    return 0


def _u2_nonadj(arr: np.ndarray) -> float:
    n = len(arr)
    if n < 3:
        return float(np.max(arr)) if n > 0 else 0.0
    best1 = -math.inf
    best1_i = -1
    for idx in range(n):
        v = float(arr[idx])
        if v > best1:
            best1 = v
            best1_i = idx
    best2 = -math.inf
    for idx in range(n):
        if abs(idx - best1_i) > 1:
            v = float(arr[idx])
            if v > best2:
                best2 = v
    return best2 if best2 > -math.inf else best1


class _DelayVarianceBuffer:
    """Maintains un-winsorized rolling mean/std over trailing W_l delayed samples in O(1)."""

    __slots__ = ("maxlen", "q", "sum_v", "sum_sq")

    def __init__(self, maxlen: int = W_L_HISTORY) -> None:
        self.maxlen = maxlen
        self.q: Deque[float] = deque()
        self.sum_v = 0.0
        self.sum_sq = 0.0

    def push(self, val: float) -> None:
        self.q.append(val)
        self.sum_v += val
        self.sum_sq += val * val
        if len(self.q) > self.maxlen:
            old = self.q.popleft()
            self.sum_v -= old
            self.sum_sq -= old * old

    def stats(self) -> Optional[Tuple[float, float]]:
        n = len(self.q)
        if n < MIN_LONG_SAMPLES:
            return None
        mu = self.sum_v / n
        var = (self.sum_sq / n) - (mu * mu)
        if var < 1e-6:
            var = 1e-6
        return mu, math.sqrt(var)


class _BlockCache:
    """Maintains delayed 32-point block maxima and cached non-adjacent 2nd-largest U_2."""

    __slots__ = (
        "block_size",
        "max_blocks",
        "delay_blocks",
        "delay_q",
        "hist_q",
        "cur_max",
        "cur_cnt",
        "next_block_idx",
        "u2_val",
    )

    def __init__(
        self,
        block_size: int = BLOCK_SIZE,
        max_blocks: int = HISTORY_BLOCKS,
        delay_blocks: int = 6,
    ) -> None:
        self.block_size = block_size
        self.max_blocks = max_blocks
        self.delay_blocks = delay_blocks
        self.delay_q: Deque[Tuple[int, float]] = deque()
        self.hist_q: Deque[Tuple[int, float]] = deque()
        self.cur_max = 0.0
        self.cur_cnt = 0
        self.next_block_idx = 0
        self.u2_val = 0.0

    def push(self, val: float) -> None:
        if self.cur_cnt == 0 or val > self.cur_max:
            self.cur_max = val
        self.cur_cnt += 1
        if self.cur_cnt >= self.block_size:
            self.delay_q.append((self.next_block_idx, self.cur_max))
            self.next_block_idx += 1
            self.cur_cnt = 0
            pushed_hist = False
            while len(self.delay_q) > self.delay_blocks:
                self.hist_q.append(self.delay_q.popleft())
                if len(self.hist_q) > self.max_blocks:
                    self.hist_q.popleft()
                pushed_hist = True
            if pushed_hist and len(self.hist_q) >= 3:
                self._recompute_u2()

    def _recompute_u2(self) -> None:
        best1_val = -math.inf
        best1_idx = -1
        for idx, val in self.hist_q:
            if val > best1_val:
                best1_val = val
                best1_idx = idx
        best2_val = -math.inf
        for idx, val in self.hist_q:
            if abs(idx - best1_idx) > 1 and val > best2_val:
                best2_val = val
        if best2_val > -math.inf:
            self.u2_val = best2_val

    def ready(self, min_blocks: int = MIN_BLOCKS) -> bool:
        return len(self.hist_q) >= min_blocks


class CausalStreamDetector(AnomalyDetector):
    """Strictly causal streaming anomaly detector (v13)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._reset_state()

    def initialize(self) -> None:
        self._reset_state()

    def _reset_state(self) -> None:
        self.n_valid = 0
        self.last_ts: Optional[pandas.Timestamp] = None
        self.last_epoch = 0.0

        self.dt_samples: List[float] = []
        self.dt_med = 300.0
        self.dt_locked = False
        self.period: Optional[int] = None
        self.cal_ema: List[float] = []
        self.cal_cnt: List[int] = []
        self.cal_e0 = 0.0
        self.cal_ec = 0.0
        self.cal_evals = 0

        self.cal_g_ema: List[List[float]] = [[], []]
        self.cal_g_cnt: List[List[int]] = [[], []]
        self.cal_g_err: List[List[float]] = [[], []]
        self.cal_g_err_cnt: List[List[int]] = [[], []]
        self.e_split = 0.0
        self.e_pool = 0.0
        self.e_base = 0.0
        self.split_evals = 0

        self.mu_x = 0.0
        self.var_x = 1.0
        self.w_ar = [0.0, 0.7, 0.0, 0.0, 0.0]
        self.z1 = 0.0
        self.z2 = 0.0

        self.min_seen = 0.0
        self.max_seen = 0.0
        self.prev_x = 0.0

        self.w_s = W_S_MAX
        self.w_m = W_M_MAX

        self.sq_ae: Deque[float] = deque()
        self.sum_ae_s = 0.0
        self.mq_ae: Deque[float] = deque()
        self.sum_ae_m = 0.0
        self.mq_se: Deque[float] = deque()
        self.sum_se_m = 0.0
        self.sq_ce: Deque[float] = deque()
        self.sum_ce_s = 0.0
        self.mq_ce: Deque[float] = deque()
        self.sum_ce_m = 0.0

        self.sq_ec: Deque[float] = deque()
        self.sum_ec_s = 0.0
        self.sq_aec: Deque[float] = deque()
        self.sum_aec_s = 0.0
        self.sq_ac: Deque[float] = deque()
        self.sum_ac_s = 0.0

        self.mq_ec: Deque[float] = deque()
        self.sum_ec_m = 0.0
        self.mq_aec: Deque[float] = deque()
        self.sum_aec_m = 0.0
        self.mq_ac: Deque[float] = deque()
        self.sum_ac_m = 0.0

        self.lq_ae = _DelayVarianceBuffer(W_L_HISTORY)
        self.lq_se = _DelayVarianceBuffer(W_L_HISTORY)
        self.lq_ce = _DelayVarianceBuffer(W_L_HISTORY)

        init_delay = max(1, math.ceil(6.0 * self.w_m / BLOCK_SIZE))
        self.bc_A = _BlockCache(BLOCK_SIZE, HISTORY_BLOCKS, init_delay)
        self.bc_C = _BlockCache(BLOCK_SIZE, HISTORY_BLOCKS, init_delay)

        cap = 4096
        self.buf_cap = cap
        self.x_buf = np.empty(cap, dtype=np.float64)
        self.u_buf = np.empty(cap, dtype=np.float64)
        self.ts_buf = np.empty(cap, dtype=np.float64)
        self.dx_buf = np.empty(cap, dtype=np.float64)
        self.first_cal_idx = -1

        self.mb_len = 4
        mb_cap = 2048
        self.mb_cap = mb_cap
        self.mb_max_dx = np.empty(mb_cap, dtype=np.float64)
        self.n_mb = 0

        self.p_d = 0
        self.p_w = 0
        self.p_rel: Optional[int] = None

        self.m1_x9: Deque[float] = deque(maxlen=9)
        self.m1_cur_max = 0.0
        self.m1_cur_cnt = 0
        self.m1_delay_q: Deque[float] = deque()
        self.m1_hist: Deque[float] = deque(maxlen=HISTORY_BLOCKS)
        self.m1_U_P: Optional[float] = None

        all_m4 = (16, 32, 64, 128, 256)
        self.m4_scales: Tuple[int, ...] = (64, 128, 256)
        self.m4_due_mod = 32
        self.m4_V_hist: Dict[int, Deque[float]] = {n: deque(maxlen=48) for n in all_m4}
        self.m4_V_delay: Dict[int, Deque[float]] = {n: deque() for n in all_m4}
        self.m4_blk_max: Dict[int, float] = {n: 0.0 for n in all_m4}
        self.m4_blk_cnt: Dict[int, int] = {n: 0 for n in all_m4}
        self.m4_prev_eval: Dict[int, float] = {n: 0.0 for n in all_m4}

        self.m5_scales: Tuple[int, ...] = (32, 64, 128, 256)
        self.m5_due_mod = 16

        self.ec_hist: Deque[float] = deque(maxlen=264)

        self.ev_tier = {FAM_LEVEL: 0, FAM_DENSE: 0, FAM_COL: 0}
        self.ev_low = {FAM_LEVEL: 0, FAM_DENSE: 0, FAM_COL: 0}
        self.hold_q_L = 0.0
        self.hold_q_D = 0.0

        self.last_strong_step = -1000000
        self.last_strong_val = 0.0
        self.last_strong_family = FAM_NONE
        self.last_strong_dir = 0
        self.last_override_step = -1000000
        self.quiet_count = 0
        self.recovered = False
        self.valley = 1.0
        self.quiet_040_cnt = 0
        self.quiet_since_strong = False

        self.last_weak_step = -1000000
        self.last_weak_val = 0.0

    def _grow_buffers(self) -> None:
        nc = self.buf_cap * 2
        for attr in ("x_buf", "u_buf", "ts_buf", "dx_buf"):
            old = getattr(self, attr)
            new_arr = np.empty(nc, dtype=np.float64)
            new_arr[: self.buf_cap] = old
            setattr(self, attr, new_arr)
        self.buf_cap = nc

    def _grow_mb(self) -> None:
        nc = self.mb_cap * 2
        new_arr = np.empty(nc, dtype=np.float64)
        new_arr[: self.mb_cap] = self.mb_max_dx
        self.mb_max_dx = new_arr
        self.mb_cap = nc

    def _check_period_valid(self, p: int, n_pts: int) -> Tuple[bool, float]:
        if p <= 0 or n_pts < 3 * p + 1:
            return False, 1.0
        ts_cur = self.ts_buf[n_pts - 2 * p : n_pts]
        ts_lag = self.ts_buf[n_pts - 3 * p : n_pts - p]
        expected = p * self.dt_med
        if float(np.mean(np.abs((ts_cur - ts_lag) - expected) <= 0.15 * expected)) < 0.85:
            return False, 1.0
        seg = self.x_buf[n_pts - 2 * p : n_pts]
        med = float(np.median(seg))
        dev = np.abs(seg - med)
        c_clip = float(np.quantile(dev, 0.95))
        e0 = float(np.mean(np.minimum(dev, c_clip)))
        if e0 <= 1e-12:
            return False, 1.0
        ep = float(np.mean(np.minimum(np.abs(seg - self.x_buf[n_pts - 3 * p : n_pts - p]), c_clip)))
        return (ep / (e0 + 1e-12)) < 0.70, ep

    def _update_reliable_period(self, n_pts: int) -> None:
        ok_d, ep_d = self._check_period_valid(self.p_d, n_pts)
        ok_w, ep_w = self._check_period_valid(self.p_w, n_pts)
        if ok_w and (not ok_d or ep_w <= 0.85 * ep_d):
            self.p_rel = self.p_w
        elif ok_d:
            self.p_rel = self.p_d
        else:
            self.p_rel = None

    def _aligned_lag_vals(self, idx: int, p: int, ks: Tuple[int, ...] = (1, 2, 3)) -> List[float]:
        out: List[float] = []
        ts_i = self.ts_buf[idx]
        for k in ks:
            j = idx - k * p
            if j >= 0:
                exp = k * p * self.dt_med
                if abs((ts_i - self.ts_buf[j]) - exp) <= 0.18 * exp:
                    out.append(float(self.x_buf[j]))
        return out

    def _m1_update_cache(self, a_val: float) -> None:
        if self.m1_cur_cnt == 0 or a_val > self.m1_cur_max:
            self.m1_cur_max = a_val
        self.m1_cur_cnt += 1
        if self.m1_cur_cnt >= BLOCK_SIZE:
            self.m1_delay_q.append(self.m1_cur_max)
            self.m1_cur_cnt = 0
            pushed = False
            while len(self.m1_delay_q) > 2:
                self.m1_hist.append(self.m1_delay_q.popleft())
                pushed = True
            if pushed and len(self.m1_hist) >= MIN_BLOCKS:
                arr = np.fromiter(self.m1_hist, dtype=np.float64, count=len(self.m1_hist))
                q50, q80 = np.quantile(arr, [0.50, 0.80])
                if q50 > 1e-12:
                    u2 = _u2_nonadj(arr)
                    last8 = sorted(arr[-8:])
                    med8 = 0.5 * (last8[3] + last8[4])
                    self.m1_U_P = M1_MULT * max(2.25 * q80, (q80 * q80) / q50, 1.25 * u2, 1.80 * med8)
                else:
                    self.m1_U_P = None

    def _eval_M3_fast(self, i: int, n_pts: int) -> float:
        if (i + 1) % 32 != 0:
            return 0.0
        n = 64
        M = min(32, (n_pts - 1 - 2 * n) // n)
        if M < 12:
            return 0.0
        ref_end = n_pts - 2 * n
        ref_start = ref_end - M * n
        if ref_start < 1:
            return 0.0

        x_0 = self.x_buf[n_pts - n : n_pts]
        x_r = self.x_buf[ref_start:ref_end]
        x_mat = x_r.reshape(M, n)
        std_0 = float(np.std(x_0))
        med_std_hist = float(np.median(np.std(x_mat, axis=1)))
        if med_std_hist <= 1e-12 or std_0 >= 0.25 * med_std_hist:
            return 0.0

        d_r = self.dx_buf[ref_start:ref_end]
        c_d = float(np.quantile(d_r, 0.90))
        d_mat = d_r.reshape(M, n)
        p_hist = np.mean(d_mat > 1e-12, axis=1)
        if float(np.median(p_hist)) < 0.80 or float(np.quantile(p_hist, 0.20)) < 0.50:
            return 0.0
        a_hist = np.mean(np.minimum(d_mat, c_d), axis=1)
        v_hist = np.quantile(x_mat, 0.90, axis=1) - np.quantile(x_mat, 0.10, axis=1)
        a_med = float(np.median(a_hist))
        v_med = float(np.median(v_hist))
        if a_med <= 1e-12 or v_med <= 1e-12:
            return 0.0

        d_0 = self.dx_buf[n_pts - n : n_pts]
        a_0_arr = np.minimum(d_0, c_d)
        if float(np.mean(a_0_arr[:32])) >= 0.50 * a_med or float(np.mean(a_0_arr[32:])) >= 0.50 * a_med:
            return 0.0
        a_0 = float(np.mean(a_0_arr))
        if a_0 >= 0.45 * a_med:
            return 0.0
        v_0 = float(np.quantile(x_0, 0.90) - np.quantile(x_0, 0.10))
        v_q10 = float(np.quantile(v_hist, 0.10))
        if v_0 >= 0.17 * v_med or v_0 >= 0.95 * v_q10:
            return 0.0

        if self.p_rel is not None:
            p = self.p_rel
            a_phis: List[float] = []
            v_phis: List[float] = []
            ts_i = self.ts_buf[i]
            for k in (1, 2, 3):
                end_k = n_pts - k * p
                st_k = end_k - n
                if st_k >= 1:
                    exp = k * p * self.dt_med
                    if abs((ts_i - self.ts_buf[end_k - 1]) - exp) <= 0.18 * exp:
                        a_phis.append(float(np.mean(np.minimum(self.dx_buf[st_k:end_k], c_d))))
                        xk = self.x_buf[st_k:end_k]
                        v_phis.append(float(np.quantile(xk, 0.90) - np.quantile(xk, 0.10)))
            if a_phis and (a_0 >= 0.50 * float(np.median(a_phis)) or v_0 >= 0.50 * float(np.median(v_phis))):
                return 0.0

        return M3_SCORE

    def _push_m4_hist(self, n: int, val: float) -> None:
        if self.m4_blk_cnt[n] == 0 or val > self.m4_blk_max[n]:
            self.m4_blk_max[n] = val
        self.m4_blk_cnt[n] += 1
        if self.m4_blk_cnt[n] >= 2:
            self.m4_V_delay[n].append(self.m4_blk_max[n])
            self.m4_blk_cnt[n] = 0
            while len(self.m4_V_delay[n]) > 1:
                self.m4_V_hist[n].append(self.m4_V_delay[n].popleft())

    def _eval_M4_v3(self, i: int, n_pts: int, cal_skill: float) -> Tuple[float, int]:
        best_r = 0.0
        best_dir = 0
        cur_res: Dict[int, Tuple[float, int, bool]] = {}

        for n in self.m4_scales:
            if (i + 1) % (n // 2) != 0 or n_pts < 10 * n:
                continue
            if self.period is not None and self.period <= 288 and n_pts < max(10 * n, 2 * self.period + 64):
                continue

            start_ref = n_pts - 10 * n
            use_u = (
                cal_skill >= 0.25
                and self.cal_evals >= max(32, (self.period or 24))
                and self.first_cal_idx >= 0
                and start_ref >= self.first_cal_idx
            )
            buf = self.u_buf if use_u else self.x_buf

            R = buf[start_ref : n_pts - 2 * n]
            ref_mat = R.reshape(8, n)
            B_ref = np.median(ref_mat[::-1], axis=1)
            b = float(np.median((B_ref[0:4] - B_ref[4:8]) * 0.25))
            m = float(np.median(B_ref))
            js = np.arange(2, 10, dtype=np.float64)
            adj = B_ref + js * b
            a = float(np.median(adj))

            W0 = buf[n_pts - n : n_pts]
            B0 = float(np.median(W0))
            lo_hm = a if a < m else m
            hi_hm = m if a < m else a
            h = lo_hm if B0 < lo_hm else (hi_hm if B0 > hi_hm else B0)
            d = B0 - h
            if abs(d) <= 1e-12:
                self.m4_prev_eval[n] = 0.0
                self._push_m4_hist(n, 0.0)
                continue

            s_B = 1.4826 * float(np.median(np.abs(adj - a)))
            med_R = float(np.median(R))
            s_X = 1.4826 * float(np.median(np.abs(R - med_R)))
            if s_B <= 1e-12 and s_X <= 1e-12:
                self.m4_prev_eval[n] = 0.0
                self._push_m4_hist(n, 0.0)
                continue

            s_L = max(s_B, 0.25 * s_X, 1e-12)
            Z_L = abs(d) / s_L
            sgn = 1 if d > 0.0 else -1

            Cs = np.median(W0.reshape(4, n // 4), axis=1)
            dir_ok = int(np.sum(sgn * (Cs - h) >= max(0.5 * s_L, 0.33 * abs(d)))) >= 3

            L_q, U_q = np.quantile(R, [0.05, 0.95])
            R_s = float(U_q - L_q)
            boundary_exit = False
            if R_s > 1e-12:
                if sgn < 0 and int(np.sum(Cs < L_q - 0.04 * R_s)) >= 3:
                    boundary_exit = True
                elif sgn > 0 and int(np.sum(Cs > U_q + 0.04 * R_s)) >= 3:
                    boundary_exit = True
            Z_star_L = 1.25 * Z_L if boundary_exit else Z_L

            period_ok = True
            if self.p_rel is not None and dir_ok:
                p = self.p_rel
                k0 = max(1, math.ceil(2.0 * n / p))
                b_phis: List[float] = []
                ts_i = self.ts_buf[i]
                min_idx = self.first_cal_idx if use_u else 0
                for j in (1, 2, 3):
                    end_j = n_pts - j * k0 * p
                    st_j = end_j - n
                    if st_j >= min_idx:
                        exp = j * k0 * p * self.dt_med
                        if abs((ts_i - self.ts_buf[end_j - 1]) - exp) <= 0.18 * exp:
                            b_phis.append(float(np.median(buf[st_j:end_j])))
                if b_phis:
                    B_phi = float(np.median(b_phis))
                    if sgn * (B0 - B_phi) < max(0.4 * abs(d), s_L):
                        period_ok = False

            passed_basic = dir_ok and period_ok
            vh = self.m4_V_hist[n]
            min_blk = 6 if n >= 256 or (self.dt_med >= 1200.0 and n >= 64) else 10
            r_L = 0.0
            if passed_basic and len(vh) >= min_blk:
                arr_v = np.fromiter(vh, dtype=np.float64, count=len(vh))
                u2_v = _u2_nonadj(arr_v)
                T_L = max(M4_TMIN, M4_U2M * float(np.quantile(arr_v, 0.90)), M4_U2M * u2_v)
                r_L = Z_star_L / T_L

            cur_res[n] = (r_L, sgn if passed_basic else 0, boundary_exit)
            self._push_m4_hist(n, Z_L)

        for idx_s, n in enumerate(self.m4_scales):
            if n not in cur_res:
                continue
            r_L, sgn, b_exit = cur_res[n]
            if r_L <= 0.0 or sgn == 0:
                self.m4_prev_eval[n] = 0.0
                continue
            prev_signed = self.m4_prev_eval[n]
            adj_ok = False
            for nb_i in (idx_s - 1, idx_s + 1):
                if 0 <= nb_i < len(self.m4_scales):
                    nb_n = self.m4_scales[nb_i]
                    if nb_n in cur_res:
                        nb_r, nb_sgn, _ = cur_res[nb_n]
                        if nb_sgn == sgn and nb_r >= 0.85:
                            adj_ok = True
                    elif self.m4_prev_eval[nb_n] * sgn >= 0.85:
                        adj_ok = True
            gate_ok = (r_L >= 1.35) or (prev_signed * sgn >= 0.85) or adj_ok
            self.m4_prev_eval[n] = sgn * r_L
            emit_ok = gate_ok and (b_exit or (r_L >= 1.80))
            if emit_ok and r_L > best_r:
                best_r = r_L
                best_dir = sgn

        return best_r, best_dir

    def _eval_M5_v3(self, i: int) -> float:
        best_r = 0.0
        mb_len = self.mb_len
        for n in self.m5_scales:
            if (i + 1) % (n // 2) != 0:
                continue
            N = n // mb_len
            M = min(48, (self.n_mb - 2 * N) // N)
            if M < 12:
                continue
            ref_end = self.n_mb - 2 * N
            ref_start = ref_end - M * N
            D_R = self.mb_max_dx[ref_start:ref_end]
            D_0 = self.mb_max_dx[self.n_mb - N : self.n_mb]

            q1, q2 = np.quantile(D_R, [0.90, 0.98])
            if q2 <= q1 + 1e-12:
                Y_R = (D_R > q1 + 1e-12).astype(np.float64)
                Y_0 = (D_0 > q1 + 1e-12).astype(np.float64)
            else:
                inv_span = 0.5 / (q2 - q1)
                Y_R = np.where(D_R <= q1, 0.0, np.where(D_R >= q2, 1.0, 0.5 + (D_R - q1) * inv_span))
                Y_0 = np.where(D_0 <= q1, 0.0, np.where(D_0 >= q2, 1.0, 0.5 + (D_0 - q1) * inv_span))

            act_mask = Y_0 > 0.0
            if int(np.sum(act_mask)) < 4:
                continue
            sep = 0
            idx_a = 0
            while idx_a < N:
                if act_mask[idx_a]:
                    sep += 1
                    idx_a += 2
                    if sep >= 3:
                        break
                else:
                    idx_a += 1
            if sep < 3 or int(np.sum(np.sum(Y_0.reshape(4, N // 4), axis=1) > 0.0)) < 3:
                continue

            K_0 = float(np.sum(Y_0))
            if self.p_rel is not None:
                p = self.p_rel
                k_phis: List[float] = []
                ts_i = self.ts_buf[i]
                for k in (1, 2, 3):
                    mb_end = self.n_mb - (k * p) // mb_len
                    mb_st = mb_end - N
                    if mb_st >= 0 and (i - k * p) >= 0:
                        exp = k * p * self.dt_med
                        if abs((ts_i - self.ts_buf[i - k * p]) - exp) <= 0.18 * exp:
                            Dk = self.mb_max_dx[mb_st:mb_end]
                            if q2 <= q1 + 1e-12:
                                Yk = (Dk > q1 + 1e-12).astype(np.float64)
                            else:
                                Yk = np.where(Dk <= q1, 0.0, np.where(Dk >= q2, 1.0, 0.5 + (Dk - q1) * inv_span))
                            k_phis.append(float(np.sum(Yk)))
                if k_phis and K_0 <= float(np.median(k_phis)) + 1.0:
                    continue

            K_hist = Y_R.reshape(M, N).sum(axis=1)
            mu_K = float(np.mean(K_hist))
            V_emp = float(np.var(K_hist, ddof=1))
            V_ind = N * float(np.var(Y_R))
            V_K = (1.0 + 1.0 / M) * max(0.5, V_ind, V_emp)
            u2_K = _u2_nonadj(K_hist)
            T_K = max(mu_K + M5_Z * math.sqrt(V_K), M5_U2M * u2_K + 1.2)
            r_D = max(0.0, K_0 - mu_K) / max(T_K - mu_K, 1e-12)
            if r_D > best_r:
                best_r = r_D

        return best_r

    def handleRecord(self, inputData: Dict[str, Any]) -> Tuple[float]:
        x = float(inputData["value"])
        if not math.isfinite(x):
            return (0.0,)

        ts_raw = inputData["timestamp"]
        ts = ts_raw if isinstance(ts_raw, pandas.Timestamp) else pandas.Timestamp(ts_raw)
        epoch = ts.timestamp()

        if self.n_valid == 0:
            self.last_ts = ts
            self.last_epoch = epoch
            self.mu_x = x
            self.var_x = 1.0
            self.min_seen = x
            self.max_seen = x
            self.prev_x = x
            self.x_buf[0] = x
            self.u_buf[0] = 0.0
            self.ts_buf[0] = epoch
            self.dx_buf[0] = 0.0
            self.m1_x9.append(x)
            self.n_valid = 1
            return (0.0,)

        dt = epoch - self.last_epoch
        if dt <= 0.0:
            return (0.0,)

        self.last_ts = ts
        self.last_epoch = epoch

        i = self.n_valid
        n_pts = i + 1
        if n_pts >= self.buf_cap:
            self._grow_buffers()
        dx_abs = abs(x - self.prev_x)
        self.x_buf[i] = x
        self.ts_buf[i] = epoch
        self.dx_buf[i] = dx_abs

        # Clock & physical-time scale locking after 31 positive intervals
        if len(self.dt_samples) < DT_SAMPLE_TARGET:
            self.dt_samples.append(dt)
            if len(self.dt_samples) == DT_SAMPLE_TARGET:
                s_dt = sorted(self.dt_samples)
                self.dt_med = max(MIN_DT_SECONDS, min(MAX_DT_SECONDS, s_dt[DT_SAMPLE_TARGET // 2]))
                self.dt_locked = True
                P = max(PHASE_MIN, min(PHASE_MAX, int(round(86400.0 / self.dt_med))))
                self.period = P
                self.cal_ema = [0.0] * P
                self.cal_cnt = [0] * P
                self.cal_g_ema = [[0.0] * P, [0.0] * P]
                self.cal_g_cnt = [[0] * P, [0.0] * P]
                self.cal_g_err = [[0.0] * P, [0.0] * P]
                self.cal_g_err_cnt = [[0] * P, [0.0] * P]

                pd_cand = int(round(86400.0 / self.dt_med))
                self.p_d = pd_cand if 4 <= pd_cand <= 1440 else 0
                pw_cand = int(round(604800.0 / self.dt_med))
                self.p_w = pw_cand if 4 <= pw_cand <= 2016 else 0

                self.w_s = max(W_S_MIN, min(W_S_MAX, int(round(W_S_SECONDS / self.dt_med))))
                self.w_m = max(W_M_MIN, min(W_M_MAX, int(round(W_M_SECONDS / self.dt_med))))

                delay_blk = max(1, math.ceil(6.0 * self.w_m / BLOCK_SIZE))
                self.bc_A.delay_blocks = delay_blk
                self.bc_C.delay_blocks = delay_blk

                if self.dt_med >= 1200.0:
                    self.mb_len = 2
                    self.m5_scales = (16, 32, 64)
                    self.m5_due_mod = 8
                    self.m4_scales = (16, 32, 64)
                    self.m4_due_mod = 8
                else:
                    self.mb_len = 4
                    self.m5_scales = (32, 64, 128, 256)
                    self.m5_due_mod = 16
                    self.m4_scales = (64, 128, 256)
                    self.m4_due_mod = 32

                self.n_mb = 0
                mb_l = self.mb_len
                for b_end in range(mb_l, n_pts + 1, mb_l):
                    if self.n_mb >= self.mb_cap:
                        self._grow_mb()
                    self.mb_max_dx[self.n_mb] = float(np.max(self.dx_buf[b_end - mb_l : b_end]))
                    self.n_mb += 1

                while len(self.sq_ae) > self.w_s:
                    self.sum_ae_s -= self.sq_ae.popleft()
                while len(self.mq_ae) > self.w_m:
                    self.sum_ae_m -= self.mq_ae.popleft()
                while len(self.mq_se) > self.w_m:
                    self.sum_se_m -= self.mq_se.popleft()
                while len(self.sq_ce) > self.w_s:
                    self.sum_ce_s -= self.sq_ce.popleft()
                while len(self.mq_ce) > self.w_m:
                    self.sum_ce_m -= self.mq_ce.popleft()
                while len(self.sq_ec) > self.w_s:
                    self.sum_ec_s -= self.sq_ec.popleft()
                    self.sum_aec_s -= self.sq_aec.popleft()
                    self.sum_ac_s -= self.sq_ac.popleft()
                while len(self.mq_ec) > self.w_m:
                    self.sum_ec_m -= self.mq_ec.popleft()
                    self.sum_aec_m -= self.mq_aec.popleft()
                    self.sum_ac_m -= self.mq_ac.popleft()
        elif n_pts % self.mb_len == 0:
            if self.n_mb >= self.mb_cap:
                self._grow_mb()
            self.mb_max_dx[self.n_mb] = float(np.max(self.dx_buf[n_pts - self.mb_len : n_pts]))
            self.n_mb += 1

        if self.p_d > 0 and n_pts >= 3 * self.p_d + 1 and (i % max(32, self.p_d // 4) == 0):
            self._update_reliable_period(n_pts)

        # 1. Causal Linear Expanding Envelope (strictly past min_seen, max_seen)
        q_env = 0.0
        if i >= WARMUP_ENV_LIK:
            rng = self.max_seen - self.min_seen
            if rng > 1e-12:
                ex = 0.0
                if x > self.max_seen:
                    ex = (x - self.max_seen) / rng
                elif x < self.min_seen:
                    ex = (self.min_seen - x) / rng
                if ex >= ENV_MIN_EXCURSION:
                    q_env = 0.72 + 1.12 * ex

        if x > self.max_seen:
            self.max_seen = x
        if x < self.min_seen:
            self.min_seen = x

        # 2. Adaptive NLMS AR(2)+Trend+Phase-Blended Diurnal + Split Calendar
        sig_x = math.sqrt(max(self.var_x, 1e-12))
        zi = max(-20.0, min(20.0, (x - self.mu_x) / sig_x)) if i >= MIN_Z_SAMPLES else 0.0

        cal_z = 0.0
        cal_val: Optional[float] = None
        cal_g_star: Optional[float] = None
        phi = 0
        grp = 1 if ts.dayofweek >= 5 else 0
        if self.period is not None:
            P = self.period
            secs = ts.hour * 3600 + ts.minute * 60 + ts.second
            phi = int(round((secs / 86400.0) * P)) % P
            c_num = 0.0
            cs_num = 0.0
            c_den = 0.0
            for off, wt in ((-1, 1.0), (0, 2.0), (1, 1.0)):
                p_idx = (phi + off) % P
                if self.cal_cnt[p_idx] >= 2:
                    c_pool_off = self.cal_ema[p_idx]
                    c_num += wt * c_pool_off
                    ng_off = self.cal_g_cnt[grp][p_idx]
                    if ng_off > 0:
                        w_off = ng_off / (ng_off + 3.0)
                        c_star_off = c_pool_off + w_off * (self.cal_g_ema[grp][p_idx] - c_pool_off)
                    else:
                        c_star_off = c_pool_off
                    cs_num += wt * c_star_off
                    c_den += wt
            if c_den > 0.0:
                cal_val = c_num / c_den
                cal_g_star = cs_num / c_den
                cal_z = max(-20.0, min(20.0, (cal_val - self.mu_x) / sig_x))

        if cal_val is not None:
            self.u_buf[i] = x - cal_val
            if self.first_cal_idx < 0:
                self.first_cal_idx = i
        else:
            self.u_buf[i] = 0.0

        w = self.w_ar
        f0 = 1.0
        f1 = self.z1
        f2 = self.z2
        f3 = self.z1 - self.z2
        f4 = cal_z
        z_hat = w[0] * f0 + w[1] * f1 + w[2] * f2 + w[3] * f3 + w[4] * f4

        is_flat = (i < MIN_RESID_SAMPLES) or (self.var_x <= 1e-18 and abs(x - self.mu_x) <= 1e-12)
        if is_flat:
            e_raw = 0.0
            ce = 0.0
        else:
            e_raw = (x - (self.mu_x + z_hat * sig_x)) / sig_x
            ce = min(RESID_CLIP, abs(x - cal_val) / sig_x) if cal_val is not None else 0.0

        e_sgn = math.copysign(min(RESID_CLIP, abs(e_raw)), e_raw) if e_raw != 0.0 else 0.0
        ae = abs(e_sgn)

        cal_skill = 0.0
        if cal_val is not None and self.cal_evals >= max(16, (self.period or 24) // 2) and self.cal_e0 > 1e-8:
            ratio = self.cal_ec / (self.cal_e0 + 1e-8)
            cal_skill = max(0.0, min(1.0, (CAL_SKILL_START - ratio) / CAL_SKILL_WIDTH))

        if cal_g_star is not None and not is_flat:
            e_c = x - cal_g_star
            aec = abs(e_c)
            ng_cur = self.cal_g_cnt[grp][phi]
            wg_cur = (ng_cur / (ng_cur + 3.0)) if ng_cur > 0 else 0.0
            a_slot = self.cal_g_err[grp][phi] if self.cal_g_err_cnt[grp][phi] > 0 else self.e_split
            a_t = max(wg_cur * a_slot + (1.0 - wg_cur) * self.e_split, 0.05 * sig_x)
        else:
            e_c = 0.0
            aec = 0.0
            a_t = 0.0

        self.sq_ae.append(ae)
        self.sum_ae_s += ae
        pop_ae = self.sq_ae.popleft() if len(self.sq_ae) > self.w_s else None
        if pop_ae is not None:
            self.sum_ae_s -= pop_ae

        self.mq_ae.append(ae)
        self.sum_ae_m += ae
        if len(self.mq_ae) > self.w_m:
            self.sum_ae_m -= self.mq_ae.popleft()

        self.mq_se.append(e_sgn)
        self.sum_se_m += e_sgn
        pop_se = self.mq_se.popleft() if len(self.mq_se) > self.w_m else None
        if pop_se is not None:
            self.sum_se_m -= pop_se

        self.sq_ce.append(ce)
        self.sum_ce_s += ce
        pop_ce = self.sq_ce.popleft() if len(self.sq_ce) > self.w_s else None
        if pop_ce is not None:
            self.sum_ce_s -= pop_ce

        self.mq_ce.append(ce)
        self.sum_ce_m += ce
        if len(self.mq_ce) > self.w_m:
            self.sum_ce_m -= self.mq_ce.popleft()

        self.sq_ec.append(e_c)
        self.sum_ec_s += e_c
        self.sq_aec.append(aec)
        self.sum_aec_s += aec
        self.sq_ac.append(a_t)
        self.sum_ac_s += a_t
        if len(self.sq_ec) > self.w_s:
            self.sum_ec_s -= self.sq_ec.popleft()
            self.sum_aec_s -= self.sq_aec.popleft()
            self.sum_ac_s -= self.sq_ac.popleft()

        self.mq_ec.append(e_c)
        self.sum_ec_m += e_c
        self.mq_aec.append(aec)
        self.sum_aec_m += aec
        self.mq_ac.append(a_t)
        self.sum_ac_m += a_t
        if len(self.mq_ec) > self.w_m:
            self.sum_ec_m -= self.mq_ec.popleft()
            self.sum_aec_m -= self.mq_aec.popleft()
            self.sum_ac_m -= self.mq_ac.popleft()

        # 3. Slow-channel detectors (M4 level shift, M5 spike density, M3 collapse)
        r_L, dir_L = (0.0, 0)
        q_L = 0.0
        if i >= WARMUP_ENV_LIK and self.dt_locked:
            r_L, dir_L = self._eval_M4_v3(i, n_pts, cal_skill)
            q_L = 0.61 * _g_soft(r_L, M4_CAP_K) if r_L > 0.0 else 0.0
            if (i + 1) % self.m4_due_mod == 0:
                self.hold_q_L = q_L

        r_D = 0.0
        q_D = 0.0
        if i >= WARMUP_ENV_LIK and self.dt_locked and self.n_mb >= 48:
            r_D = self._eval_M5_v3(i)
            q_D = 0.61 * _g_soft(r_D, 1.0) if r_D > 0.0 else 0.0
            if (i + 1) % self.m5_due_mod == 0:
                self.hold_q_D = q_D

        q_col = 0.0
        if i >= WARMUP_ENV_LIK:
            q_col = self._eval_M3_fast(i, n_pts)

        # 4. Predictive tail likelihood & A110 normalization
        A_t = 0.0
        st_ae = self.lq_ae.stats()
        ae_ready = st_ae is not None and len(self.sq_ae) == self.w_s
        if ae_ready:
            mu_l, sd_l = st_ae
            z_s = (self.sum_ae_s / self.w_s - mu_l) / sd_l
            if z_s > A_t:
                A_t = z_s
            if len(self.mq_ae) == self.w_m:
                z_m = ((self.sum_ae_m / self.w_m - mu_l) / sd_l) * 1.15
                if z_m > A_t:
                    A_t = z_m

        z_A = 0.0
        if A_t > 0.0:
            if self.bc_A.ready(MIN_BLOCKS):
                z_A = Z_STAR * (A_t / max(Z_STAR, A_MULT * self.bc_A.u2_val))
            else:
                z_A = A_t

        z_b = 0.0
        b_dir = 0
        st_se = self.lq_se.stats()
        if st_se is not None and len(self.mq_se) == self.w_m:
            mu_l, sd_l = st_se
            b_diff = self.sum_se_m / self.w_m - mu_l
            z_b = (abs(b_diff) / sd_l) * 1.15
            b_dir = 1 if b_diff > 0.0 else (-1 if b_diff < 0.0 else 0)

        z_ce = 0.0
        st_ce = self.lq_ce.stats()
        if cal_skill > 0.0 and st_ce is not None and len(self.sq_ce) == self.w_s:
            mu_l, sd_l = st_ce
            z_cs = ((self.sum_ce_s / self.w_s - mu_l) / sd_l) * cal_skill
            if z_cs > z_ce:
                z_ce = z_cs
            if len(self.mq_ce) == self.w_m:
                z_cm = ((self.sum_ce_m / self.w_m - mu_l) / sd_l) * 1.15 * cal_skill
                if z_cm > z_ce:
                    z_ce = z_cm

        # E125 split-calendar persistence
        C_raw = 0.0
        split_active = (
            self.period is not None
            and cal_g_star is not None
            and not is_flat
            and self.cal_g_cnt[grp][phi] >= 2
            and self.split_evals >= max(16, self.period)
            and self.e_split <= 1.02 * self.e_pool
            and self.e_split <= 0.90 * self.e_base
        )
        if split_active:
            if len(self.sq_ec) == self.w_s and self.sum_aec_s > 1e-12:
                abs_s = abs(self.sum_ec_s)
                if abs_s >= 0.65 * self.sum_aec_s:
                    cs_val = math.log1p(abs_s / max(self.sum_ac_s, 1e-12))
                    if cs_val > C_raw:
                        C_raw = cs_val
            if len(self.mq_ec) == self.w_m and self.sum_aec_m > 1e-12:
                abs_m = abs(self.sum_ec_m)
                if abs_m >= 0.65 * self.sum_aec_m:
                    cm_val = math.log1p(abs_m / max(self.sum_ac_m, 1e-12))
                    if cm_val > C_raw:
                        C_raw = cm_val

        z_C = 0.0
        if C_raw > 0.0 and self.bc_C.ready(MIN_BLOCKS):
            T_C = max(LOG1P_250, C_MULT * self.bc_C.u2_val)
            z_C = Z_STAR * (C_raw / T_C)

        # M1_v2 local block-peak extreme
        q_P_new = 0.0
        a_t_m1 = 0.0
        if len(self.m1_x9) == 9:
            m_t = sorted(self.m1_x9)[4]
            a_t_m1 = abs(x - m_t)
            a_star = a_t_m1
            if cal_val is not None and cal_skill >= 0.20:
                a_cal_ema = abs(x - cal_val)
                if a_cal_ema < a_star:
                    a_star = a_cal_ema
            if self.p_rel is not None:
                cands_p = self._aligned_lag_vals(i, self.p_rel)
                if len(cands_p) >= 2:
                    cands_p.sort()
                    med_p = cands_p[len(cands_p) // 2] if len(cands_p) % 2 == 1 else 0.5 * (cands_p[0] + cands_p[1])
                    a_p = abs(x - med_p)
                    if a_p < a_star:
                        a_star = a_p
            if i >= WARMUP_ENV_LIK and self.m1_U_P is not None:
                q_P_new = M1_BASE * _g_soft(a_star / self.m1_U_P, M1_CAP_K)

        q_A = _z_to_q_unclipped(z_A)
        q_b = _z_to_q_unclipped(z_b)
        q_ce = _z_to_q_unclipped(z_ce)
        q_C = _z_to_q_unclipped(z_C)

        # M6-E calendar persistence boost
        if self.p_rel is not None and i >= 3 * self.p_rel:
            lags_e = self._aligned_lag_vals(i, self.p_rel)
            if len(lags_e) >= 2:
                lags_e.sort()
                med_e = lags_e[len(lags_e) // 2] if len(lags_e) % 2 == 1 else 0.5 * (lags_e[0] + lags_e[1])
                e_cal_cur = abs(x - med_e)
                if len(self.ec_hist) >= 264 and q_C > 0.0:
                    ec_arr = np.fromiter(self.ec_hist, dtype=np.float64, count=264)
                    c80, c90 = np.quantile(ec_arr[:256], [0.80, 0.90])
                    cur_ec = ec_arr[256:]
                    n90_f = int(np.sum(cur_ec[:4] > c90))
                    n90_b = int(np.sum(cur_ec[4:] > c90))
                    n80_f = int(np.sum(cur_ec[:4] > c80))
                    n80_b = int(np.sum(cur_ec[4:] > c80))
                    if n90_f + n90_b >= 6 and n90_f >= 2 and n90_b >= 2:
                        q_C *= 1.30
                    elif n80_f + n80_b >= 6 and n80_f >= 2 and n80_b >= 2:
                        q_C *= 1.15
                self.ec_hist.append(e_cal_cur)

        # M2 slow-channel event tiering before fusion
        q_L_eff = q_L
        q_D_eff = q_D
        q_col_eff = q_col
        if i >= WARMUP_ENV_LIK and self.dt_locked:
            if (i + 1) % self.m4_due_mod == 0:
                if q_L < 0.43:
                    self.ev_low[FAM_LEVEL] += 1
                    if self.ev_low[FAM_LEVEL] >= 2:
                        self.ev_tier[FAM_LEVEL] = 0
                else:
                    self.ev_low[FAM_LEVEL] = 0
                if _tier_of(q_L) <= self.ev_tier[FAM_LEVEL]:
                    q_L_eff = 0.0
            else:
                q_L_eff = 0.0

            if (i + 1) % self.m5_due_mod == 0:
                if q_D < 0.43:
                    self.ev_low[FAM_DENSE] += 1
                    if self.ev_low[FAM_DENSE] >= 2:
                        self.ev_tier[FAM_DENSE] = 0
                else:
                    self.ev_low[FAM_DENSE] = 0
                if _tier_of(q_D) <= self.ev_tier[FAM_DENSE]:
                    q_D_eff = 0.0
            else:
                q_D_eff = 0.0

            if (i + 1) % 32 == 0:
                if q_col < 0.43:
                    self.ev_low[FAM_COL] += 1
                    if self.ev_low[FAM_COL] >= 2:
                        self.ev_tier[FAM_COL] = 0
                else:
                    self.ev_low[FAM_COL] = 0
                if _tier_of(q_col) <= self.ev_tier[FAM_COL]:
                    q_col_eff = 0.0
            else:
                q_col_eff = 0.0

        fam_scores = (
            (max(q_env, q_A, q_P_new), FAM_PEAK),
            (max(q_b, q_L_eff), FAM_LEVEL),
            (max(q_ce, q_C), FAM_CAL),
            (q_col_eff, FAM_COL),
            (q_D_eff, FAM_DENSE),
        )
        raw_q = 0.0
        win_fam = FAM_NONE
        for sc, fm in fam_scores:
            if sc > raw_q:
                raw_q = sc
                win_fam = fm

        cur_dir = 0
        if win_fam == FAM_LEVEL:
            cur_dir = b_dir if q_b >= q_L_eff else dir_L
        elif win_fam == FAM_PEAK:
            cur_dir = 1 if x >= self.mu_x else -1

        # 5. Coupled Dual Refractory Emission Gate + Valley Recovery
        out_score = 0.0
        emitted = False
        if i >= WARMUP_ENV_LIK:
            track_q = max(raw_q, self.hold_q_L, self.hold_q_D)
            if track_q < EMIT_GATE:
                self.quiet_count += 1
            else:
                self.quiet_count = 0
            quiet_steps = max(3, math.ceil(self.w_s / 2.0))
            if self.quiet_count >= quiet_steps:
                self.recovered = True
            if track_q < self.valley:
                self.valley = track_q

            if track_q < 0.40:
                self.quiet_040_cnt += 1
                if self.quiet_040_cnt >= 4:
                    self.quiet_since_strong = True
            else:
                self.quiet_040_cnt = 0

            if raw_q >= STRONG_GATE:
                age = i - self.last_strong_step
                reopen_strong = (
                    12 <= age < STRONG_MIN_AGE
                    and q_b >= 0.80
                    and (
                        self.last_strong_family != FAM_LEVEL
                        or self.quiet_since_strong
                        or (cur_dir != 0 and self.last_strong_dir != 0 and cur_dir != self.last_strong_dir)
                    )
                    and (i - self.last_override_step >= 30)
                )
                weak_burst_ok = (
                    (i - self.last_weak_step >= 24)
                    or (raw_q >= self.last_weak_val + 0.08)
                    or (q_env >= ENV_BYPASS_LEVEL)
                )
                emit_strong = weak_burst_ok and (
                    self.last_strong_step < 0
                    or age >= REST_STEPS
                    or reopen_strong
                    or (
                        age >= STRONG_MIN_AGE
                        and (
                            self.recovered
                            or q_env >= ENV_BYPASS_LEVEL
                            or (
                                raw_q >= STRONG_BREAK_SCORE
                                and self.valley < STRONG_VALLEY_MAX
                                and raw_q >= self.last_strong_val + STRONG_UPGRADE_STEP
                            )
                        )
                    )
                )
                if emit_strong:
                    out_score = _smooth_S(raw_q)
                    emitted = True
                    self.last_strong_step = i
                    self.last_strong_val = raw_q
                    self.last_strong_family = win_fam
                    self.last_strong_dir = cur_dir
                    self.last_weak_step = i
                    self.last_weak_val = raw_q
                    if reopen_strong:
                        self.last_override_step = i
                    self.recovered = False
                    self.quiet_count = 0
                    self.valley = raw_q
                    self.quiet_040_cnt = 0
                    self.quiet_since_strong = False
            elif raw_q >= EMIT_GATE:
                since_weak = i - self.last_weak_step
                if since_weak >= REST_STEPS:
                    self.last_weak_val = 0.0
                aux_ok = win_fam in (FAM_LEVEL, FAM_DENSE, FAM_COL)
                weak_m2 = (
                    since_weak >= 4
                    and self.last_weak_val < 0.55 <= raw_q
                    and (raw_q - self.last_weak_val >= 0.05)
                    and aux_ok
                )
                if since_weak >= REST_STEPS or raw_q >= self.last_weak_val + WEAK_UPGRADE_STEP or weak_m2:
                    out_score = _smooth_S(raw_q)
                    emitted = True
                    self.last_weak_step = i
                    self.last_weak_val = raw_q

        if emitted:
            if win_fam == FAM_LEVEL and q_L_eff > q_b and q_L_eff >= 0.50:
                self.ev_tier[FAM_LEVEL] = _tier_of(q_L_eff)
            elif win_fam == FAM_DENSE and q_D_eff >= 0.50:
                self.ev_tier[FAM_DENSE] = _tier_of(q_D_eff)
            elif win_fam == FAM_COL and q_col_eff >= 0.50:
                self.ev_tier[FAM_COL] = _tier_of(q_col_eff)

        # 6. Update delayed stats, BlockCaches & online estimators AFTER scoring
        if pop_ae is not None:
            self.lq_ae.push(pop_ae)
        if pop_se is not None:
            self.lq_se.push(pop_se)
        if pop_ce is not None and cal_val is not None:
            self.lq_ce.push(pop_ce)

        if i >= MIN_RESID_SAMPLES:
            if ae_ready:
                self.bc_A.push(A_t)
            if split_active:
                self.bc_C.push(C_raw)

        if len(self.m1_x9) == 9:
            self._m1_update_cache(a_t_m1)
        self.m1_x9.append(x)

        if cal_val is not None:
            a_sk = 1.0 - 0.5 ** (1.0 / max(8.0, (self.period or 24) / 2.0))
            e0_cur = abs(x - self.mu_x)
            ec_cur = abs(x - cal_val)
            if self.cal_evals == 0:
                self.cal_e0 = e0_cur
                self.cal_ec = ec_cur
            else:
                self.cal_e0 = (1.0 - a_sk) * self.cal_e0 + a_sk * e0_cur
                self.cal_ec = (1.0 - a_sk) * self.cal_ec + a_sk * ec_cur
            self.cal_evals += 1

        if cal_g_star is not None and cal_val is not None:
            a_sp = 1.0 / min(self.split_evals + 1, 7 * (self.period or 24))
            es_cur = abs(x - cal_g_star)
            ep_cur = abs(x - cal_val)
            eb_cur = abs(x - self.mu_x)
            if self.split_evals == 0:
                self.e_split = es_cur
                self.e_pool = ep_cur
                self.e_base = eb_cur
            else:
                self.e_split = (1.0 - a_sp) * self.e_split + a_sp * es_cur
                self.e_pool = (1.0 - a_sp) * self.e_pool + a_sp * ep_cur
                self.e_base = (1.0 - a_sp) * self.e_base + a_sp * eb_cur
            self.split_evals += 1

        err_c = max(-3.5, min(3.5, zi - z_hat))
        n2 = f0 * f0 + f1 * f1 + f2 * f2 + f3 * f3 + f4 * f4 + 1.0
        step = 0.06 * err_c / n2
        w[0] += step * f0
        w[1] += step * f1
        w[2] += step * f2
        w[3] += step * f3
        w[4] += step * f4
        self.z2 = self.z1
        self.z1 = zi

        if i >= HUBER_START:
            dx_h = max(-HUBER_SIGMA_CLIP * sig_x, min(HUBER_SIGMA_CLIP * sig_x, x - self.mu_x))
            x_h = self.mu_x + dx_h
        else:
            x_h = x
            dx_h = x - self.mu_x

        alpha = 1.0 / min(i + 1, 500)
        self.mu_x += alpha * dx_h
        self.var_x = (1.0 - alpha) * self.var_x + alpha * dx_h * (x_h - self.mu_x)

        if self.period is not None:
            cnt_phi = self.cal_cnt[phi]
            if cnt_phi == 0:
                self.cal_ema[phi] = x_h
            else:
                ca = max(0.08, 1.0 / (cnt_phi + 1))
                self.cal_ema[phi] = (1.0 - ca) * self.cal_ema[phi] + ca * x_h
            self.cal_cnt[phi] = cnt_phi + 1

            cnt_g = self.cal_g_cnt[grp][phi]
            ca_g = 1.0 / min(cnt_g + 1, 4)
            if cnt_g == 0:
                self.cal_g_ema[grp][phi] = x_h
            else:
                self.cal_g_ema[grp][phi] = (1.0 - ca_g) * self.cal_g_ema[grp][phi] + ca_g * x_h
            self.cal_g_cnt[grp][phi] = cnt_g + 1

            if cal_g_star is not None:
                eg_h = abs(x_h - cal_g_star)
                ecnt_g = self.cal_g_err_cnt[grp][phi]
                if ecnt_g == 0:
                    self.cal_g_err[grp][phi] = eg_h
                else:
                    cea_g = 1.0 / min(ecnt_g + 1, 4)
                    self.cal_g_err[grp][phi] = (1.0 - cea_g) * self.cal_g_err[grp][phi] + cea_g * eg_h
                self.cal_g_err_cnt[grp][phi] = ecnt_g + 1

        self.prev_x = x
        self.n_valid = i + 1
        return (max(0.0, min(1.0, float(out_score))),)
