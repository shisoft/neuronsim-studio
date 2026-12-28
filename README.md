# NeuronSim Studio

NeuronSim Studio is a web workspace for exploring reconstructed neurons and running reproducible simulations. It uses the separate NeuronSim project as its simulation engine. The repository contains the browser workspace, the experiment API, and Slurm tooling for AWS ParallelCluster and local development on Genoa.

## Studio workflow

- **Explore** datasets, open individual SWC and skeleton files in 3D, and inspect directed connections and recorded signals.
  The skeleton legend displays and toggles anatomical pre- and postsynaptic endpoints for contacts within the dataset.
- **Experiment** with a dataset revision, channel model, and parameters. Select which cells to simulate, which to stimulate, and which sites to record. Preview the contacts removed by subsetting before launch.
  New experiments include all usable cells. Use **Stimulus neurons** to search the simulation selection by root ID, cell type, or polarity, or choose a soma with **Pick on soma map**.
  Click **Sweep** beside a sweepable setting in **Model and protocol** to enter multiple values in that field. Preview and submit up to 16 combinations using the same dataset, model, and cells. The CPU budget defaults to 16, capped by the host, and are fixed across sweep variants. Enter `native` to include the model’s native compartment counts.
  Morphology-based models accept a target compartment count per cell. The field starts with the rounded average of the selected cells’ native counts, estimated from a sample for large selections. Leaving it untouched or clearing a custom value uses each cell’s native discretization. With a custom target, Studio retains every cable section, uses odd segment counts, and distributes additional pairs by section length. A cell with more sections than the target keeps one compartment per section. Completed runs show the actual total and per-cell range.
- **Runs** shows the scheduler state, progress, logs, results, and cancellation. Duplicating a run creates a new attempt with editable inputs.
  Sweeps group their runs in one place. Retry an unsuccessful combination or open two completed combinations in **Compare**. Each job log includes downloadable input provenance and, once captured, worker runtime versions. Progress shows worker startup, input preparation, cell building, simulation, and recording publication.
  Completed jobs show wall-clock execution time separately from simulated time. Wall time excludes queueing. An approximate value on a historical run comes from its log timestamps.
- **Replay** synchronizes 3D morphology, spike rasters, and recorded voltage traces on one time cursor. Click a spike to jump to its cell and time. **Soma CSV** beside **Soma NPZ** exports the entire saved recording on demand. Each row contains `time_ms` and one membrane potential column (`soma_<cell ID>_mV`) per recorded soma in NPZ order. Selection and zoom do not limit the export. No rerun is required.
  The Soma map colors each recorded cell by voltage and marks spikes from the last simulated millisecond.
- **Compare** aligns saved recordings and shows the settings that differ. Rank cells by connectivity, response latency, spike count, or changes between runs.

Production runs on AWS ParallelCluster in Ohio. The HTTPS frontend also hosts persistent storage. The cluster head runs Studio, and Slurm starts workers on demand. A Rust backend submits jobs to Slurm and serves recorded results to a browser client with a rotatable canvas-based morphology viewer. Each run records its dataset revision, exact cell IDs, model and mechanism versions, stimulus, solver settings, and recording coverage. Reference recipes and their recordings are available in the browser alongside new experiments.

## Deployment

Follow the [AWS deployment guide](docs/AWS.md) to provision a ParallelCluster executor, connect shared storage, publish Studio, and verify worker scale-down.

## Slurm tools

- [Genoa installer](tools/slurm/setup-genoa.sh) configures the single-node partition.
- [Batch script](tools/slurm/neuronsim.sbatch) runs threaded or MPI simulations and publishes completed recordings.
- [Job controls](tools/slurm/jobs.py) submit, inspect, read logs, and cancel a job. They take a separate engine checkout through `--repo` or use a sibling `NeuronSim` checkout.
- [Provisioning, smoke tests, and Web UI contract](docs/SLURM.md) cover deployment and how the backend uses these tools.

## Run the Studio

From the Studio checkout, build the server with stable Rust and Cargo. On Linux, install a C toolchain, SQLite development headers (Ubuntu package `libsqlite3-dev`), `pkg-config`, and `unzip`. Keep NumPy and NEURON in the sibling engine checkout’s Python environment for simulation jobs.

```bash
cargo build --release --locked --target-dir target
./target/release/neuronsim-studio --port 8767
```

The build also produces `target/release/libneuronsim_worker.so` for Linux workers with CPython 3.11 or later. Studio calls this Rust library once to verify the manifest and prepare its dataset selection. Sweep variants share immutable selected tables and keep their own stimulus and probe settings. NEURON continues to own model execution and voltage pointers. Rust samples the exposed buffers and writes the NPZ recordings.

Apply the [Studio I/O hooks](tools/deploy/studio-worker-io.patch) and [cell import hook](tools/deploy/studio-cell-import.patch) to a compatible sibling engine checkout before starting jobs. From the Studio checkout:

```bash
for patch_file in "$PWD"/tools/deploy/{studio-worker-io,studio-cell-import}.patch; do
    if ! git -C ../NeuronSim apply --reverse --check "$patch_file" 2>/dev/null; then
        git -C ../NeuronSim apply --check "$patch_file" && git -C ../NeuronSim apply "$patch_file" || exit 1
    fi
done
../NeuronSim/.venv/bin/python tests/worker_contract.py
```

Run `python3 tests/server_contract.py target/release/neuronsim-studio` to exercise the HTTP API with a temporary dataset, saved recordings and simulated Slurm commands.

