#!/usr/bin/env bash
# Install and verify a single-node Slurm partition on Genoa.
set -euo pipefail

if (( EUID != 0 )); then
    echo "Run this script with sudo from an interactive Genoa terminal." >&2
    exit 1
fi

node=$(hostname -s)
if [[ "${node,,}" != shisoft-genoa ]]; then
    echo "This installer is intended for Shisoft-Genoa." >&2
    exit 1
fi

managed='# NeuronSim Studio single-node Genoa configuration'
for file in /etc/slurm/slurm.conf /etc/slurm/cgroup.conf; do
    if [[ -e "$file" ]] && ! grep -Fxq "$managed" "$file"; then
        echo "Existing configuration needs manual review at $file" >&2
        exit 1
    fi
done

apt-get update
apt-get install -y --no-install-recommends munge slurmctld slurmd slurm-client
install -d -o slurm -g slurm -m 0755 /var/spool/slurmctld
install -d -o root -g root -m 0755 /var/spool/slurmd

# Use the topology Slurm itself detects. Reserve 10% of RAM for the OS
# and processes outside Slurm.
detected=$(slurmd -C | awk '
    /^NodeName=/ {
        for (i = 2; i <= NF; i++) {
            if ($i ~ /^(CPUs|Boards|SocketsPerBoard|CoresPerSocket|ThreadsPerCore)=/)
                printf "%s ", $i
            if ($i ~ /^RealMemory=/) {
                split($i, field, "=")
                memory = int(field[2] * 0.90)
            }
        }
        printf "|%s\n", memory
        exit
    }
')
IFS='|' read -r topology memory <<< "$detected"
if [[ -z "$topology" || ! "$memory" =~ ^[1-9][0-9]*$ ]]; then
    echo "Could not derive the Genoa Slurm topology." >&2
    exit 1
fi

cat >/etc/slurm/slurm.conf <<CONF
$managed
ClusterName=genoa
SlurmctldHost=$node(127.0.0.1)
SlurmUser=slurm
AuthType=auth/munge
StateSaveLocation=/var/spool/slurmctld
SlurmdSpoolDir=/var/spool/slurmd
SlurmctldPort=6817
SlurmdPort=6818
SchedulerType=sched/backfill
SelectType=select/cons_tres
SelectTypeParameters=CR_Core_Memory
ProctrackType=proctrack/cgroup
TaskPlugin=task/cgroup,task/affinity
JobAcctGatherType=jobacct_gather/cgroup
JobCompType=jobcomp/filetxt
JobCompLoc=/var/spool/slurmctld/job-completions.log
MinJobAge=86400
NodeName=$node NodeAddr=127.0.0.1 $topology RealMemory=$memory State=UNKNOWN
PartitionName=neuronsim Nodes=$node Default=YES MaxTime=1-00:00:00 State=UP
CONF

cat >/etc/slurm/cgroup.conf <<CONF
$managed
CgroupPlugin=autodetect
ConstrainCores=yes
ConstrainRAMSpace=yes
ConstrainSwapSpace=yes
CONF

systemctl enable --now munge
systemctl enable slurmctld slurmd
systemctl restart slurmctld slurmd
scontrol ping
sinfo -N -l
# Exercise real scheduling and process launch as the invoking user.
if [[ -n "${SUDO_USER:-}" ]]; then
    timeout 60 runuser -u "$SUDO_USER" -- srun --partition=neuronsim --nodes=1 \
        --ntasks=1 --cpus-per-task=1 --mem=128M --time=00:01:00 hostname -s
fi
