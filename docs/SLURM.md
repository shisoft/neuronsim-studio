# Slurm jobs for NeuronSim Studio

The Slurm adapter launches the existing L2/3 and Minnie runners. Each submission requests one node, with a configurable partition, CPU allocation, memory, and time limit. It stores the Slurm ID and logs alongside the run. The Studio API can use the same JSON interface as the command line.

## Provision Genoa

From an interactive terminal on Shisoft-Genoa, use an administrator account to run the installer from the Studio checkout:

```bash
sudo bash tools/slurm/setup-genoa.sh
```

The installer provisions Munge, the Slurm controller, the compute daemon, and the single-node `neuronsim` partition. It derives node topology from `slurmd -C`, reserves 10% of physical memory for the host, and enables cgroup CPU and memory enforcement. It checks scheduler health and runs a small allocation as the invoking user. It stops if it finds an existing configuration it does not manage.

Jobs inherit the partition's wall-time policy unless the host JSON sets `time` or a CLI submission passes `--time`. New Genoa installs use `MaxTime=UNLIMITED`. To update an existing Genoa install, use `sudoedit /etc/slurm/slurm.conf` and set `MaxTime=UNLIMITED` on the `PartitionName=neuronsim` line. Apply the edit with `sudo scontrol reconfigure` and confirm it with `scontrol show partition neuronsim`.

## Alternative self-managed AWS head with one worker

Install [the cloud Slurm example](../tools/slurm/aws-single-worker.conf.example) as `/etc/slurm/slurm.conf` on both Ubuntu hosts. Use their private addresses, the topology from `slurmd -C` on the worker, and a `RealMemory` value below the detected memory. Use the same Slurm version and Munge key on both hosts. Run `slurmctld` on the head and enable `slurmd` at boot on the worker. Use the cgroup settings from the Genoa installer on the worker.

Install [the EC2 power hook](../tools/slurm/ec2-power.sh) on the head as `/usr/local/libexec/neuronsim/ec2-power.sh`, owned by root and executable. In that directory, link `ec2-resume` and `ec2-suspend` to `ec2-power.sh`. Create a root-owned `/etc/slurm/aws-worker.conf` readable by the `slurm` user with `aws_region`, `worker_node` and `worker_instance` set to the EC2 region, Slurm node name and EC2 instance ID. Install the AWS CLI at `/usr/local/bin/aws`. The head's instance role needs `ec2:StartInstances` and `ec2:StopInstances` on that worker's instance ARN.

The worker mounts the same absolute code, dataset and run paths as the head. For a single worker, the head's EBS data disk can export code and datasets read-only and runs read-write over private NFSv4 with root squashing. Give the Studio service and its jobs the same UID and GID. Use a `RequiresMountsFor=` drop-in for `slurmd` covering all three paths. Allow worker-to-head TCP 6817 and 2049 and head-to-worker TCP 6818 between the hosts' security groups.

Slurm queues the job and calls the resume hook when it needs the node. A job stays in the queue or in `CONFIGURING` until the worker mounts storage, starts `slurmd`, and registers. Slurm invokes the suspend hook after 300 idle seconds. A submission during shutdown waits through the transition and resumes the worker when it can accept work. `sinfo -N -o '%N %T %E'` shows the worker state. `journalctl -t neuronsim-ec2-power` on the head shows the EC2 calls. Submit a one-cell Studio experiment from standby and another while the worker is online. After idle shutdown, verify EC2 reports `stopped` and open both recordings in Replay.

## AWS ParallelCluster with multiple on-demand workers

### Validated deployment

The Ohio pilot ran ParallelCluster 3.16.3 on Ubuntu 24.04. A 2-vCPU `t3.medium` head hosted Studio, and the `neuronsim` partition had zero minimum workers and two maximum `r7a.4xlarge` workers. Each worker offered 16 vCPUs and 128 GiB of RAM. Slurm reserved one node per job.

| Check | Pilot result |
| --- | --- |
| Start from zero workers | The first Studio submission launched one worker. |
| Scale for concurrent jobs | The second submission launched a second worker. Two synthetic 512-cell runs each used 16 vCPUs and started at the same time on separate nodes. |
| Scale back to zero | Both workers terminated automatically with the five-minute idle timeout configured. |
| Replay after scale-down | Studio served voltage traces for both completed runs after EC2 confirmed both workers had terminated. |

The pilot stack and artifact bucket were removed. The pilot used synthetic input and the head's shared `/home`.

### Live deployment