Open `http://127.0.0.1:8767`. With the original local checkout layout, Studio discovers the two datasets and four saved references automatically. Local jobs run one at a time. To use Slurm or change file paths, set `NEURONSIM_STUDIO_CONFIG` to a JSON configuration file based on [the example](docs/studio.example.json). Start the server on the Slurm node and reach it through an SSH loopback tunnel.

The browser supports prepared Minnie datasets and cortical archives. Available models and recording options depend on the installed runtime and dataset. It records population soma voltage and spikes. Compatible Minnie runs also support cell skeleton recordings and propagation video. Studio plans [single-node MPI jobs](docs/SLURM.md#studio-mpi-jobs) for compatible Minnie models, with automatic and manual CPU allocation. Set `mpi_enabled` to false if the host lacks MPI. See the [local MPI guide](docs/LOCAL_MPI.md) for prerequisites and verification.

Studio listens on loopback by default. To enable access on a trusted LAN, set `listen_addresses` to `["127.0.0.1", "192.168.10.239"]` and `trusted_clients` to `["192.168.10.0/24"]` in the host configuration. Use the configured IP in the browser URL. Everyone on an allowed subnet can manage datasets and jobs because Studio assumes trusted users.

The downloaded model uses Studio’s morphology entry point with its existing `rerun.py` biophysics profile, compiled mechanisms and `cell_no_field.py`. See the downloaded runtime in the [host configuration example](docs/studio.example.json).

Explore reads Layer 2/3 synapse endpoints from `L23_all.csv`. For a prepared Minnie dataset, install a matching `column/synapses.csv.gz` with one row per contact, exact `pre_pt_root_id` and `post_pt_root_id`, and `pre_pt_position_x` through `post_pt_position_z` in nanometers. The Genoa copy uses endpoints from the Minnie v943 materialization, matched to the column’s existing per-pair contact counts. Studio displays the original endpoint coordinates in the SWC’s micrometer coordinate space.

## Manage datasets and models

The [Python model interface guide](docs/MODEL_INTERFACE.html) covers the worker entry point, native recording helpers, existing adapters and registration of a custom solver.

Open **Catalog** to register prepared datasets and model entries, edit names and notes, and archive or restore revisions. Dataset registration links a folder on the compute host. Use the prepared Minnie layout or a layer archive containing `L23_all.csv` and `SWC_L23/`. The host can set `dataset_roots` to the approved intake directories. Studio defaults to the parent folders of the configured datasets.

Each installed runtime has an `entrypoint` that implements `simulate(run)`. Under `model_runtimes`, use an absolute Python file path for a new model, or use `studio/morphology_model.py` with a separate absolute `profile` path for a Mark-style biophysics profile. Install dependencies, restart Studio, and select the runtime when registering a model revision. Existing launcher configurations remain supported.

Hosts with a pinned rootless Podman worker image can import models from ZIP archives and public GitHub repositories. Studio pins Git revisions at submission and compiles changed mechanisms when a worker starts the run. See the [package format and worker setup](docs/MODEL_INTERFACE.md#import-a-model-from-zip-or-git).

Register a new entry when the dataset revision or runtime changes. Archiving removes an entry from new experiments and keeps saved runs available. The catalog persists as `catalog.json` in the configured Studio state directory.

In **Catalog → Models**, choose **Inspect** to see a revision’s electrical overrides and browse its runtime source. **Create revision** keeps the same runtime and starts from the selected revision’s settings. You can set sodium and potassium reversal potentials and scale passive leak or dendritic Ih conductance. Blank fields inherit the runtime’s defaults. Run manifests and summaries record the selected revision and its overrides.

**Hodgkin–Huxley (H–H)** and **Leaky integrate-and-fire (LIF)** are available for both datasets. These models use the dataset’s directed connections and per-pair contact counts, and save soma voltage and spike times for Replay.

- **H–H** uses NEURON’s `hh` mechanism. New experiments start at 37 °C. Clear the temperature field to use the classical H–H preset of 6.3 °C. The single-compartment preset uses a 20 µm diameter and length. The multicompartment preset uses the dataset’s reconstructed cables with uniform classical channel densities and supports **Target compartments per cell**. H–H revisions can change sodium and potassium reversal potentials and scale the leak conductance. [NEURON HH mechanism](https://nrn.readthedocs.io/en/latest/progref/modelspec/programmatic/mechanisms/mech.html)
- **LIF** uses NEURON to integrate a passive membrane and `Exp2Syn` conductances on one thread. Studio applies threshold detection, voltage reset, and the refractory period at fixed-step boundaries. Its editable defaults are −65 mV rest and reset, −50 mV threshold, 0.2 nF capacitance, 0.01 µS leak, and a 2 ms refractory period. [Leaky integrate-and-fire formulation](https://neuronaldynamics.epfl.ch/online/Ch1.S3.html) · [NEURON mechanisms](https://www.neuronsimulator.org/en/latest/progref/modelspec/programmatic/mechanisms/mech.html)

Model and runtime inspectors share the same source viewer. On Slurm they show submission, the batch script, the Studio worker, and the configured model entry point. The source picker also includes supporting files.

**Catalog → Runtimes** lists each host installation, its Python environment, entrypoint, compiled library, and source files. Source inspection is read-only. Install new channel code through the host configuration and build the mechanism library before registering a model that uses it.

To publish committed application changes to the existing AWS Studio, use [the release script](tools/deploy/release.sh) and its [usage and rollback instructions](docs/SLURM.md#publish-updates-to-the-running-studio).
