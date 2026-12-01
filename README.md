# PubSub timing analysis

## Run everything (Windows, VS Code terminal)

Put `TSN_HeuristicScheduler.exe` and `AVB_analysis.exe` in this folder, then:

```
python -m pip install pyyaml numpy scipy
python run_all.py example_system.yaml --system ex1 --exp-id 1
```

Steps: 1 publisher RTA (ST WGs first) → 2 network generator → 3 mapping → 4 `TSN_HeuristicScheduler.exe Experiment1\ STHS_input.txt 4` → 5 AVB input generator → 6 `AVB_analysis.exe Experiment1\` → 7 subscriber RTA with the network results → 8 end-to-end. Everything ends up in `Experiment1/`, the final numbers in `Experiment1/results.json`. At the end, the utilization of every directed link is printed and saved to `link_utilization.csv` (per link, split ST / AVB_A / AVB_B / BE; without step 5, AVB messages are counted as `AVB`) and `link_utilization_messages.csv` (per link and message): sum of length / period over the messages on the link, divided by the bandwidth. `python link_report.py example_system.yaml --system ex1` gives the same report without running the tools.

Options: `--num-queues` (default 4), `--with-be`, `--tools-dir` (exes elsewhere), `--work-dir`, `--folder-arg` (default `Experiment{id}\`), `--reuse-network-results` (skip the exes, reuse their outputs), `--instances`. On macOS/Linux the exes are started through `wine`.

Reading the network outputs: AVB `final_new_results.txt` (block ID; priority 2 = A, 3 = B; deadline ps; WCRT ps) → R^max per WG via `AVB_Input_map.csv`. ST `Schedule.txt` (message; link; queue; gate open ns; gate close ns) → per instance k: arrival a_k = last-link close − kT, start s_k = first-link open − kT; A_max, J = A_max − A_min. ST end-to-end = A_max + R^s (= R^p + R^max + R^s with R^max = A_max − R^p), valid only if R^p ≤ min s_k (else net status `st_not_ready`).

Python 3.10+, needs `pyyaml`, `numpy`, `scipy` and `matplotlib` (and `pytest` for the tests): `python -m pip install -r requirements.txt`.

| File | Content |
|---|---|
| `system.py` | Loads one YAML/JSON file holding a list of systems A = ⟨X, Y, N⟩: publishers, subscribers, network topology and messages |
| `publisher_rta.py` | Publisher analysis (non-preemptive fixed priority); also runs on its own |
| `subscriber_rta.py` | Subscriber analysis (priority queue, non-preemptive) with jitter, and the end-to-end delay |
| `analyse.py` | Runs everything: publishers, network messages, subscribers, end-to-end |
| `uadp.py` | NetworkMessage and Ethernet frame size (Part 14 Annex A.2.1, UADP-Periodic-Fixed) |
| `topology.py` | Architecture and route enumeration, ported from `Network_generator.m` |
| `network_generator.py` | Writes `Messages.mat`, `Routes.mat`, `Architecture.mat` for the network tool, from the YAML |
| `mapping_tool.py` | Port of `Mapping_tool.m`: splits the messages into TT/AVB/BE and writes `STHS_input.txt` |
| `network_results.py` | Reads `Schedule.txt` and `final_new_results.txt` back into R^max, ST arrival times and jitter per WG |
| `run_all.py` | Runs steps 1–8 in order, including the two exes |
| `generate_system.py`, `scenario.yaml` | Generate a system YAML from a scenario (counts, ranges, shares, WCET model) |
| `run_sweep.py`, `plot_sweep.py`, `sweeps/` | Parameter sweeps (scenarios 2 and 5) and their plots |
| `case_study.yaml`, `plot_case_study.py` | Case study (scenario 1) and its plots |
| `validate.py`, `sim_core.py`, `sim_tsn.py`, `plot_validation.py` | Safety and tightness: simulate the analysed system and check every instance against the bounds |
| `publisher_jitter_example.yaml` | Counterexample: publisher output jitter exceeds the subscriber bound |
| `link_report.py` | Utilization per link: messages, lengths and periods on each link |
| `avb_input_generator.py` | Port of `AVB_analysis_input_generator.m`: writes `AVB_Input.txt` from the schedule and the AVB/BE messages |
| `example_system.yaml` | `ex1` (placeholder WCETs, ring topology), `davis` (publisher only), `jitter_demo` (hand-checkable) |
| `test_*.py` | Hand-calculated cases, loader checks, simulator cross-checks, MAT round trip |

```
python analyse.py example_system.yaml                                   # all systems
python analyse.py example_system.yaml --system jitter_demo --instances
python analyse.py example_system.yaml --json results.json
python network_generator.py example_system.yaml --system ex1 --exp-id 1 [--out DIR] [--map]
python mapping_tool.py --exp-id 1 [--dir DIR]                           # or --map above
#   ... run TSN_HeuristicScheduler.exe on STHS_input.txt -> Schedule.txt ...
python avb_input_generator.py --exp-id 1 [--dir DIR] [--with-be]
python publisher_rta.py example_system.yaml                             # publishers only
python -m pytest -q
```

## Evaluation (scenarios 1, 2 and 5)

**Scenario 1, case study.** `case_study.yaml` is a robot cell (3 publishers, 2 subscribers, 2 switches, 7 WGs of which 2 ST, best-effort traffic from a maintenance PC). WCETs come from the midpoints of the scenario.yaml ranges.

```
python run_all.py case_study.yaml --system case_study --exp-id 1 --with-be
python plot_case_study.py Experiment1
```

Writes `case_study_table.csv`, `case_study_breakdown.png` (R per WG split into publisher / network / jitter / subscriber) and `case_study_links.png` (link utilization by class) into `Experiment1`.

**Scenario 2, sweeps** and **scenario 5, WCET sensitivity.** A sweep file in `sweeps/` varies one scenario parameter over a list of values, with the same seeds for every value:

```
python run_sweep.py sweeps/hops.yaml            # runs every value x seed through all 8 steps
python plot_sweep.py sweep_runs/hops            # e2e_boxplot.png, breakdown.png, schedulable.png, summary.csv
```

Sweep files: `wgs_per_publisher`, `fan_in`, `message_size`, `hops`, `st_share`, `best_effort` (run with `--with-be`), `wcet_scale` (scenario 5). Each run's files stay in `sweep_runs/<name>/Experiment<ID>/`, its printed output in `logs/`, and all numbers in `results_wg.csv` (per WG) and `results_runs.csv` (per run). `--seeds 1 5` overrides the seeds, `--resume` skips finished runs, `--collect-only` rebuilds the CSV files.

The end-to-end delay is split as R = R^p + (R^max − J') + J' + R^s: publisher, network up to the earliest arrival, network jitter, subscriber (R^s, which itself contains J').

## Safety and tightness: simulation against the analysis

`validate.py` simulates a system that `run_all.py` has analysed and checks every instance
against the bounds. Per instance it records r (release), f (hand-over to the NIC),
a (arrival) and fs (subscriber chain done):

| Part | Observed | Bound |
|---|---|---|
| publisher | f − r | R^p |
| network | AVB: a − f (also ≥ R^min); ST: a − r | R^max; A_max |
| subscriber | fs − ν, ν = r + R^p + R^min (AVB) or r + A_min (ST): the nominal arrival R^s is measured from | R^s |
| end-to-end | fs − r | R |

```
python run_all.py generated.yaml --system gen --exp-id 6          # as before
python validate.py generated.yaml --exp-id 6                      # Levels A and B, four modes
python plot_validation.py Experiment6

