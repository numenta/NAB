# CausalStream Detector

`CausalStreamDetector` is a strictly causal, zero-training streaming anomaly detector for the Numenta Anomaly Benchmark (NAB).

## Key Compliance & Operational Properties

- **Strictly Causal & Online**: Each call to `handleRecord(inputData)` processes only the current `(timestamp, value)` record and past internal state in amortized `O(1)` time per step (zero batching, zero future lookahead, prefix consistency error `0.00e+00`).
- **Zero Training & Single Frozen Parameter Set**: All 58 NAB corpus files run with one identical, frozen global hyperparameter configuration without offline fitting.
- **No Benchmark Metadata Access**: Does not read `self.probationaryPeriod`, `self.inputMin`, `self.inputMax`, labels, or filenames.

## Architecture Overview

1. **Causal Linear Expanding Envelope (`q_env`)**: Tracks unclipped relative excursions outside strictly past `[min_seen, max_seen]` bounds.
2. **Adaptive NLMS AR(2) + Trend + Phase-Blended Diurnal Predictor**: Produces predictive residuals calibrated by un-winsorized rolling `W_l=4000` predictive tail likelihoods, delayed non-adjacent 32-point block-peak normalization (`BlockCache`), and timestamp-validated weekday/weekend diurnal persistence.
3. **Long-Memory Block-Peak Local Residual (`M1_v2`)**: Evaluates 9-point local median / diurnal residual minima against 125 delayed 32-point block maxima with `Q80^2 / Q50` heavy-tail scaling.
4. **Physical-Time Multi-Scale Sustained Level Shift (`M4_v3`)**: Contrasts trend-extrapolated de-seasonalized/raw block medians with `[Q05, Q95]` delayed boundary exits and unmasked `V_n` self-calibration.
5. **Physical-Time Micro-Block Spike-Density Expansion (`M5_v3`)**: Monitors 2- and 4-sample micro-blocks with `[Q90, Q98]` bounded evidence, over-dispersed variance + `U2_K` self-calibration, and anti-single-spike separation gates.
6. **Fast Variance-Pre-Filtered Sustained Activity & Spread Collapse (`M3_fast`)**: Captures prolonged variance/activity shifts.
7. **Coupled Refractory Event Gating (`M2`) & Smooth `C^1` Calibration Map `S(q)`**: Prevents post-event shadow saturation while preserving gradient resolution across high anomaly scores.

## Verified NAB v1.1 Results

Evaluated across all 58 NAB v1.1 time series:

| Profile | Score | Threshold | TP / FP |
| :--- | :---: | :---: | :---: |
| Standard | **76.92** | `0.5659` | `177 / 186` |
| Reward Low FP | **68.72** | `0.5823` | `170 / 174` |
| Reward Low FN | **82.07** | `0.5104` | `192 / 234` |

- `artificialNoAnomaly` false positives: **0 FP**

## Reproducibility

```bash
python run.py --detect --optimize --score --normalize -d causalStream --skipConfirmation
```
