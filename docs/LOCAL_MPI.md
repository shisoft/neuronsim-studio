# Local MPI worker

Run from the Studio checkout with an existing resolved Minnie job manifest and a new output directory. Use an MPI-enabled NEURON installation with mpi4py and mpiexec linked to the same MPI family. The installed NeuronSim engine must support global_gids and global_contact_offset. Keep the model profile, mechanism libraries and dataset at the paths recorded in the manifest.

```sh
cargo build --workspace --release --locked
export STUDIO_PYTHON=/absolute/path/to/NeuronSim/.venv/bin/python
target/release/neuronsim-worker /path/to/manifest.json --output /tmp/new-attempt
```

Set NEURONSIM_WORKER_LIBRARY to the absolute path to libneuronsim_worker.so if using a custom Cargo target directory. Some NEURON installations require MPI_LIB_NRN_PATH to point to the matching libmpi shared library.

## Execution settings

The optional top-level `execution` object controls the local launcher. With `{"mode":"auto","total_cpus":16}`, Mark's, published ModelDB and multicompartment H-H on Minnie use 16 single-threaded ranks for full populations and extracellular stimulation. For current injection on a subset they use four ranks with four NEURON threads each. Studio sets `experiment.full_population` from the selected IDs. For standalone manifests, set it to `true` when simulating all cells. The worker caps the budget at the number of selected cells. Without an explicit budget it uses the experiment thread setting, or 16 for MPI field runs because legacy field manifests force one solver thread.

For an explicit layout use `{"mode":"manual","nodes":1,"ranks":2,"threads_per_rank":4,"total_cpus":8}`. Each thread needs at least one cell. Single-cell and LIF runs use one CPU. Point models, imported runtimes and archive datasets retain single-process execution. Studio uses this Rust launcher for multi-rank experiments. Single-process jobs keep their existing Python entry point. See [Slurm execution](SLURM.md#studio-mpi-jobs) for scheduler configuration.

## Output and ownership

Rust writes execution.json, prepares inputs once and partitions whole cells by estimated morphology size and incoming contacts. Sorted root IDs determine spike GIDs. Each postsynaptic owner receives the edge, the source metadata and the original contact offset for reproducible placement. The Rust worker launches mpiexec locally or one srun step inside Slurm, then waits for all ranks. Python initializes NEURON on each rank and calls the existing profile, solver and recording hooks.

ModelRun.local_ids contains owned IDs. ModelRun.parallel is None for ordinary runs. Distributed adapters use its pc, rank, ranks, gids, owners and inputs fields. All ranks advance the same protocol. An exception aborts the communicator.

After all ranks succeed, Rust streams voltage rows into `long_protocol/recordings.npz`, orders cells by global ID and sorts spikes by time and cell ID. Branch traces in `long_protocol/branch_recordings.npz` follow the requested cell order and match `branch_geometry.json` in the output directory. The combined summary sums counts and rank memory snapshots. Each phase duration is the longest rank time for that phase. The solver log on rank zero only reports its local counts.

Enable `experiment.propagation_video` for one synchronized MP4. The renderer needs FFmpeg with libx264, DejaVu Sans and unzip. Set NEURONSIM_VIDEO_RENDERER if the binary is outside the worker binary directory. Each rank writes one float32 per compartment per frame, up to 1,201 frames. Budget scratch space for those streams, geometry and both rank and merged NPZs. The renderer reads each rank's slice of a frame directly and verifies soma voltages against the merged recording.

The worker publishes `long_protocol` after validation and encoding. It releases video scratch on normal exit and handled failures, and removes redundant rank recordings after success. Set `NEURONSIM_KEEP_SHARDS=1` to retain rank recordings for diagnosis. Rank summaries, cell assignments and modeled sites remain under `ranks/rankNNNN/`. A forced process kill can leave scratch directories behind.

## Local comparison

```sh
"$STUDIO_PYTHON" tests/mpi_contract.py /path/to/NeuronSim /path/to/minnie/data /path/to/rerun.py --video
```

The test uses a connected subset of the v661/v943 column and compares serial, two-rank and four-rank recordings for both stimuli and all three profiles. It checks ownership, native thread loads, exact modeled sites and spike events, soma traces and three branch recordings. The optional --video flag also encodes Mark’s model runs and checks decoded frame counts with ffprobe. The tests use temporary output directories.
