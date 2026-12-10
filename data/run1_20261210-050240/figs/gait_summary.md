# Gait summary: 20261210-050240

Run window 259.0 s, median stride 0.723 s. Strides by activity: {'L': {'run': 155, 'walk': 58}}. Table = running strides only.

Sample gaps (flash-erase stalls) interpolated: hub 108 gaps, 0.41 % missing, median 31.5 ms; shinL 552 gaps, 5.47 % missing, median 36.0 ms

| Metric | Left mean ± SD (n) | Right mean ± SD (n) | SI % (R−L) |
|---|---|---|---|
| Stride (ms) | 709.94 ± 51.66 (155) | – | – |
| Stance (ms) | 200.3 ± 33.69 (155) | – | – |
| Swing (ms) | 509.65 ± 27.86 (155) | – | – |
| Cadence (spm) | 170.23 ± 16.92 (155) | – | – |
| Duty factor | 0.28 ± 0.04 (155) | – | – |
| Shank angle at IC (°) | 24.2 ± 16.02 (155) | – | – |
| Shank angle IC minus mid-stance (°) | 33.88 ± 7.39 (155) | – | – |
| Pelvic drop vs run-median posture (°) | -1.97 ± 5.57 (151) | – | – |
| Pelvic drop excursion (°) | 4.81 ± 1.52 (151) | – | – |
| IMU − FSR contact (ms) | 35.53 ± 9.04 (150) | – | – |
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
| L | shank_icrel_deg_compl_tau2 | 52.678 | 28.28 | 35.24 | 0.0538 |
| L | pdrop_exc_deg_compl_tau2 | 14.508 | 3.81 | 6.15 | 0.0 |
| L | stance_ms | 221.925 | 180.15 | 212.02 | 0.0088 |
| L | cadence_spm | -106.136 | 179.28 | 165.21 | 0.6024 |

## Orientation filter comparison

| Filter | Metric | mean | SD | stride-to-stride jitter |
|---|---|---|---|---|
| madgwick_b0.033 | shank_ic_deg_L | 15.27 | 20.58 | 6.91 |
| madgwick_b0.033 | shank_icrel_deg_L | 41.04 | 15.62 | 5.75 |
| madgwick_b0.033 | pdrop_deg_L | -8.0 | 17.48 | 3.6 |
| madgwick_b0.1 | shank_ic_deg_L | 30.82 | 19.27 | 5.87 |
| madgwick_b0.1 | shank_icrel_deg_L | 41.92 | 17.62 | 8.51 |
| madgwick_b0.1 | pdrop_deg_L | -5.71 | 7.82 | 2.44 |
| madgwick_b0.01 | shank_ic_deg_L | 10.72 | 34.2 | 11.9 |
| madgwick_b0.01 | shank_icrel_deg_L | 42.04 | 24.62 | 10.91 |
| madgwick_b0.01 | pdrop_deg_L | 2.96 | 41.03 | 5.73 |
| compl_tau0.5 | shank_ic_deg_L | 22.82 | 14.58 | 5.37 |
| compl_tau0.5 | shank_icrel_deg_L | 40.11 | 8.43 | 3.65 |
| compl_tau0.5 | pdrop_deg_L | -2.86 | 4.65 | 2.22 |
| compl_tau2 | shank_ic_deg_L | 24.2 | 16.02 | 5.3 |
| compl_tau2 | shank_icrel_deg_L | 33.88 | 7.39 | 3.5 |
| compl_tau2 | pdrop_deg_L | -1.97 | 5.57 | 2.25 |
| compl_tau5 | shank_ic_deg_L | 20.4 | 16.28 | 5.4 |
| compl_tau5 | shank_icrel_deg_L | 37.7 | 9.68 | 4.31 |
| compl_tau5 | pdrop_deg_L | -2.41 | 8.4 | 2.7 |
