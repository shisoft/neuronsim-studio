# Deploy NeuronSim Studio on Azure

This is an alternative deployment. The live service uses [AWS ParallelCluster](AWS.md).

Start with an existing Azure resource group, an always-on Ubuntu head VM, and one Ubuntu worker that Slurm starts and deallocates. The head runs Studio, the Slurm controller, and an NFS export on a persistent managed data disk. Datasets and recordings stay available from the head while the worker is deallocated. Set up the head and its persistent storage first. Then create the worker and connect it to the head using the same filesystem paths. This layout is for the first worker. Measure disk and network throughput before moving the full Minnie volume onto it.

## 1. Confirm the target from the Windows laptop

Use the WPI Azure account and complete its normal sign-in. Run these commands in PowerShell with Azure CLI installed, or use the PowerShell tab in Azure Cloud Shell. In Cloud Shell, the browser sign-in supplies the Azure session.

```powershell
az login --tenant "YOUR-TENANT-ID"
$subscription = "YOUR-SUBSCRIPTION-ID"
$group = "YOUR-EXISTING-RESOURCE-GROUP"
$region = "YOUR-APPROVED-AZURE-REGION"
az account set --subscription $subscription
az account show --query "{subscription:name,id:id,tenant:tenantId}" -o table
az group show --name $group --query "{name:name,location:location}" -o table
az vm list-usage --location $region -o table
az vm list-skus --location $region --resource-type virtualMachines --all --query "[?name=='Standard_D4as_v6' || name=='Standard_E64as_v6'].{SKU:name,Restrictions:restrictions}" -o json
```

Check both the total regional vCPU quota and each VM family's quota. If the high-memory worker is still awaiting quota approval, use `Standard_D4as_v6` for the worker smoke test as well. After resizing the worker, rerun `slurmd -C` and update the Slurm node configuration on both VMs before running large jobs. [Azure CLI for Windows](https://learn.microsoft.com/en-us/cli/azure/install-azure-cli-windows) · [Azure VM quotas](https://learn.microsoft.com/en-us/azure/virtual-machines/quotas)

## 2. Create the head VM

In **Azure portal → Virtual machines → Create → Azure virtual machine**, create only the head VM in the existing resource group. Use the approved region and virtual network. The worker will join that network later.

| Portal setting | Head VM |
| --- | --- |
| VM name and Linux hostname | `studio-head` |
| Size | `Standard_D4as_v6` · 4 vCPUs, 16 GiB RAM |
| Image | Ubuntu 24.04 LTS x86-64 Gen2 |
| Admin account | `studioops` with your SSH public key |
| Access | WPI-approved private route or Bastion |
| Storage | Persistent managed OS disk and a separate persistent data disk for software, datasets, and recordings |
| System-assigned managed identity | Enable under the VM's **Identity** page after creation |

Set the private IP to static on the head's Azure network interface. Record the actual address and the virtual network and subnet names for the worker setup. Later commands use `10.20.0.4` as the head IP example. Confirm you can SSH into the head and that it can reach approved package repositories and Azure Resource Manager. [Linux VM creation](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/quick-create-cli) · [Head VM specifications](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dasv6-series)

## 3. Prepare storage and install software on the head

On the **head**, identify the attached managed **data** disk with `lsblk`. For a new blank disk, follow Azure's disk instructions to partition and format the selected data disk, then mount it at `/srv/neuronsim` using its filesystem UUID in `/etc/fstab`. For an existing disk with data, mount it without formatting. Confirm `findmnt /srv/neuronsim` shows the data disk before continuing. [Attach and mount an Azure data disk](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/attach-disk-portal)

On the head, replace `studioops` with the Linux account you created. Install the head packages and prepare the shared directories. Slurm's controller configuration comes later, once you know the worker's address and CPU topology.

```bash
sudo apt-get update
sudo apt-get install -y nfs-kernel-server unzip pkg-config libsqlite3-dev rsync git python3-venv build-essential munge slurmctld slurm-client
sudo install -d -m 0750 -o studioops -g studioops /srv/neuronsim/{code,datasets,runs}
sudo install -d -m 0755 -o slurm -g slurm /var/spool/slurmctld
```

