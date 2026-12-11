#!/usr/bin/env bash
# Publish existing Studio application files from a committed Git revision.
set -euo pipefail
usage() {
    echo "Usage: $0 {check|publish} BASE_REV TARGET_REV FILE [FILE ...]"
    echo "Example: $0 check HEAD~1 HEAD web/app.js"
}
if [[ ${1:-} == --help ]]; then usage; exit 0; fi
if (( $# < 4 )) || [[ $1 != check && $1 != publish ]]; then usage >&2; exit 2; fi
mode=$1
base=$2
target=$3
shift 3
files=("$@")
repo=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
cd "$repo"
base=$(git rev-parse --verify --end-of-options "$base^{commit}")
target=$(git rev-parse --verify --end-of-options "$target^{commit}")
export AWS_PROFILE=${AWS_PROFILE:-neuronsim} AWS_REGION=${AWS_REGION:-us-east-2}
storage=${STUDIO_STORAGE_ID:-i-087ddadd23119d451}
head=${STUDIO_EXECUTOR_ID:-i-093ec31580a2f31ac}
[[ $storage =~ ^i-[0-9a-f]+$ && $head =~ ^i-[0-9a-f]+$ ]]
ssh_storage=(ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=12
    -o 'ProxyCommand=aws ssm start-session --target %h --document-name AWS-StartSSHSession --parameters portNumber=%p'
    "ubuntu@$storage")
unit=neuronsim-studio-parallelcluster
origin=${STUDIO_BACKEND_ORIGIN:-http://172.31.5.81:8770}
host=${STUDIO_HTTP_HOST:-3.145.25.169}
[[ $origin =~ ^http://[a-zA-Z0-9.:-]+$ && $host =~ ^[a-zA-Z0-9.:-]+$ ]]
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
backend=false
for file in "${files[@]}"; do
    [[ $file =~ ^(web|studio|tools/slurm)/[a-zA-Z0-9_-]+\.[a-zA-Z0-9]+$ ]] || {
        echo "Unsupported application path: $file" >&2; exit 2;
    }
    [[ $file == web/* ]] || backend=true
    mkdir -p "$stage/$(dirname "$file")"
    git show "$base:$file" > "$stage/base-file"
    git show "$target:$file" > "$stage/$file"
    digest=$(sha256sum "$stage/base-file"); echo "${digest%% *}  $file" >> "$stage/before"
    (cd "$stage" && sha256sum "$file") >> "$stage/after"
done

on_head() {
    local params id
    params=$(jq -nc --arg command "$1" '{commands:[$command]}')
    id=$(aws ssm send-command --instance-ids "$head" --document-name AWS-RunShellScript \
        --parameters "$params" --query Command.CommandId --output text)
    aws ssm wait command-executed --command-id "$id" --instance-id "$head" || {
        aws ssm get-command-invocation --command-id "$id" --instance-id "$head" --output json >&2
        return 1
    }
}
# Resolve the effective unit including release-specific systemd drop-ins.
active_root() {
    local id params
    params=$(jq -nc --arg cmd "systemctl show $unit --property=WorkingDirectory --value" '{commands:[$cmd]}')
    id=$(aws ssm send-command --instance-ids "$head" --document-name AWS-RunShellScript \
        --parameters "$params" --query Command.CommandId --output text)
    aws ssm wait command-executed --command-id "$id" --instance-id "$head" || return 1
    aws ssm get-command-invocation --command-id "$id" --instance-id "$head" \
        --query StandardOutputContent --output text
}
root=$(active_root)
[[ $root =~ ^/[a-zA-Z0-9_./-]+$ ]] || { echo "Unexpected Studio working directory" >&2; exit 1; }
check_base() {
    [[ $(active_root) == "$root" ]] || { echo "Active release changed" >&2; return 1; }
    "${ssh_storage[@]}" "cd '$root' && sha256sum -c -" < "$stage/before"
}
check_base
if [[ $mode == check ]]; then echo "Live files match $base"; exit 0; fi

remote=$("${ssh_storage[@]}" 'mktemp -d /tmp/neuronsim-release.XXXXXXXX')
[[ $remote =~ ^/tmp/neuronsim-release\.[[:alnum:]]+$ ]]
echo "Release staging and backup on storage head: $remote"
tar -C "$stage" -cf - before after "${files[@]}" | "${ssh_storage[@]}" "tar -C '$remote' -xf -"
# Serialize all releases through the same writable directory on the storage head.
lock="$root/.studio-release-lock"
"${ssh_storage[@]}" "mkdir '$lock'"
paused=false
installed=false
finish() {
    local rc=$?
    trap - EXIT
    if (( rc != 0 )) && $installed; then
        "${ssh_storage[@]}" "cd '$root' && tar -xpf '$remote/backup.tar'" || echo "Rollback failed; backup: $remote" >&2
    fi
    if $paused; then on_head "systemctl restart $unit" || rc=1; fi
    "${ssh_storage[@]}" "rmdir '$lock'" || rc=1
    rm -rf -- "$stage"
    exit "$rc"
}
trap finish EXIT
check_base
if $backend; then
    on_head "set -eu; systemctl is-active --quiet $unit; q=\$(/opt/slurm/bin/squeue -h); test -z \"\$q\""
    paused=true
    on_head "set -eu; systemctl stop $unit; q=\$(/opt/slurm/bin/squeue -h); test -z \"\$q\""
fi
"${ssh_storage[@]}" "cd '$root' && tar -cpf '$remote/backup.tar' -- ${files[*]}"
installed=true
"${ssh_storage[@]}" "bash -s -- '$root' '$remote' ${files[*]}" <<'REMOTE'
set -eu
cd "$1"
stage=$2
shift 2
(cd "$stage" && sha256sum -c after)
for file in "$@"; do
    tmp=$(mktemp "$file.release.XXXXXXXX")
    install -m "$(stat -c %a "$file")" "$stage/$file" "$tmp"
    mv -T "$tmp" "$file"
done
sha256sum -c "$stage/after"
REMOTE
if $backend; then on_head "systemctl start $unit && systemctl is-active --quiet $unit"; fi
# Compare through the trusted frontend host; allow time for NFS attribute caches.
"${ssh_storage[@]}" "bash -s -- '$root' '$origin' '$host' ${files[*]}" <<'REMOTE'
set -eu
cd "$1"
origin=$2 host=$3
shift 3
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
for file in web/app.js "$@"; do
    [[ $file == web/* ]] || continue
    path=${file#web/}
    [[ $path != index.html ]] || path=
    ok=false
    for attempt in {1..15}; do
        if curl --max-time 10 -fsS -H "Host: $host" "$origin/$path" -o "$tmp" && cmp -s "$file" "$tmp"; then ok=true; break; fi
        sleep 2
    done
    "$ok" || exit 1
done
REMOTE
paused=false
echo "Verified release $target"
