# Slurm jobs for NeuronSim Studio

The Slurm adapter launches the existing L2/3 and Minnie runners. Each submission requests one node, with a configurable partition, CPU allocation, memory, and time limit. It stores the Slurm ID and logs alongside the run. The Studio API can use the same JSON interface as the command line.

## Provision Genoa

From an interactive terminal on Shisoft-Genoa, use an administrator account to run the installer from the Studio checkout:

```bash
sudo bash tools/slurm/setup-genoa.sh
```

The installer provisions Munge, the Slurm controller, the compute daemon, and the single-node `neuronsim` partition. It derives node topology from `slurmd -C`, reserves 10% of physical memory for the host, and enables cgroup CPU and memory enforcement. It checks scheduler health and runs a small allocation as the invoking user. It stops if it finds an existing configuration it does not manage.

Jobs inherit the partition's wall-time policy unless the host JSON sets `time` or a CLI submission passes `--time`. New Genoa installs use `MaxTime=UNLIMITED`. To update an existing Genoa install, use `sudoedit /etc/slurm/slurm.conf` and set `MaxTime=UNLIMITED` on the `PartitionName=neuronsim` line. Apply the edit with `sudo scontrol reconfigure` and confirm it with `scontrol show partition neuronsim`.

## Submit a smoke run

Run these commands from the Studio checkout on the Slurm node. Set `NEURONSIM_REPO` to the separate engine checkout with its NEURON environment and ModelDB mechanism library built. Set `L23_DATA` to the absolute path of the dataset directory.

```bash
python3 tools/slurm/jobs.py submit "$PWD/outputs/slurm/l23-smoke-01" \
  --repo "$NEURONSIM_REPO" --runner l23 --cpus 2 --memory 2G --time 00:05:00 -- \
  --data "$L23_DATA" --original-family --max-cells 3 --duration 5

python3 tools/slurm/jobs.py status "$PWD/outputs/slurm/l23-smoke-01"
python3 tools/slurm/jobs.py logs "$PWD/outputs/slurm/l23-smoke-01"
python3 tools/slurm/jobs.py cancel "$PWD/outputs/slurm/l23-smoke-01"
```

Use a fresh directory for each attempt. The submit command returns `job_id` and `attempt` as JSON. The batch script resolves relative runner paths from the engine checkout, so use absolute paths for datasets elsewhere. Slurm must have access to the checkout, interpreter, data, and attempt directory on the compute node. For L2/3, the quoted smoke test runs three cells.

On Genoa, the existing L2/3 reference checkout is `$HOME/NeuronSim-l23-current.9iguVDCM` and its dataset is in `data/` under that checkout. For Minnie, use the existing `$HOME/NeuronSim-minnie-column.WCVsAeuu` checkout or a more recent checkout that includes the MPI runner. When the checkouts are siblings named `NeuronSim-Studio` and `NeuronSim`, the adapter finds the engine by default.

For a threaded Minnie run, use `--runner minnie` and pass the usual Minnie runner options after `--`. For single-node MPI, point `--mpi-shards` at existing prepared shards, set `--tasks` to the shard count, and choose the site's launcher plugin using `srun --mpi=list`. The batch script runs the MPI merge before publishing. Use the repository's supported Python MPI environment on the compute node. The threaded runner supports branch recording. The current MPI runner supports population recordings.

## Web UI contract

The backend owns the job credentials and maps each authenticated user's Studio run ID to a server-owned attempt directory and its stored Slurm ID. It builds arguments from validated catalog entries, resource limits and form parameters. The browser sends typed experiment settings and Studio IDs. Run CLI invocations with argument arrays.

| UI action | Backend behavior |
| --- | --- |
| Launch | Create an attempt once and call `submit`. Save the submitted manifest before scheduling. |
| Status | Poll `status`, which looks in the queue, controller, then job accounting if available. Persist terminal states in the Studio database. Show the Slurm reason and retain an unknown state while scheduler information is unavailable. |
| Logs and progress | Read the managed log files or use `logs` for recent text. Show solver progress separately from scheduler state. |
| Cancel | Authorize the attempt, then call `cancel`. Refresh status to confirm the outcome. |
| Retry or duplicate | Use a new attempt directory. If the submission response is lost, reconcile `submission.json` with Slurm before allowing another launch. |
| Replay | Open recordings after the scheduler reports successful completion and the attempt contains its published `results/` directory. |

The Genoa setup uses Slurm controller state with one-day retention. Configure accounting for longer scheduler history on the cloud node, or retain job outcomes in the Studio database. Slurm's job-completion log is available to the host administrator.

See the scheduler references for [sbatch](https://slurm.schedmd.com/sbatch.html), [squeue](https://slurm.schedmd.com/squeue.html), [sacct](https://slurm.schedmd.com/sacct.html), and [scancel](https://slurm.schedmd.com/scancel.html).

## Start the Studio on a Slurm node

Create a host configuration from [the example](studio.example.json). Paths refer to the compute host. The engine checkout and its Python environment must be readable inside each allocation. The Studio directory and the run directory must also be visible there. Launch the server using the engine's Python:

```bash
NEURONSIM_STUDIO_CONFIG=/path/to/host.json /path/to/NeuronSim/.venv/bin/python -m studio.server --port 8770
```

From the workstation, open a loopback tunnel and visit `http://127.0.0.1:8768`:

```bash
ssh -N -L 8768:127.0.0.1:8770 Shisoft-Genoa
```

New browser experiments default to the host configuration’s `max_threads` and allow smaller counts. On Genoa the cap is 96, one usable hardware thread per physical core, with `physical_cores_only` enabled. Slurm allocates CPUs according to that setting and the batch step binds to hardware threads. Each job gets the chosen name, or an automatic name listing changes from the dataset’s default protocol, model, thread count, and selection counts. Automatically named jobs recalculate their label when duplicated. The scheduler name includes a unique attempt suffix while Studio displays the full label.