Install Azure CLI on the head for the worker power hooks. [Install Azure CLI on Ubuntu](https://learn.microsoft.com/en-us/cli/azure/install-azure-cli-linux?pivots=apt)

From your workstation, copy the exact Studio and NeuronSim source you want to deploy into `/srv/neuronsim/code/NeuronSim-Studio` and `/srv/neuronsim/code/NeuronSim`. Copy the prepared **small Minnie column** dataset into `/srv/neuronsim/datasets/minnie`. Use a committed Studio release from main and its compatible engine revision. A Git clone only includes committed changes. If transferring with `rsync`, use a host alias or address with the approved SSH route and replace each source path below.

```bash
rsync -a --exclude=.git --exclude=.venv --exclude=outputs \
  /path/to/NeuronSim-Studio/ studioops@STUDIO_HEAD_SSH:/srv/neuronsim/code/NeuronSim-Studio/
rsync -a --exclude=.git --exclude=.venv --exclude=outputs \
  /path/to/NeuronSim/ studioops@STUDIO_HEAD_SSH:/srv/neuronsim/code/NeuronSim/
rsync -a --partial /path/to/prepared/Minnie/data/ \
  studioops@STUDIO_HEAD_SSH:/srv/neuronsim/datasets/minnie/
```

On the **head**, build the environment in its final path. Build the ModelDB library when you want the published profile. The initial LIF smoke test uses the built-in NEURON runtime.

```bash
cd /srv/neuronsim/code/NeuronSim
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-minnie.txt
.venv/bin/python -c 'import neuron, numpy; print(neuron.__version__, numpy.__version__)'
# Optional for the published ModelDB profile
(cd vendor/aberra2018/mechanisms && ../../../.venv/bin/nrnivmodl)
```

Set up the Studio web service on the head. Save this as `/srv/neuronsim/code/studio-azure.json`. The first-run resource limits below are for the smoke test. Raise them for the production worker after you verify its available CPU count and memory. Leave `time` out to inherit the Slurm partition's wall-time setting.

```json
{
  "engine": "/srv/neuronsim/code/NeuronSim",
  "data": {"minnie": "/srv/neuronsim/datasets/minnie"},
  "dataset_roots": ["/srv/neuronsim/datasets"],
  "state": "/srv/neuronsim/runs",
  "scheduler": "slurm",
  "partition": "neuronsim",
  "max_threads": 1,
  "memory": "2G",
  "listen_addresses": ["127.0.0.1"]
}
```

From the Studio checkout, build and install the Rust executable with a current stable Rust toolchain on the head.

```bash
cd /srv/neuronsim/code/NeuronSim-Studio
cargo build --release --locked --target-dir /tmp/neuronsim-build
sudo install -m 0755 /tmp/neuronsim-build/release/neuronsim-studio /usr/local/bin/neuronsim-studio
mkdir -p target/release
install -m 0755 /tmp/neuronsim-build/release/{libneuronsim_worker.so,neuronsim-video} target/release/
```

Apply the [engine worker I/O and cell import hooks](../README.md#run-the-studio) in the shared engine checkout. Use CPython 3.11 or later on the worker.

Save the following as `/etc/systemd/system/neuronsim-studio.service` on the head. Replace `studioops` if you chose a different operating account.

```ini
[Unit]
Description=NeuronSim Studio
After=slurmctld.service
RequiresMountsFor=/srv/neuronsim

[Service]
User=studioops
WorkingDirectory=/srv/neuronsim/code/NeuronSim-Studio
Environment=NEURONSIM_STUDIO_CONFIG=/srv/neuronsim/code/studio-azure.json
ExecStart=/usr/local/bin/neuronsim-studio --port 8770
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now neuronsim-studio
curl -fsS http://127.0.0.1:8770/api/catalog
```

From your workstation, forward the port through the approved SSH route and open `http://127.0.0.1:8768`.

```bash
ssh -N -L 8768:127.0.0.1:8770 studioops@STUDIO_HEAD_SSH
```

Before creating the worker, confirm you can open Studio and browse the Minnie column through the tunnel. Submit the first simulation in step 8, after the Slurm controller and worker have been configured.

## 4. Create the worker VM and connect it to storage

In the Azure portal, create the worker in the same resource group, region, and virtual network as the head.

| Portal setting | Worker VM |
| --- | --- |
| VM name and Linux hostname | `studio-worker-01` |
| Size | `Standard_E64as_v6` · 64 vCPUs, 512 GiB RAM |
| Image | Same Ubuntu 24.04 LTS x86-64 Gen2 image as the head |
| Admin account | Same Linux account name and SSH public key as the head |
| Public IP | None |
| Storage | Persistent managed OS disk and an optional disk for scratch space |
| System-assigned managed identity | Leave off for this workflow |

The CPU-only AMD EPYC Genoa worker meets the roughly 448 GB RAM target. The Slurm configuration will use the worker's reported CPU topology. [Worker VM specifications](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/easv6-series)

Set the worker's private IP to static on its Azure network interface and record the actual address. Later commands use `10.20.0.5` as the example. Permit **head → worker TCP 6818** and **worker → head TCP 6817, TCP 2049, and TCP 61000–61031** on the private network. Allow SSH via the approved access path, and make sure the worker can reach approved package repositories. [Azure network security groups](https://learn.microsoft.com/en-us/azure/virtual-network/network-security-groups-overview) · [Slurm configuration reference](https://slurm.schedmd.com/slurm.conf.html)

Confirm that `id studioops` reports the same numeric user and group IDs on both VMs. On the **head**, allow the worker to mount the shared files. Replace the example with the worker's actual private IP.

```bash
printf '%s\n' '/srv/neuronsim 10.20.0.5(rw,sync,no_subtree_check,root_squash,mountpoint)' \
  | sudo tee /etc/exports.d/neuronsim.exports
sudo exportfs -ra
sudo systemctl enable --now nfs-kernel-server
```

On the **worker**, replace `10.20.0.4` with the head IP. Add the NFS mount once, then test it as the Studio account.

```bash
sudo apt-get update
sudo apt-get install -y nfs-common
sudo mkdir -p /srv/neuronsim
printf '%s\n' '10.20.0.4:/srv/neuronsim /srv/neuronsim nfs vers=4.2,_netdev 0 0' \
  | sudo tee -a /etc/fstab
sudo mount /srv/neuronsim
findmnt /srv/neuronsim
sudo -u studioops test -w /srv/neuronsim/runs
```

If the mount fails, confirm the export is visible with `sudo exportfs -v` on the head, the worker's private IP matches the export entry, and the head's data disk is mounted. [Ubuntu NFS documentation](https://ubuntu.com/server/docs/how-to/networking/install-nfs/)

From the worker, check that the head's Python environment runs over the shared mount.

```bash
/srv/neuronsim/code/NeuronSim/.venv/bin/python -c 'import neuron, numpy; print(neuron.__version__, numpy.__version__)'
```

## 5. Give the head permission to control the worker

From an Azure session that can assign roles, get the head VM's managed identity and the worker VM's resource ID. The worker ID also goes into the Linux hooks in step 7.

```powershell
$headIdentity = az vm show -g $group -n studio-head --query identity.principalId -o tsv
$workerId = az vm show -g $group -n studio-worker-01 --query id -o tsv
az role assignment create --assignee-object-id $headIdentity --assignee-principal-type ServicePrincipal --role "Virtual Machine Contributor" --scope $workerId
$workerId
```

This built-in role is scoped to the one worker and includes other VM management actions. If WPI wants narrower permissions, have its Azure admin define and assign a custom role with `Microsoft.Compute/virtualMachines/read`, `Microsoft.Compute/virtualMachines/instanceView/read`, `Microsoft.Compute/virtualMachines/start/action`, and `Microsoft.Compute/virtualMachines/deallocate/action`. If the WPI account has Contributor alone, someone with role-assignment rights must do this step. [Azure CLI role assignments](https://learn.microsoft.com/en-us/azure/role-based-access-control/role-assignments-cli) · [Custom role configuration](https://learn.microsoft.com/en-us/azure/role-based-access-control/custom-roles-cli)

## 6. Bring up Slurm while both VMs are running

1. Install `munge`, `slurmd`, and `slurm-client` on the worker. Use matching Slurm package versions and confirm `id slurm` shows the same numeric IDs on both VMs. On the worker, create `/var/spool/slurmd` owned by root with mode `0755`.
2. Use the head's `/etc/munge/munge.key` as the shared cluster key. Transfer it over an authorized SSH path and install it on the worker with owner and group `munge`, mode `0400`. Keep the key out of the shared NFS export. Enable and start `munge` on both hosts after installing the key. Confirm both VMs keep synchronized time.
3. Run `slurmd -C` on the worker. Use the reported CPU topology in the `NodeName` line below and choose `RealMemory` in MiB below the reported amount so the OS retains headroom. Install identical `/etc/slurm/slurm.conf` and `/etc/slurm/cgroup.conf` files on both VMs. The repository's Genoa installer is specific to its hostname and uses loopback for Slurm traffic.

`/etc/slurm/slurm.conf` for the initial, manually powered smoke test. Replace both addresses and the worker topology placeholders. The worker's actual short hostname should match `studio-worker-01`.

```ini
ClusterName=neuronsim-azure
SlurmctldHost=studio-head(10.20.0.4)
SlurmUser=slurm
AuthType=auth/munge
StateSaveLocation=/var/spool/slurmctld
SlurmdSpoolDir=/var/spool/slurmd
SlurmctldPort=6817
SlurmdPort=6818
SrunPortRange=61000-61031
SchedulerType=sched/backfill
SelectType=select/cons_tres
SelectTypeParameters=CR_Core_Memory
ProctrackType=proctrack/cgroup
TaskPlugin=task/cgroup,task/affinity
JobAcctGatherType=jobacct_gather/cgroup
MinJobAge=86400
NodeName=studio-worker-01 NodeAddr=10.20.0.5 CPUs=CPU_COUNT Boards=BOARD_COUNT SocketsPerBoard=SOCKET_COUNT CoresPerSocket=CORE_COUNT ThreadsPerCore=THREAD_COUNT RealMemory=MEMORY_MIB State=UNKNOWN
PartitionName=neuronsim Nodes=studio-worker-01 Default=YES MaxTime=UNLIMITED State=UP
```

`/etc/slurm/cgroup.conf` on both machines:

```ini
CgroupPlugin=autodetect
ConstrainCores=yes
ConstrainRAMSpace=yes
ConstrainSwapSpace=yes
```

On the worker, add a systemd drop-in with `sudo systemctl edit slurmd` so registration waits for the shared mount. Then run `sudo systemctl enable --now slurmctld` on the head and `sudo systemctl enable --now slurmd` on the worker. If packages started the services before configuration, restart each service after enabling it.

```ini
[Unit]
RequiresMountsFor=/srv/neuronsim
```

Run this from the head using the Studio Linux account. Expect the worker hostname and the same shared mount path.

```bash
scontrol ping
sinfo -N -l
srun -p neuronsim --nodes=1 --ntasks=1 --cpus-per-task=1 --mem=128M \
  bash -c 'hostname -s; findmnt /srv/neuronsim; test -w /srv/neuronsim/runs'
```

## 7. Enable automatic worker start and deallocation

On the **head**, set up the following root-owned executable as `/usr/local/sbin/neuronsim-worker-power`, mode `0755`. Replace the full `worker_id` with the value from step 5. Slurm calls the script as its configured service user. Each invocation uses a temporary Azure CLI configuration and the head's managed identity. [Managed identity CLI sign-in](https://learn.microsoft.com/en-us/cli/azure/authenticate-azure-cli-managed-identity)

```bash
#!/usr/bin/env bash
set -euo pipefail
worker_id='/subscriptions/SUBSCRIPTION_ID/resourceGroups/RESOURCE_GROUP/providers/Microsoft.Compute/virtualMachines/studio-worker-01'
action=${1:?expected start or deallocate}
node=${2:?expected a Slurm node}
[[ $# -eq 2 && "$node" == studio-worker-01 ]] || exit 2
case "$action" in
    start) limit=480 ;;
    deallocate) limit=240 ;;
    *) exit 2 ;;
esac
export AZURE_CONFIG_DIR
AZURE_CONFIG_DIR=$(mktemp -d)
trap 'rm -r -- "$AZURE_CONFIG_DIR"' EXIT
timeout 45s az login --identity --output none
timeout "${limit}s" az vm "$action" --ids "$worker_id" --only-show-errors --output none
```

Create two more root-owned executables with mode `0755` on the head. Save the first as `/usr/local/sbin/neuronsim-resume` and the second as `/usr/local/sbin/neuronsim-suspend`.

```bash
#!/usr/bin/env bash
exec /usr/local/sbin/neuronsim-worker-power start "$@"
```

```bash
#!/usr/bin/env bash
exec /usr/local/sbin/neuronsim-worker-power deallocate "$@"
```

With the queue empty, test `sudo -u slurm /usr/local/sbin/neuronsim-worker-power start studio-worker-01` while the worker is already running. This checks the managed identity and worker scope. If Azure returns `AuthorizationFailed`, confirm the role assignment and allow time for it to propagate. Then change the worker's `State=UNKNOWN` to `State=CLOUD` in the shared configuration and add these lines on both machines:

```ini
ResumeProgram=/usr/local/sbin/neuronsim-resume
SuspendProgram=/usr/local/sbin/neuronsim-suspend
ResumeTimeout=600
SuspendTimeout=300
SuspendTime=300
```

Reload Slurm on the head with `sudo scontrol reconfigure`. Confirm the worker config is updated so it uses the same settings on next boot. Once the worker has been idle long enough, verify Azure shows **Stopped (deallocated)** and check `sinfo -N -l`. Submit the `srun` smoke test again from the head. It should wait for the worker, then print its hostname. If the worker starts but fails to register, check `journalctl -u slurmd` and the NFS mount on the worker, and `journalctl -u slurmctld` on the head. If Azure cannot allocate the requested size, check quota and capacity before retrying the job. `ResumeTimeout` is the time allowed for the VM to boot and register. The partition's `MaxTime` controls job wall time separately. [Slurm power saving](https://slurm.schedmd.com/power_save.html) · [Azure VM power states and billing](https://learn.microsoft.com/en-us/azure/virtual-machines/states-billing)

## 8. Submit a Studio job and verify Replay

With the worker deallocated, submit a short LIF experiment with one stimulated cell. In **Runs**, confirm the job waits for the worker, runs, and publishes recordings. Open **Replay**, wait for Azure to show the worker deallocated again, and reopen the same recording. That verifies both the power lifecycle and persistence before moving the full dataset. [Studio's Slurm contract](SLURM.md)
