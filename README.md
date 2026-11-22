# NeuronSim Studio

NeuronSim Studio is a web workspace for exploring reconstructed neurons and running reproducible simulations. It uses the separate NeuronSim project as its simulation engine. This repository starts with the Slurm installer, batch script, and job control commands. The browser workflow below is the product design.

## Studio workflow

- **Explore** datasets, open individual SWC and skeleton files in 3D, and inspect directed connections and recorded signals.
- **Experiment** with a dataset revision, channel model, and parameters. Select which cells to simulate, which to stimulate, and which sites to record. Preview the contacts removed by subsetting before launch.
- **Runs** shows the scheduler state, progress, logs, results, and cancellation. Duplicating a run creates a new attempt with editable inputs.
- **Replay** synchronizes 3D morphology, spike rasters, and recorded voltage traces on one time cursor. Click a spike to jump to its cell and time.
- **Compare** aligns saved recordings and shows the settings that differ. Rank cells by connectivity, response latency, spike count, or changes between runs.

The first deployment target is Genoa, followed by one cloud HPC node. A Python backend submits jobs to Slurm and serves recorded results to a TypeScript web client with a WebGL viewer. Each run records its dataset revision, exact cell IDs, model and mechanism versions, stimulus, solver settings, and recording coverage. The first browser workflow will reproduce the verified layer 2/3 and Minnie recipes.

## Slurm tools

- [Genoa installer](tools/slurm/setup-genoa.sh) configures the single-node partition.
- [Batch script](tools/slurm/neuronsim.sbatch) runs threaded or MPI simulations and publishes completed recordings.
- [Job controls](tools/slurm/jobs.py) submit, inspect, read logs, and cancel a job. They take a separate engine checkout through `--repo` or use a sibling `NeuronSim` checkout.
- [Provisioning, smoke tests, and Web UI contract](docs/SLURM.md) cover deployment and how the backend uses these tools.
