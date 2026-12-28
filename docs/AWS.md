# Deploy NeuronSim Studio on AWS

**Updating the running Studio?** Go to [Release an application update](#release-an-application-update). For a new environment, follow steps 1–6. The production template assumes you already have a VPC, an Ubuntu storage host, and prepared simulation inputs.

| Component | Role |
| --- | --- |
| Studio frontend and storage host | Terminates HTTPS, authenticates users, proxies requests to Studio, and exports the persistent EBS-backed workspace over private NFS. |
| ParallelCluster head | Runs the Rust Studio service and Slurm controller. The template uses a 2-vCPU `t3.medium`. |
| Slurm workers | Run NEURON and render videos. The production queue starts at zero and allows up to two on-demand `r7a.4xlarge` workers, each with 16 vCPUs and 128 GiB RAM. |

A job gets one worker node. A second concurrent job can bring up another worker. After five idle minutes, Slurm initiates scale-down. The two heads stay online, so users can browse datasets and replay completed runs with zero workers.

## 1. Prepare the AWS account and network

On your workstation, install the AWS CLI, Session Manager plugin, and a ParallelCluster CLI compatible with your deployment. The Ohio pilot used ParallelCluster 3.16.3 and Ubuntu 24.04. Use your organization's AWS profile and confirm the intended account before creating resources.

```bash
export AWS_PROFILE=neuronsim
export AWS_REGION=us-east-2
aws sso login --profile "$AWS_PROFILE"
aws sts get-caller-identity
pcluster version
```

Use a subnet in an Availability Zone offering the worker type. Check the region's applied Standard On-Demand vCPU quota against both heads, the workers, and other running instances. For a small test, set the queue's `MaxCount` to 1. Prepare an EC2 key pair, a private versioned S3 artifact bucket in the cluster region, and an operator identity with ParallelCluster provisioning permissions. The release script additionally uses SSH over SSM to the storage host and SSM Run Command on the executor head.

Allow HTTPS to the frontend, NFSv4/TCP 2049 from cluster nodes to storage, and TCP 8770 from the frontend to the executor head over private IPs. The tracked template assigns public addresses for outbound bootstrap access. If you change to private-only networking, first provide outbound access to the AWS services and package repositories required during bootstrap. [ParallelCluster networking](https://docs.aws.amazon.com/parallelcluster/latest/ug/network-configuration-v3.html)

## 2. Stage the persistent workspace on the storage host

Mount the data volume at your chosen persistent mount point and verify it with `findmnt -T /srv/neuronsim` before copying large datasets. Create this layout, using the same numeric UID and GID for the Studio service and compute jobs.

```text
/srv/neuronsim/
  code/NeuronSim-Studio/      this repository
  code/NeuronSim/             separate simulation engine and its .venv/
  datasets/minnie/            prepared Minnie dataset
  runs/                       writable manifests, catalog state, logs and recordings
```

Clone the Studio checkout into `code/NeuronSim-Studio`. Obtain the compatible NeuronSim engine, compiled model mechanisms, and prepared datasets separately. Build the engine environment **at its final absolute path** for the cluster OS. Verify it can import `neuron` and `numpy`. Apply the Studio worker I/O and cell import patches to the NeuronSim engine on the writable storage host as described in [Run the Studio](../README.md#run-the-studio). For every simulation worker, stage the release build of `libneuronsim_worker.so` under `code/NeuronSim-Studio/target/release/`, readable by the service user. Build it for the worker OS and architecture and use CPython 3.11 or later. For propagation video, build the Rust renderer for the worker OS and architecture. On the writable storage host, stage it as `code/NeuronSim-Studio/target/release/neuronsim-video` with execute permission. Each worker needs `unzip`, the DejaVu Sans font (`fonts-dejavu-core` on Ubuntu), and FFmpeg with `libx264`. The renderer runs on the allocated worker. Stage the Rust coordinator at `code/NeuronSim-Studio/target/release/neuronsim-worker` and verify the [Slurm MPI setup](SLURM.md#studio-mpi-jobs) on the compute image. Set `mpi_enabled` to false until the MPI libraries and Slurm plugin are ready.

Configure the storage host's NFS server to export the exact three directories below to the cluster subnet. Replace `CLUSTER_SUBNET_CIDR` with the real CIDR before putting the entries in `/etc/exports.d/neuronsim.exports`. Keep the runs directory writable by the service user.

```text
/srv/neuronsim/code     CLUSTER_SUBNET_CIDR(ro,sync,no_subtree_check,root_squash)
/srv/neuronsim/datasets CLUSTER_SUBNET_CIDR(ro,sync,no_subtree_check,root_squash)
/srv/neuronsim/runs     CLUSTER_SUBNET_CIDR(rw,sync,no_subtree_check,root_squash)
```

Apply with `sudo exportfs -ra` and inspect `sudo exportfs -v`. Back up the persistent volume independently of the cluster lifecycle.

## 3. Create the Slurm cluster

From the Studio checkout on your workstation, set `ARTIFACT_BUCKET` to your bucket name. Upload the tracked startup hook and copy the production template to a working file outside the repo.

```bash
aws s3 cp tools/slurm/mount-studio-workspace.sh \
  "s3://${ARTIFACT_BUCKET:?set the artifact bucket}/studio-bootstrap/mount-studio-workspace.sh"
cp tools/slurm/parallelcluster.production.yaml.example ~/neuronsim-cluster.yaml
```

Replace **every occurrence** of `ARTIFACT_BUCKET`, `STUDIO_SUBNET_ID`, `NFS_CLIENT_SG`, `STUDIO_BACKEND_SG`, `EC2_KEY_NAME`, and `STUDIO_STORAGE_IP` in the working YAML. Use the storage host's **private IPv4 address**. Both the head and worker startup actions mount the same exports. [Production template](../tools/slurm/parallelcluster.production.yaml.example) · [Mount hook](../tools/slurm/mount-studio-workspace.sh)

Use a new cluster name for a new environment. Run validation first, then create the cluster and wait for `CREATE_COMPLETE`. The create command provisions billable resources. [AWS create-cluster command](https://docs.aws.amazon.com/parallelcluster/latest/ug/pcluster.create-cluster-v3.html)

```bash
export CLUSTER_NAME=neuronsim-test
pcluster create-cluster --region "$AWS_REGION" --cluster-name "$CLUSTER_NAME" \
  --cluster-configuration ~/neuronsim-cluster.yaml --dryrun true
pcluster create-cluster --region "$AWS_REGION" --cluster-name "$CLUSTER_NAME" \
  --cluster-configuration ~/neuronsim-cluster.yaml
pcluster describe-cluster --region "$AWS_REGION" --cluster-name "$CLUSTER_NAME"
```

## 4. Install Studio on the ParallelCluster head

Connect to the executor head. Check `findmnt -T` for each of the three shared directories. As the service user, verify read access to the dataset and write access to the runs directory.

Create `/etc/neuronsim-executor.json` with the configuration below. Replace the example private IPs and DNS name with your own. The backend binds to loopback and the executor's private IP. The frontend's private IP is the trusted proxy. Use a unique, stable `slurm_namespace` for this cluster. Adjust memory and thread limits to fit one worker.

```json
{
  "engine": "/srv/neuronsim/code/NeuronSim",
  "data": {"minnie": "/srv/neuronsim/datasets/minnie"},
  "dataset_roots": ["/srv/neuronsim/datasets"],
  "default_dataset": "minnie",
  "state": "/srv/neuronsim/runs",
  "scheduler": "slurm",
  "slurm_namespace": "neuronsim-test-01",
  "partition": "neuronsim",
  "max_threads": 16,
  "memory": "8G",
  "listen_addresses": ["127.0.0.1", "10.0.1.20"],
  "trusted_clients": ["10.0.1.10/32"],
  "public_hosts": ["studio.example.org"]
}
```

Set `default_dataset` to the active dataset ID from `/api/catalog` that Studio should open on a fresh visit. A link with an explicit `dataset` still opens that dataset. If the default is missing, archived or hidden, Studio prefers the active `minnie` dataset, then the first active entry.

Build the server on the executor head with a current stable Rust toolchain. Cargo writes build artifacts to local storage because the shared code mount is read-only. The service reads `web/` and launches worker scripts from its Studio working directory.

```bash
sudo apt-get install -y build-essential pkg-config libsqlite3-dev unzip
cd /srv/neuronsim/code/NeuronSim-Studio
cargo build --release --locked --target-dir /tmp/neuronsim-build
sudo install -m 0755 /tmp/neuronsim-build/release/neuronsim-studio /usr/local/bin/neuronsim-studio
```

Run the installer on the executor head. It checks the engine and Slurm controller and installs a systemd unit running as `ubuntu`. [Service installer](../tools/slurm/setup-parallelcluster-head.sh)

```bash
cd /srv/neuronsim/code/NeuronSim-Studio
sudo bash tools/slurm/setup-parallelcluster-head.sh /srv/neuronsim/code ubuntu /etc/neuronsim-executor.json
systemctl is-active neuronsim-studio-parallelcluster
curl -fsS http://127.0.0.1:8770/api/catalog | jq '.scheduler, .scheduler_ready'
```

### MPI and video environment

Slurm inherits the submitting service's environment. When the cluster uses Amazon Open MPI 5 and the engine bundles FFmpeg via `imageio-ffmpeg`, set the following variables in the executor service drop-in. Substitute the absolute release and engine paths from the deployment. The two releases can have different revisions. The example assumes a matching mpi4py wheel unpacked under the release's `mpi` directory. Omit that directory if mpi4py is installed in the engine environment.

```ini
[Service]
Environment=PATH=/opt/slurm/bin:/opt/amazon/openmpi5/bin:/usr/local/bin:/usr/bin:/bin
Environment=LD_LIBRARY_PATH=/opt/amazon/openmpi5/lib
Environment=MPI_LIB_NRN_PATH=/opt/amazon/openmpi5/lib/libmpi.so
Environment=PYTHONPATH=/srv/neuronsim/code/releases/STUDIO_REV/mpi:/srv/neuronsim/code/releases/ENGINE_REV/engine
Environment=NEURONSIM_ENGINE_PREFIX=/srv/neuronsim/code/releases/ENGINE_REV/engine/.venv
```

The Rust coordinator checks the renderer before starting the MPI ranks. If the worker has no system FFmpeg, set `NEURONSIM_ENGINE_PREFIX` as above or set `NEURONSIM_FFMPEG` to the worker's executable. A check from an interactive shell alone can miss a missing service variable. After restarting the service, submit a short video job through Studio and verify that replay serves the video and branch traces.

## 5. Connect the browser

For an initial private test, set `HEAD_INSTANCE_ID` from the cluster description and run this on the workstation. Open `http://127.0.0.1:8770` while the session is connected.

```bash
aws ssm start-session --target "$HEAD_INSTANCE_ID" \
  --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["8770"],"localPortNumber":["8770"]}'
```

For shared access, configure the frontend's HTTPS reverse proxy to authenticate **all** routes, including `/api/`, before forwarding to the executor's private address on port 8770. Preserve the browser's Host header and allow byte-range requests for replay video. Configure a certificate for the frontend's DNS name. Verify an unauthenticated request is challenged and an authenticated browser can load the catalog.

## 6. Verify a run and idle scale-down

1. On the executor head, inspect `/opt/slurm/bin/sinfo -N` and `/opt/slurm/bin/squeue`. Start with no active workers.
2. In **Experiment**, select a few eligible cells and one stimulus target. Submit a short simulation. In **Runs**, watch the job progress from pending through worker configuration to running and completed.
3. Open **Replay**, inspect a soma trace, and play the MP4 if you enabled propagation video. After the five-minute idle period, allow time for EC2 termination. Confirm the worker is gone and the recording still opens.
4. For startup failures, inspect `journalctl -u neuronsim-studio-parallelcluster` on the head, the job log in Studio, and the ParallelCluster CloudWatch logs for worker bootstrap or NFS mount errors.

## Imported models on production

Open **Catalog → Models → Import model** on the normal HTTPS endpoint. The executor configuration identifies the worker image by digest. Keep the OCI directory on shared read-only storage for the lifetime of that digest. The node bootstrap installs an on-demand preparation service. The first packaged job on a new worker starts that service to populate node-local rootless Podman storage. Subsequent jobs can reuse the image and compiled mechanism cache. The authenticated proxy allows a 12 MiB JSON request body for ZIP uploads up to 8 MiB. [Package format and worker setup](MODEL_INTERFACE.md#import-a-model-from-zip-or-git)

## Release an application update

Production runs a versioned release on shared storage. The release promoted on December 11, 2026 (UTC) used `/srv/neuronsim/code/releases/7392115/{studio,engine}`. The frontend proxies authenticated HTTPS to the executor on private port 8770. The port 8080 debug deployment has been retired.

1. On the executor, record the effective working directory, executable and configuration with `systemctl cat neuronsim-studio-parallelcluster`. Save the current release drop-in for rollback. Use the active configuration to identify the state directory and scheduler namespace.
2. On the writable storage host, stage the target commit in a **new** release directory. Stage the compatible engine with both patches and a worker-accessible Python environment. Build the Cargo workspace with `cargo build --workspace --release --locked` on a compatible Linux host. Install `neuronsim-studio`, `neuronsim-worker`, `neuronsim-video`, and `libneuronsim_worker.so` under the release’s `studio/target/release/`. Check the [MPI and video environment](#mpi-and-video-environment) for the new paths.
3. Copy the active host configuration to a release-specific file and update its `engine` path. Preserve the catalog and run state, dataset paths, namespace, and proxy settings. Check `/opt/slurm/bin/squeue` before cutover.
4. Update the active release drop-in on the executor. Set `WorkingDirectory` to the new Studio directory and `Environment=NEURONSIM_STUDIO_CONFIG=...` to the new configuration. Clear `ExecStart=` before setting it to the release’s absolute `neuronsim-studio --port 8770` command. Run `sudo systemctl daemon-reload` and `sudo systemctl restart neuronsim-studio-parallelcluster`.
5. Compare dataset, model and run IDs before and after cutover. Verify HTTPS authentication, a saved replay, and a short simulation. To roll back, restore the previous drop-in and repeat daemon-reload and restart. Keep previous release directories while jobs or saved manifests reference them.

For updates to existing web assets and worker scripts, use the [tracked release script](../tools/deploy/release.sh). Its defaults target the existing Ohio production deployment. **For another environment**, set `STUDIO_STORAGE_ID`, `STUDIO_EXECUTOR_ID`, `STUDIO_BACKEND_ORIGIN` and `STUDIO_HTTP_HOST` first. Supply the deployed and target Git revisions and the existing files being replaced.

```bash
tools/deploy/release.sh check "$DEPLOYED_REV" "$TARGET_REV" web/app.js
tools/deploy/release.sh publish "$DEPLOYED_REV" "$TARGET_REV" web/app.js
```

The check compares live checksums. Frontend-only updates keep Studio running. Backend releases require an empty queue and restart the service. Verify the changed feature in a browser. For rollback, use the same file list and reverse the revision arguments. [Release prerequisites and recovery](SLURM.md#publish-updates-to-the-running-studio)
