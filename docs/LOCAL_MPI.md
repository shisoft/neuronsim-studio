# Local MPI worker

Run from the Studio checkout with an existing resolved Minnie job manifest and a new output directory. Use an MPI-enabled NEURON installation with mpi4py and mpiexec linked to the same MPI family. The installed NeuronSim engine must support global_gids and global_contact_offset. Keep the model profile, mechanism libraries and dataset at the paths recorded in the manifest.

```sh
cargo build --release --locked -p neuronsim-worker
export STUDIO_PYTHON=/absolute/path/to/NeuronSim/.venv/bin/python
target/release/neuronsim-worker /path/to/manifest.json --output /tmp/new-attempt
```

Set NEURONSIM_WORKER_LIBRARY to the absolute path to libneuronsim_worker.so if using a custom Cargo target directory. Some NEURON installations require MPI_LIB_NRN_PATH to point to the matching libmpi shared library.

## Execution settings

The optional top-level `execution` object controls the local launcher. With `{"mode":"auto","total_cpus":16}`, Mark's, published ModelDB and multicompartment H-H on Minnie use four ranks with four NEURON threads each. Extracellular stimulation uses 16 ranks with one thread each. The worker caps the budget at the number of selected cells. Without an explicit budget it uses the experiment thread setting, or 16 for MPI field runs because legacy field manifests force one solver thread.

For an explicit layout use `{"mode":"manual","nodes":1,"ranks":2,"threads_per_rank":4,"total_cpus":8}`. Each thread needs at least one cell. Single-cell and LIF runs use one CPU. Video, point models, imported runtimes and archive datasets retain single-process execution. The existing Studio server and Slurm job command do not invoke this launcher.

## Output and ownership

Rust writes execution.json, prepares inputs once and partitions whole cells by estimated morphology size and incoming contacts. Sorted root IDs determine spike GIDs. Each postsynaptic owner receives the edge, the source metadata and the original contact offset for reproducible placement. The worker replaces itself with mpiexec for distributed runs. Python initializes NEURON on each rank and calls the existing profile, solver and recording hooks.

ModelRun.local_ids contains owned IDs. ModelRun.parallel is None for ordinary runs. Distributed adapters use its pc, rank, ranks, gids, owners and inputs fields. All ranks advance the same protocol. An exception aborts the communicator.

Distributed output stays in `ranks/rankNNNN/long_protocol/`. Spike counts and memory statistics printed by the engine on rank zero describe that rank alone. Only consume shards after a successful exit. Merged replay artifacts and distributed video are outside this stage.

## Local comparison

```sh
"$STUDIO_PYTHON" tests/mpi_contract.py /path/to/NeuronSim /path/to/minnie/data /path/to/rerun.py
```

The test uses a connected subset of the v661/v943 column and compares serial, two-rank and four-rank recordings for both stimuli and all three profiles. It checks ownership, native thread loads, exact modeled sites and spike events, soma traces and a branch recording. It uses temporary output directories.
