#!/usr/bin/env bash
# Install the loopback-only Studio service on an AWS ParallelCluster head.
set -euo pipefail

if (( EUID != 0 )) || (( $# < 2 || $# > 3 )); then
    echo "Usage: sudo $0 /absolute/shared/workspace SERVICE_USER [SETTINGS_JSON]" >&2
    exit 2
fi

workspace=$1
service_user=$2
if [[ ! "$workspace" =~ ^/[[:alnum:]_./-]+$ || ! "$service_user" =~ ^[a-z_][a-z0-9_-]*$ ]] ||
   ! id "$service_user" >/dev/null 2>&1 || [[ $(id -u "$service_user") == 0 ]]; then
    echo "Use an absolute workspace path and a non-root service user." >&2
    exit 2
fi

studio="$workspace/NeuronSim-Studio"
engine="$workspace/NeuronSim"
python="$engine/.venv/bin/python"
config=${3:-"$workspace/studio.json"}
if [[ ! "$config" =~ ^/[[:alnum:]_./-]+$ ]]; then
    echo "Use an absolute settings path without whitespace." >&2
    exit 2
fi
if [[ ! -d /opt/parallelcluster || ! -x /opt/slurm/bin/sbatch ]] ||
   ! systemctl is-active --quiet slurmctld.service; then
    echo "Run this installer on the active AWS ParallelCluster Slurm head." >&2
    exit 1
fi

runuser -u "$service_user" -- test -x /usr/local/bin/neuronsim-studio
command -v unzip >/dev/null
runuser -u "$service_user" -- test -r "$studio/web/index.html"
runuser -u "$service_user" -- test -r "$config"
runuser -u "$service_user" -- "$python" -c 'import neuron, numpy'

cat >/etc/systemd/system/neuronsim-studio-parallelcluster.service <<UNIT
[Unit]
Description=NeuronSim Studio on AWS ParallelCluster
After=network-online.target remote-fs.target slurmctld.service
Wants=network-online.target
RequiresMountsFor=$workspace $config

[Service]
User=$service_user
WorkingDirectory=$studio
Environment=PATH=/opt/slurm/bin:/usr/local/bin:/usr/bin:/bin
Environment=NEURON_MODULE_OPTIONS=-nogui
Environment=NEURONSIM_STUDIO_CONFIG=$config
ExecStart=/usr/local/bin/neuronsim-studio --port 8770
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable neuronsim-studio-parallelcluster.service
systemctl restart neuronsim-studio-parallelcluster.service