The live Studio uses the `neuronsim-executor` ParallelCluster in Ohio. The original Studio head serves the existing HTTPS URL and authentication, and exports the persistent workspace to the new head and workers over private NFS. The original single-worker backend is retained for rollback with its Studio service disabled. During cutover, a published Minnie simulation completed through ParallelCluster, all eight prior run statuses were preserved, and all seven completed recordings passed Replay checks.

The applied Standard On-Demand quota during the pilot was 38 vCPUs in Ohio. Running both 16-vCPU pilot workers, the 2-vCPU ParallelCluster head, and the 4-vCPU live head used all 38. Running the live Studio's 16-vCPU worker at the same time would require 54. Recheck the applied quota and running instances before scheduling a side-by-side test.

### Provision and test

Use the [ParallelCluster configuration](../tools/slurm/parallelcluster.yaml.example) to create a separate Slurm cluster. Replace the bucket, subnet, EC2 key, and trusted SSH range placeholders. The example uses a head and up to two small workers in Ohio. The versioned S3 bucket holds deployment artifacts. Studio uses the same `sbatch`, status, cancellation, and Replay paths it uses on other Slurm hosts.

The example queue starts with zero workers and gives each job its own node. ParallelCluster launches up to two workers as needed and terminates a worker after five idle minutes. Size the queue's worker types, max counts, and Studio memory setting together. For two 16-vCPU, 128-GiB workers, use `r7a.4xlarge` and set Studio's `max_threads` to 16. Count the head, workers, and any other running Standard On-Demand instances against the regional quota.

