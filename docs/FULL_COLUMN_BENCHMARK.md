# Full-column MPI benchmark

Tested Studio commit `9bd0090` locally on an AMD Ryzen 9 9950X3D2 with 16 physical cores and 32 logical CPUs. The worker requested 16 solver CPUs in every case. The results below are individual elapsed times from separate, sequential processes. They are not AWS performance estimates.

## Workload

The complete MICrONS Minnie65 v1926 column included 1,571 cells (1,357 core and 214 expanded), 153,281 directed pairs and 311,216 anatomical contacts. Here 1926 is the materialization version. Mark’s downloaded regional model created 1,208,096 compartments with its default grid.

Each simulation ran for 5 ms at a fixed 0.025 ms timestep. Studio recorded soma voltage for every neuron and 1,725 segment traces for neuron `864691136580085012` at 0.1 ms intervals. The contact conductance was 0.001 µS. For the current runs the target was the excitatory 4P cell with the most outgoing contacts (293). A 2 nA pulse started at 1 ms and lasted 3 ms. The field runs instead applied [60, −80, 0] V/m for the same interval. This high-amplitude field was chosen for software testing.

## Local results

| Stimulus | Ranks × threads | Construction (s) | Initialization (s) | Solve (s) | Wall (s) | RSS (GiB) |
|---|---:|---:|---:|---:|---:|---:|
| Current | 1 × 16 | 48.07 | 23.49 | 15.23 | 98.18 | 7.46 |
| Current | 4 × 4 | 33.24 | 5.86 | 13.56 | 55.81 | 7.61 |
| Current | 8 × 2 | 16.50 | 3.27 | 13.80 | 35.60 | 7.95 |
| Current | 16 × 1 | 12.54 | 3.15 | 13.67 | 31.05 | 8.64 |
| Field | 16 × 1 | 14.25 | 4.59 | 100.35 | 121.09 | 11.72 |
| Field + video | 16 × 1 | 11.65 | 3.84 | 99.89 | 120.17 | 11.77 |

Wall time includes process startup, preparation, recording, aggregation, optional encoding and shutdown. Each phase time is the maximum reported by any rank. The sum of phases can differ from wall time. RSS is the sum of the ranks’ post-solve resident memory snapshots. Shared pages can be counted more than once and the snapshots do not measure peak memory or rendering.

All four current runs matched exactly on soma voltage, the recorded cell's branch voltages, IDs, time axes and the single spike. The field runs matched exactly with and without video on recorded soma and branch voltages, time axes and all 879 spike events. The video contains 51 frames at 24 fps.

The fastest measured current run used 16 ranks with one solver thread each. It used 68% less wall time than the single-process run for this short workload, mainly through shorter construction and initialization. The solve times were much closer. There was one trial per layout, with no cache control or CPU pinning. The video trial happened to finish slightly sooner than the field-only trial. The construction times differed enough to mask rendering overhead, so these runs do not establish the cost of encoding. Repeat on the intended EC2 hardware with a longer protocol before changing the automatic layout.

## Reproduce

Follow [the local MPI prerequisites](LOCAL_MPI.md), install ffprobe and build the release workspace. From the Studio root, point the following command at the v1926 column, Mark’s installed profile and a new output directory.

```sh
"$STUDIO_PYTHON" tests/full_column_benchmark.py \
  /path/to/NeuronSim /path/to/minnie65-v1926-column /path/to/rerun.py /tmp/new-column-trials
```

The script launches all six trials in sequence and compares recordings. Use `--verify-only` with existing results to repeat the checks. The video test decodes all 51 frames and checks frame times and compartment coverage. This test uses the local MPI launcher. A real Slurm allocation is still required to verify the target site's MPI plugin and CPU placement.
