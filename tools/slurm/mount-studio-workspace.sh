#!/usr/bin/env bash
# ParallelCluster bootstrap action for the existing Studio NFS exports.
set -euo pipefail

if (( $# != 1 )) || [[ ! "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "Usage: $0 NFS_PRIVATE_IP" >&2
    exit 2
fi

server=$1
for kind in code datasets runs; do
    directory="/srv/neuronsim/$kind"
    export_path="$server:$directory"
    access=ro
    if [[ "$kind" == runs ]]; then access=rw; fi
    entry="$export_path $directory nfs4 $access,vers=4.1,hard,_netdev,nosuid,nodev 0 0"
    mkdir -p "$directory"
    if ! grep -Fxq "$entry" /etc/fstab; then
        if findmnt --fstab --mountpoint "$directory" >/dev/null; then
            echo "Conflicting mount entry for $directory" >&2
            exit 1
        fi
        printf '%s\n' "$entry" >> /etc/fstab
    fi
    if ! mountpoint -q "$directory"; then
        timeout 45 mount "$directory"
    fi
    test "$(findmnt -n -o SOURCE --mountpoint "$directory")" = "$export_path"
done
