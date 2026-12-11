#!/usr/bin/env bash
# Install on a worker from a trusted root-owned node bootstrap script.
set -euo pipefail
if (( EUID != 0 || $# != 1 )) || [[ $1 != /* || ! -f $1/index.json ]]; then
    echo "Usage: sudo $0 /absolute/path/to/OCI-image-directory" >&2
    exit 2
fi
printf '%s\n' "$1" >/etc/neuronsim-package-image-path
cat > /usr/local/sbin/neuronsim-prepare-package-node <<'NS_SCRIPT'
#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get -qq -o Acquire::Retries=2 update
apt-get -qy -o DPkg::Lock::Timeout=120 install podman uidmap dbus-user-session
uid=$(id -u ubuntu)
install -d -m 0700 -o ubuntu -g ubuntu /var/lib/neuronsim-package-store
cat > /etc/neuronsim-package-storage.conf <<EOF
[storage]
driver = "overlay"
graphroot = "/var/lib/neuronsim-package-store"
rootless_storage_path = "/var/lib/neuronsim-package-store"
EOF
loginctl enable-linger ubuntu
systemctl start "user@$uid.service"
read -r image </etc/neuronsim-package-image-path
digest=$(jq -r '.manifests[0].digest' "$image/index.json")
as_job_user() {
    runuser -u ubuntu -- env XDG_RUNTIME_DIR="/run/user/$uid" CONTAINERS_STORAGE_CONF=/etc/neuronsim-package-storage.conf "$@"
}
if ! as_job_user podman image exists "localhost/neuronsim-runtime@$digest"; then
    id=$(as_job_user podman pull -q "oci:$image:pilot")
    as_job_user podman tag "$id" localhost/neuronsim-runtime:pilot
fi
as_job_user podman image exists "localhost/neuronsim-runtime@$digest"
NS_SCRIPT
chmod 0755 /usr/local/sbin/neuronsim-prepare-package-node
cat > /etc/systemd/system/neuronsim-package-worker.service <<'NS_UNIT'
[Unit]
Description=Prepare node-local image for NeuronSim imported models
After=network-online.target remote-fs.target
[Service]
Type=oneshot
RemainAfterExit=yes
TimeoutStartSec=600
ExecStart=/usr/local/sbin/neuronsim-prepare-package-node
NS_UNIT
systemctl daemon-reload
