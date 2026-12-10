# Gait summary: 20261210-050240

Run window 259.0 s, median stride 0.723 s. Strides by activity: {'L': {'run': 151, 'walk': 62}}. Table = running strides only.

Sample gaps (flash-erase stalls) interpolated: hub 108 gaps, 0.41 % missing, median 31.5 ms; shinL 552 gaps, 5.47 % missing, median 36.0 ms

| Metric | Left mean ± SD (n) | Right mean ± SD (n) | SI % (R−L) |
|---|---|---|---|
| Stride (ms) | 715.96 ± 34.88 (151) | – | – |
| Stance (ms) | 205.11 ± 16.18 (151) | – | – |
| Swing (ms) | 510.85 ± 25.13 (151) | – | – |
| Cadence (spm) | 168.05 ± 9.22 (151) | – | – |
| Duty factor | 0.29 ± 0.02 (151) | – | – |
| Shank angle at IC (°) | 26.22 ± 10.24 (151) | – | – |
| Shank angle IC minus mid-stance (°) | 34.76 ± 5.09 (151) | – | – |
| Pelvic drop vs run-median posture (°) | -1.97 ± 5.57 (151) | – | – |
| Pelvic drop excursion (°) | 4.81 ± 1.52 (151) | – | – |
| IMU − FSR contact (ms) | 35.02 ± 6.56 (149) | – | – |
| Pace (min/km) | – | – | – |
| HR (bpm) | – | – | – |

## Contact detection: firmware v1 vs offline v2

| Leg | Method | strides | stance (ms) | stride (ms) | duty factor | stride CV % |
|---|---|---|---|---|---|---|
| L | firmware_v1 | 194 | 548.5 | 746.0 | 0.722 | 32.4 |
| L | offline_v2 (used) | 213 | 208.3 | 723.5 | 0.289 | 36.3 |

## Change through the run (first 20 % vs last 20 %)

| Leg | Metric | slope /10 min | first | last | p |
|---|---|---|---|---|---|
| L | shank_icrel_deg_compl_tau2 | 22.658 | 32.99 | 35.24 | 0.5494 |
| L | pdrop_exc_deg_compl_tau2 | 14.508 | 3.81 | 6.15 | 0.0 |
| L | stance_ms | 47.15 | 203.55 | 212.02 | 0.0268 |
| L | cadence_spm | -22.358 | 168.77 | 165.21 | 0.9712 |

## Orientation filter comparison

| Filter | Metric | mean | SD | stride-to-stride jitter |
|---|---|---|---|---|
| madgwick_b0.033 | shank_ic_deg_L | 17.11 | 17.38 | 6.31 |
| madgwick_b0.033 | shank_icrel_deg_L | 42.11 | 14.34 | 5.67 |
| madgwick_b0.033 | pdrop_deg_L | -8.0 | 17.48 | 3.6 |
| madgwick_b0.1 | shank_ic_deg_L | 33.0 | 13.98 | 5.15 |
| madgwick_b0.1 | shank_icrel_deg_L | 43.01 | 16.5 | 8.53 |
| madgwick_b0.1 | pdrop_deg_L | -5.71 | 7.82 | 2.44 |
| madgwick_b0.01 | shank_ic_deg_L | 12.56 | 32.59 | 11.16 |
| madgwick_b0.01 | shank_icrel_deg_L | 43.14 | 23.98 | 10.96 |
| madgwick_b0.01 | pdrop_deg_L | 2.96 | 41.03 | 5.73 |
| compl_tau0.5 | shank_ic_deg_L | 24.73 | 8.67 | 4.49 |
| compl_tau0.5 | shank_icrel_deg_L | 41.14 | 5.6 | 3.59 |
| compl_tau0.5 | pdrop_deg_L | -2.86 | 4.65 | 2.22 |
| compl_tau2 | shank_ic_deg_L | 26.22 | 10.24 | 4.48 |
| compl_tau2 | shank_icrel_deg_L | 34.76 | 5.09 | 3.33 |
| compl_tau2 | pdrop_deg_L | -1.97 | 5.57 | 2.25 |
| compl_tau5 | shank_ic_deg_L | 22.36 | 11.0 | 4.59 |
| compl_tau5 | shank_icrel_deg_L | 38.68 | 7.65 | 4.18 |
| compl_tau5 | pdrop_deg_L | -2.41 | 8.4 | 2.7 |