1. Create the cluster using `pcluster create-cluster --cluster-name NAME --cluster-configuration cluster.yaml`. The example uses public IPs for outbound bootstrap traffic and restricts SSH to the configured source. For private workers, use private subnets with the required outbound connectivity and set `AssignPublicIp: false`.
2. On the head, choose a workspace that Slurm workers can mount at the same path. ParallelCluster's shared `/home` works for a temporary test. For durable datasets and recordings, mount separately managed shared storage and keep it independent of the cluster lifecycle.
3. Stage the `NeuronSim-Studio` and `NeuronSim` checkouts under that workspace and install NEURON and its dependencies into `NeuronSim/.venv` on the cluster OS. Stage datasets and copy [the Studio settings](parallelcluster.studio.example.json) to `studio.json` in the workspace. Adjust the paths, memory, and thread cap to match the chosen worker.
4. Build and install the Rust executable as described in [the AWS guide](AWS.md#4-install-studio-on-the-parallelcluster-head). Run `sudo bash tools/slurm/setup-parallelcluster-head.sh /home/ubuntu/neuronsim ubuntu` from the Studio checkout. The service listens on loopback port 8770. Use an SSH or SSM tunnel to access it during testing. A public Studio deployment needs an authenticated reverse proxy.
5. From Studio, submit one experiment while the fleet is empty and verify that only one worker starts. Submit another while the first job still owns its worker and verify Slurm allocates a second node. Check that both runs can be replayed after the workers terminate.

For an SSM tunnel from your workstation, replace `HEAD_INSTANCE_ID` with the ParallelCluster head ID, then visit `http://127.0.0.1:8770`.

```bash
aws ssm start-session --region us-east-2 --target HEAD_INSTANCE_ID \
  --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["8770"],"localPortNumber":["8770"]}'
```

### Production cutover and rollback

The [production cluster template](../tools/slurm/parallelcluster.production.yaml.example) uses the current Studio head as the HTTPS entry point and storage server. The ParallelCluster head runs the Studio backend and Slurm. The head and workers mount `/srv/neuronsim/code` and `/srv/neuronsim/datasets` read-only and `/srv/neuronsim/runs` read-write. Restrict NFS access to the cluster nodes and TCP 8770 to the existing proxy. Keep the bootstrap bucket private. Use the head installer with an explicit settings file when the code directory is read-only.

Give the production backend a unique `slurm_namespace` in its Studio settings. It must stay stable for the lifetime of the scheduler and change when the scheduler is replaced. Deploy the namespace-aware job adapter on the original head before switching traffic so rollback also rejects job receipts from the other deployment. Untagged receipts belong to the original `legacy` namespace.

1. Choose storage that survives cluster replacement. Mount the Studio workspace on the head and workers at the same absolute paths, with matching service UID and GID. Stage the engine, datasets, catalog, and recordings. Test a representative production simulation and Replay through the authenticated endpoint.
2. Quiesce submissions on the old Studio, drain its queue, and reconcile all run states against the old scheduler before the final copy. Slurm job IDs are local to each cluster. Keep historical attempts readable and make cancellation reject historical job receipts before attaching migrated runs to the new scheduler.
3. Switch traffic only after verifying authentication, a new submission and cancellation, the expected worker count and idle scale-down, and playback of existing and new recordings. Keep the old deployment available for rollback.
4. If rollback is needed, pause new submissions, drain the new queue, and preserve runs created after cutover before pointing traffic back. Reconcile job states with the scheduler that ran each job before transferring its recordings.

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

For a threaded Minnie run, use `--runner minnie` and pass the usual Minnie runner options after `--`. For single-node MPI, point `--mpi-shards` at existing prepared shards, set `--tasks` to the shard count, and choose the site's launcher plugin using `srun --mpi=list`. The batch script runs the MPI merge before publishing. Use the repository's supported Python MPI environment on the compute node. The threaded runner supports branch recording. This pre-sharded CLI runner supports population recordings. Studio uses the separate workflow below.

## Web UI contract

The backend owns the job credentials and maps each Studio run ID to a server-owned attempt directory and its stored Slurm ID. It builds arguments from validated catalog entries, resource limits and form parameters. The browser sends typed experiment settings and Studio IDs. Run CLI invocations with argument arrays.

| UI action | Backend behavior |
| --- | --- |
| Launch | Create an attempt once and call `submit`. Save the submitted manifest before scheduling. |
| Status | Poll `status`, which looks in the queue, controller, then job accounting if available. Persist terminal states in the attempt’s `state.json`. If Slurm history is unavailable, recover completion only from the matching attempt’s atomically published results with timing, summary and soma recording arrays. Partial attempts remain unknown. |
| Logs and progress | Read the managed log files or use `logs` for recent text. Show solver progress separately from scheduler state. |
| Cancel | Authorize the attempt, then call `cancel`. Refresh status to confirm the outcome. |
| Retry or duplicate | Use a new attempt directory. If the submission response is lost, reconcile `submission.json` with Slurm before allowing another launch. |
| Replay | Open recordings after the scheduler reports successful completion and the attempt contains its published `results/` directory. |

The Genoa setup uses Slurm controller state with one-day retention. Configure accounting for longer scheduler history on the cloud node, or retain job outcomes in the attempt’s `state.json`. Slurm's job-completion log is available to the host administrator.

See the scheduler references for [sbatch](https://slurm.schedmd.com/sbatch.html), [squeue](https://slurm.schedmd.com/squeue.html), [sacct](https://slurm.schedmd.com/sacct.html), and [scancel](https://slurm.schedmd.com/scancel.html).

## Studio MPI jobs

Build the workspace with `cargo build --workspace --release --locked`. Place `neuronsim-worker`, `libneuronsim_worker.so` and `neuronsim-video` in the shared Studio checkout under `target/release/`. Set `worker_path` to an absolute path to override the coordinator location. Install unzip, an MPI-enabled NEURON and mpi4py linked to the same MPI implementation on workers. Use the [local worker checks](LOCAL_MPI.md) to verify the engine supports global GIDs and deterministic contact offsets.

Studio enables MPI by default for supported Minnie models. Set `"mpi_enabled": false` on hosts without MPI support. The default `mpi_plugin` is `pmix`. Check `srun --mpi=list` and set the plugin to a value compatible with the site's MPI build. Validate a short two-rank run on the target partition before enabling large jobs.

In **Experiment → Execution**, choose **Automatic** to use the CPU budget, or **Manual** to set ranks and threads per rank. For 16 CPUs and at least 16 cells, selecting the full Minnie population or using extracellular stimulation gives 16 single-threaded ranks. Partial current-injection selections use four ranks with four threads each. See the [full-column benchmark](FULL_COLUMN_BENCHMARK.md) for measurements before the default changed. Manual layouts must fit both the selected cells and the configured CPU cap. One layout applies across sweep variants.

For multi-rank jobs Studio requests one node, one Slurm task per rank and one CPU per solver thread in each task. A single Rust coordinator runs in the batch allocation, verifies the allocation, prepares inputs and launches one `srun` step with `--kill-on-bad-exit=1`. It merges the rank recordings and renders any requested video before publication. Slurm tracks a single job ID for logs and cancellation. The resolved layout is stored in `experiment.layout` and `results/execution.json`, and elapsed wall time in `results/timing.json`. Older single-process runs retain their original timing format.

For a local integration test run the following from the Studio checkout with the MPI environment active. It substitutes scheduler commands, uses real MPI and NEURON, and checks submission, cancellation, recording publication and HTTP replay. It does not validate the site's MPI plugin or CPU binding.

```bash
"$STUDIO_PYTHON" tests/slurm_mpi_contract.py target/release/neuronsim-studio \
  /path/to/NeuronSim /path/to/minnie/data /path/to/rerun.py
```

## Start the Studio on a Slurm node

Create a host configuration from [the example](studio.example.json). Paths refer to the compute host. The engine checkout and its Python environment must be readable inside each allocation. The Studio directory and the run directory must also be visible there. Launch the installed Rust server from the Studio checkout:

```bash
NEURONSIM_STUDIO_CONFIG=/path/to/host.json /usr/local/bin/neuronsim-studio --port 8770
```

From the workstation, open a loopback tunnel and visit `http://127.0.0.1:8768`:

```bash
ssh -N -L 8768:127.0.0.1:8770 Shisoft-Genoa
```

New browser experiments default to a budget of 16 CPUs, capped at the host’s `max_threads`. CPU settings can be adjusted per experiment and are fixed across a sweep. On Genoa the cap is 96, one usable hardware thread per physical core, with `physical_cores_only` enabled. Slurm allocates CPUs according to that setting and the batch step binds to hardware threads. Each job gets the chosen name, or an automatic name listing changes from the dataset’s default protocol, model, thread count, and selection counts. Automatically named jobs recalculate their label when duplicated. The scheduler name includes a unique attempt suffix while Studio displays the full label.

Workers load `target/release/libneuronsim_worker.so` from the shared Studio checkout. Apply the [engine I/O hooks and test the shared build](../README.md#run-the-studio) on the storage host. To install the library elsewhere, export `NEURONSIM_WORKER_LIBRARY` in the worker environment. Sweep selection tables reside under `state/sweeps/<sweep-id>.inputs/`. Variants verify their input SHA-256 hashes and reuse the filtered tables when the selection and input revision match.

For **Generate propagation video**, workers run the prebuilt Rust `neuronsim-video` executable and FFmpeg with `libx264`. Build with `cargo build --release --locked --target-dir target` on a compatible host. Place the executable in the shared Studio checkout at `target/release/neuronsim-video`, on the worker PATH, or set `NEURONSIM_VIDEO_RENDERER` to its absolute path. Install `unzip` and `fonts-dejavu-core` on workers. To use an alternate TrueType font or encoder, set `NEURONSIM_VIDEO_FONT` or `NEURONSIM_FFMPEG`. A shared engine environment can instead install `imageio-ffmpeg==0.6.0` for its packaged encoder. Video jobs stream compartment samples into the run workspace, remove rendering scratch files, and publish the MP4 with the usual recordings. The sampler uses the 0.1 ms recording grid and caps long videos at 1,201 frames.

### Publish updates to the running Studio

Run [the release script](../tools/deploy/release.sh) from a clone containing both Git revisions. It reads the active systemd working directory from the executor and updates the matching files on shared storage. Use the [full release procedure](AWS.md#release-an-application-update) for compiled changes. The base revision must match the live contents of every listed file. The target revision supplies the replacement bytes. Commit changes before publishing.

```bash
aws sso login --profile neuronsim
tools/deploy/release.sh check HEAD~1 HEAD web/app.js
tools/deploy/release.sh publish HEAD~1 HEAD web/app.js
```

For changes to existing worker scripts, list the changed files in the same invocation. For Rust server changes, rebuild and install the executable on the executor head using [the AWS guide](AWS.md#release-an-application-update). The script checks Slurm is idle, pauses Studio, updates the shared files, restarts the service and checks the served frontend. Frontend-only updates keep the service running. For new files, file removals, infrastructure changes, and dependencies, use the provisioning workflow above.

The workstation needs Bash, Git, AWS CLI, the Session Manager plugin, OpenSSH, jq and GNU tar/coreutils. SSH uses the configured Ubuntu key and verifies the storage instance against known hosts. The production defaults target Ohio and the `neuronsim` profile. Override `AWS_PROFILE`, `AWS_REGION`, `STUDIO_STORAGE_ID`, `STUDIO_EXECUTOR_ID`, `STUDIO_BACKEND_ORIGIN`, and `STUDIO_HTTP_HOST` for another deployment.

Each publish prints its temporary backup location on the storage head. On a failed update or verification the script attempts to restore those files. To revert a completed release, run the same publish command with the two revisions reversed. After a backend update, check the affected feature in Studio.