python run_sweep.py sweeps/validation.yaml                        # many systems
python validate.py --sweep sweep_runs/validation
python plot_validation.py sweep_runs/validation

python validate.py example_system.yaml --system jitter_demo       # YAML R_max only: Level A
python validate.py publisher_jitter_example.yaml                  # the counterexample
```

**Modes** (`--modes`): `random-arbitrary` (random phase per WG, execution times in
[bcet × WCET, WCET], random network delays; `--runs` × `--hyperperiods`) and `random-part14`
(Part 14 6.3.1.1.1: cycles start at multiples of the PublishingInterval of the node's clock,
one random clock offset per node, 0 for nodes with ST) give the distributions.
`adv-arbitrary` and `adv-part14` build, per WG, release patterns that aim at its bounds
(WCETs): the publisher critical instant with blocking 1 ps before (`pub`), the frames of
every interfering WG arriving together with the WG's frame and bunching after it (`sub`),
and that plus each other publisher's interfering stream leaving at its own critical
instant, so its frames bunch by the publisher's output jitter too (`jit`).

**Levels** (`--levels`): **A** replaces the network by the analysis' delay box
[R^min, R^max] (ST: the schedule's gate times), so it checks the publisher and subscriber
analyses and their composition. **B** simulates the network (`sim_tsn.py`): gates from
`Schedule.txt` and `AVB_Input.txt` (ST windows, guard band), credit-based shapers for
classes A and B (credit frozen while the gate is closed), strict priority, store and
forward; best effort as in the AVB analysis input (`--be`). Level B checks the network
tools' R^max too. Its idleSlope (`--idle-slope srp | load | A=x,B=y`, default SRP with
class measurement intervals 125/250 us) must be the one AVB_analysis.exe assumes; otherwise
the two describe different networks. Adversarial runs in Level B use the Level A release
patterns plus `--search` random variants of the other publishers' phases.

**Outputs** in the experiment folder: `validation.csv` (per level, mode and WG: bounds,
largest observed values, observed/bound, violations, the arrival spread max(a−r) − min(a−r)
next to J', random-mode quantiles), `validation_violations.csv` (r, f, a, fs of the
instances above a bound, to reproduce them), `validation.json`. `plot_validation.py`
writes `validation_scatter_<L>.png` (observed vs bound, four panels), `validation_ratio_<L>.png`
(share of WGs vs observed/bound), `validation_e2e_<L>.png` (one experiment: per-WG
distribution, adversarial maxima and bound) and `validation_summary.csv`.

A simulation can only show violations; it cannot prove a bound. An adversarial value equal
to the bound shows that the bound is reached for that WG (no safe analysis can be lower).

## Sensitivity experiments (analysis only)

**P1, size of one WG → its publisher.** One publisher; the WG under analysis grows one
variable at a time until its NM reaches the MTU, every other WG stays constant
(`experiments/p1.yaml`: WCET model with fixed values, priorities in list order).

```
python p1_publisher_size.py experiments/p1.yaml        # -> results/p1/
```

Writes `p1_results.csv` (per size and WG: W, B, I = R − B − W, R, R/T, status),
`p1_lines.pdf` (R of every WG and W of the target vs the NM size of the target)
and `p1_bars.pdf` (R of every WG at the smallest and largest size). No network, no exes.

Size budget: `python p1_publisher_size.py experiments/p1_budget.yaml` runs the same publisher
with `budget: true` (`wcet_scale` multiplies every WCET, 1 = as p1.yaml). The line chart gets
an R/T panel, the first deadline miss of each WG is marked, and `p1_budget.csv` gives per WG
the first NM size with R > T and the size budget: the largest NM with every WG schedulable.

**P2, priority position of one WG → publisher, network, subscriber.** One publisher with five
WGs and one subscriber that receives all of them (`experiments/p2.yaml`, line of two switches).
The WG under analysis takes every priority position; all sizes stay fixed. Each position is one
full `run_all.py` run with the exes.

```
python p2_priority.py experiments/p2.yaml               # -> results/p2/
python p2_priority.py experiments/p2.yaml --plot-only   # redraw from p2_results.csv
```

Writes `p2_results.csv` (per position and WG: R^p, R^N = network R^max, R^min, J', R^s, R) and
`p2_lines.png` (three panels: R^p, R^N, R^s against the position). Options as run_all.py:
`--tools-dir`, `--runner`, `--num-queues`, `--folder-arg`; `--resume` skips finished positions.

**Where to spend CPU speed (publisher vs subscriber).** The P2 system with a fixed priority
order (`experiments/cpu_scale.yaml`). Every WCET of one side is multiplied by k (¼ … 16), the
other side stays at k = 1; then the other way round, and both together. The exes run once
(the network inputs do not depend on the WCETs) and their results are reused for every k.

```
python cpu_scale.py experiments/cpu_scale.yaml          # -> results/cpu_scale/
python cpu_scale.py experiments/cpu_scale.yaml --plot-only
```

Writes `cpu_scale_results.csv` (per side, k and WG: R^p, R^N, J', R^s, R, statuses),
`cpu_scale_critical.csv` (per side: the critical scaling factor, i.e. the largest k with
R^p ≤ T and R^s ≤ T for every WG, and the WG/check that limits it), `cpu_scale_lines.png`
(end-to-end R against k, publisher scaled | subscriber scaled) and `cpu_scale_bars.png`.

**CPU-speed study over many systems (automated).** `experiments/cpu_study.yaml` gives a grid
(default: WGs per publisher 1–8 × publishers:subscribers 4:1 … 1:4) and seeds. For every cell
and seed one command generates the system, runs `run_all.py` (exes once), and computes the
critical scaling factor of the publisher, the subscriber and both, plus dR/dk at k = 1.

```
python cpu_study.py experiments/cpu_study.yaml            # -> results/cpu_study/
python cpu_study.py experiments/cpu_study.yaml --seeds 1 3 # fewer seeds
python cpu_study.py experiments/cpu_study.yaml --resume    # reuse finished runs
python cpu_study.py experiments/cpu_study.yaml --plot-only
```

Writes `cpu_study_runs.csv` (one row per system: grid values, sizes, k_pub, k_sub, k_both,
what limits each, dR/dk), `cpu_study_heatmap.png` (median k_sub/k_pub per cell),
`cpu_study_scatter.png` (k_pub vs k_sub per system) and `cpu_study_boxplots.png`.
Any scenario parameter can be a grid axis (dotted path; a mapping sets several keys).

**Comparison with Denzler et al.** One publisher, one subscriber, one WG, point-to-point at
100 Mbit/s, no contention (`experiments/denzler.yaml`): (1) one Int32, no VLAN tag, bounds and maxima of "Static Timing
Analysis of OPC UA PubSub" (2021); (2) 1–4 UInt32, VLAN tag, bounds and medians of "Timing
Analysis of TSN-Enabled OPC UA PubSub" (2022). Only the configuration comes from the papers;
W and W' come from the WCET model of `scenario.yaml` (`wcet_model`) at the midpoints, with the
lower and upper ends of the ranges as whisker. Each case is one `run_all.py` run.

```
python denzler.py experiments/denzler.yaml               # -> results/denzler/
python denzler.py experiments/denzler.yaml --plot-only
```

Writes `denzler_results.csv` and `denzler.pdf` (one Int32; the 2022 sizes are only in the CSV): their upper
bound, our bound and their measurement, each split into publisher, network and subscriber.

**Scaling studies.** One fixed topology (3 switches in a line; publishers 1-3 on switch -1,
4-6 on switch -2, publisher 7 and subscribers 8, 9 on switch -3), all WGs AVB, 100 seeds.
`experiments/scaling_data.yaml`: every seed draws a system (WGs per publisher, periods, types,
WCETs from `scenario.yaml`), then every WG gets one more variable per step until the MTU.
`experiments/scaling_count.yaml`: transactions with the same data (8 Float) are added one at a
time, round robin over the publishers and in turn over the two subscribers. Per step: the
utilization of every node, R^p, and (exes, until the first deadline miss) R^N, J', R^s and R of
every transaction. Limits per seed: publisher utilization >= 1, subscriber utilization >= 1,
first deadline miss (R^p, AVB, J', R^s or end-to-end R > T).
`scaling_count.yaml` sets `subscriber_policies: [priority, fifo]`: every step is analysed with a
priority-based and a FIFO-based subscriber queue on the same network results (columns with the
suffix `_fifo`; the deadline limit once per policy; the plots show both). FIFO:
omega' = sum over n != m of (floor((T'_m + J'_n) / T'_n) + 1) W'_n + floor((T'_m + J'_m) / T'_m) W'_m,
R^s = omega' + J'_m + W'_m (`subscriber_rta.analyse_transaction_fifo`).

```
python scaling_study.py experiments/scaling_data.yaml --jobs 4      # -> results/scaling_data/
python scaling_study.py experiments/scaling_count.yaml --jobs 4
python scaling_study.py experiments/scaling_count.yaml --resume     # continue after a stop
python scaling_study.py experiments/scaling_count.yaml --plot-only
```

Writes `<name>_limits.csv` (per seed), `_steps.csv` (per step), `_wgs.csv` (per transaction),
`_nodes.csv` (per node), and `_survival.pdf` (success rate: share of the systems that pass each
check), `_utilization.pdf` (utilization in % of the busiest publisher and subscriber),
`_response.pdf` (R^p, R^N and R^s averaged over the transactions of each system) and `_e2e.pdf`
(end-to-end R); median over the systems and 25-75 %, dashed lines with one point per step.
Data mode also writes `_limits.pdf` and `_size.pdf`.

## Generating a system

Instead of writing the YAML by hand, describe it in a scenario (`scenario.yaml`) and generate it:

```
python generate_system.py scenario.yaml --out generated.yaml [--seed N]
python run_all.py generated.yaml --system gen --exp-id 1
```

The scenario gives the topology (links and which end nodes are publishers, subscribers and best-effort sources: the same for every seed; or a generated line of switches, 1 = star, with its own `topology.seed`) and counts and ranges: WGs per publisher, periods, variables and DSMs per WG, data types, ST and AVB A shares (placeholders), best-effort flows and network settings. WCET = base + slope × size, with base and slope drawn per task from ranges (calibrated to the 80 MHz T-CREST/Patmos measurements of Denzler et al.: publisher ×16 and subscriber ×50 of the earlier 1–2 GHz estimates; one Int32 at the midpoints gives W = 133.7 µs, W' = 425.3 µs; periods 5–100 ms); ψ (collection) and ψ' (dispatch) have one value per data type for the whole system, or are given per type with `per_type`. Priorities are global: every ST WG above every AVB WG, then shorter period first; rho = rank. A draw is kept only if it passes the loader's checks (MTU, link load) and every publisher and subscriber has ΣW/T below `limits.max_cpu_utilization`; otherwise the next draw is tried. Same scenario + seed = same system.

## Conventions

- Times in µs. Decimals are allowed and read exactly (0.1 + 0.2 = 0.3), so floor/ceil in the analysis stays exact. Sizes in bytes, bandwidth in bytes/µs.
- Larger ρ = higher priority. Equal ρ is broken by the smaller WriterGroupId, which must be unique in the whole system.
- A subscriber transaction inherits T' and ρ' from the publisher WG it receives (`writer_group_id`). With unicast, each WG is received by at most one subscriber transaction.
- Each publisher and subscriber has a `node`: its end-node number in `network.links`. A node hosts one publisher or one subscriber (A1).
- v and Δ are the lengths of the `psi` and `phi` lists; `types` gives the data type of each variable (same order as `psi`).

## Network

- `links`, `full_duplex`, `bandwidth`, `max_link_load` as in the original generator (end nodes positive, switches negative); `epsilon` is the switching-fabric delay per switch.
- Per message: `hard_real_time` (true = ST, false = AVB; the AVB class A/B is not in the YAML, it is assigned in step 5), `R_max` (parameter from the network analysis), optional `path` (node list). Without `path`, the shortest route is used (first on ties).
- h = links on the path; C_N = length / bandwidth; AVB: R_min = h·C_N + (h−1)·ε, J' = R_max − R_min; ST: J' = 0.
- `best_effort`: background flows that are not PubSub (`name`, `source`, `destination` end nodes, `length` in bytes, `period` or `min_inter_arr_time`, optional `path`). They go into `Messages.mat` with deadline 0 and count in the link load, but not in the timing analysis.
- Each directed link may appear only once (the mapping tool looks links up by their row in `architecture`).
- Errors (nothing is adjusted or dropped): link load above `max_link_load`, IP packet above the 1500-byte MTU, R_max < R_min, J' > T, no route.

### NM and frame size (`uadp.py`)

- NetworkMessage header: 13 + PublisherId (2 for UInt16, 8 for UInt64) bytes; no PayloadHeader, security, timestamp.
- DataSetMessage header: 5 bytes (DataSetFlags1, SequenceNumber, Status).
- Fields, RawData: Boolean/SByte/Byte 1, (U)Int16 2, (U)Int32/Float/StatusCode 4, (U)Int64/Double/DateTime 8, Guid 16, String(n)/ByteString(n) 4 + n, arrays Type[n] 4 + n·size.
- Frame: IPv4 20 + UDP 8 + NM, Ethernet 14 + 802.1Q 4 (`vlan_tag`) + FCS 4, at least 64; `length` adds preamble/SFD 8 and IFG 12 when `preamble_ifg` is true.

### Generator output (`Experiment<ID>/`)

- `Messages.mat`: 1×N struct `message`, one per received WG, ordered by WriterGroupId. period = deadline = T, offset = jitters = min_inter_arr_time = 0, length from the frame size, hard_real_time from the YAML, source/destination nodes, path = index into route{destination, source}.
- `Routes.mat`, `Architecture.mat`: same content as the MATLAB generator (verified in Octave on 41 topologies).
- `message_map.csv`: message index i ↔ class and WriterGroupId (or best-effort name), to read the network tool's results back.

### Mapping output (same folder)

- Classification: `hard_real_time` true → TT, deadline 0 → BE, otherwise AVB. (The original used jitter_reception ≠ 0 for TT, which the generator now always sets to 0.)
- `TT_Messages.mat`, `AVB_Messages.mat`, `BE_Messages.mat`: struct arrays, or the scalar 0 when a class is empty.
- `STHS_input.txt`: one block per TT message (length, period, deadline, linkNbr, link rows, initOffset); values must be whole µs.
- Without any ST message, the original's placeholder TT message is added, with a warning.
- Verified against `Mapping_tool.m` in Octave: identical STHS file and MAT contents (values, classes, field order).

### AVB analysis input (same folder)

- ST: one block per TT message, link and schedule instance, from `Schedule.txt` (columns: message index 0-based, link row, -, start ns, end ns); period = P·n where n = ceil(largest end on the link / 1000 / P); offset = start / 1000.
- AVB: priority `ClassA`/`ClassB` assigned here with the original rule: odd positions A, even positions B (function `avb_priorities`). The class used is recorded in `AVB_Input_map.csv` and, after step 7, shown in the tables (before that: `AVB`).
- BE: only with `--with-be` (priority NRT); the original had this block commented out.
- Verified against `AVB_analysis_input_generator.m` in Octave: byte-identical `AVB_Input.txt`, also with the BE block enabled; with the real tool outputs, identical to the `AVB_Input.txt` the AVB analysis used.

## Output

- Status per WG / transaction: `ok` (R ≤ T), `deadline_miss` (R > T), `overload` (utilization of hp ∪ {self} ≥ 1).
- End-to-end: R = R^p + R^max + R^s. J' is not subtracted: R^s is measured from the earliest arrival and already contains J', so the jitter appears in both R^max and R^s (a safe, more pessimistic bound).
- Instance numbering: publisher q is 0-based (q = 0..Q−1); subscriber q is 1-based (q = 1..q_max).
- Exit code is 0 only if every publisher WG and subscriber transaction is `ok`.

## Packing study (publisher only)

`python packing_study.py experiments/packing.yaml [--out results/packing] [--plot-only]`

One publisher, the same variables packed into WriterGroups in three ways. Per seed, a stream of
variables gets required periods drawn from `periods` (default 2, 5, 10, 20 ms), and the
publisher's WCET costs are drawn once from the scenario's `wcet.publisher` ranges (the same for
every packing). For every N in `variables`, the first N variables are packed as `one` (one WG at
the shortest required period), `per_period` (one WG per required period) or `per_variable` (one WG
per variable); one DSM per WG, priorities rate monotonic. Only the publisher analysis runs.
Outputs: `packing_results.csv` (per seed, N and packing: utilization, largest R^p and R^p/T,
R^p of the shortest-period WG, schedulable), `packing_schedulability.pdf` (share of seeds with
every R^p <= T, against N) and `packing_worst_R.pdf` (largest R^p over seeds and WGs, against N;
a line ends where a seed is overloaded).
