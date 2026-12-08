#!/usr/bin/env bash
# Install as ec2-resume and ec2-suspend on the Slurm controller.
set -euo pipefail

case ${0##*/} in
    ec2-resume) action=start-instances; result=StartingInstances; retry_seconds=240 ;;
    ec2-suspend) action=stop-instances; result=StoppingInstances; retry_seconds=60 ;;
    *) echo "Use the ec2-resume or ec2-suspend entry point" >&2; exit 2 ;;
esac

source /etc/slurm/aws-worker.conf
if [[ "${1:-}" != "$worker_node" || ! "$worker_instance" =~ ^i-[0-9a-f]+$ || -z "$aws_region" ]]; then
    echo "Invalid EC2 worker configuration or Slurm node list: ${1:-}" >&2
    exit 2
fi

# The controller's instance role supplies credentials. A resume requested
# during an EC2 shutdown retries until the instance can be started again.
deadline=$((SECONDS + retry_seconds))
while :; do
    if state=$(/usr/local/bin/aws --no-cli-pager --region "$aws_region" \
        --cli-connect-timeout 5 --cli-read-timeout 10 ec2 "$action" \
        --instance-ids "$worker_instance" --query "$result[0].CurrentState.Name" --output text 2>&1); then
        logger -t neuronsim-ec2-power -- "$worker_node $worker_instance $action: $state"
        exit 0
    fi
    case $state in
        *IncorrectInstanceState*|*InsufficientInstanceCapacity*)
            if (( SECONDS < deadline )); then sleep 5; continue; fi ;;
    esac
    logger -t neuronsim-ec2-power -- "$worker_node $worker_instance $action failed: $state"
    echo "$state" >&2
    exit 1
done
