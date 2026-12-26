#!/usr/bin/env bash
set -euo pipefail
# Linux uptime supplies a monotonic clock with centisecond resolution.
read -r started _ < /proc/uptime

# The submitter creates a private directory for each attempt. Keep partial
# results separate until the runner and, where applicable, MPI merge succeed.
repo=$1
python=$2
run=$3
runner=$4
mpi_plugin=$5
shards=$6
shift 6

cd "$repo"
export NEURON_MODULE_OPTIONS=-nogui OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
export SLURM_EXPORT_ENV=ALL
work="$run/.work"
mkdir "$work"
threads=${SLURM_CPUS_PER_TASK:?missing Slurm CPU allocation}
cpu_bind=cores
if [[ "${SLURM_THREADS_PER_CORE:-}" == 1 ]]; then
    cpu_bind=threads
fi

case "$runner" in
    minnie) command=("$python" -u -m neuronsim) ;;
    l23) command=("$python" -u tools/run_l23.py) ;;
    studio-mpi)
        worker=$1
        manifest=$2
        # One coordinator in the batch allocation. It starts one srun step for all ranks.
        cd "$3"
        export STUDIO_PYTHON="$python" PYTHONUNBUFFERED=1
        ;;
    studio) command=("$python" -u "$1"); shift ;;
    *) echo "Unknown runner $runner" >&2; exit 2 ;;
esac

echo "NeuronSim started as Slurm job $SLURM_JOB_ID"
if [[ "$runner" == studio-mpi ]]; then
    "$worker" "$manifest" --output "$work/results" --slurm "$mpi_plugin"
elif [[ -n "$shards" ]]; then
    echo "Running MPI integration"
    srun --mpi="$mpi_plugin" --cpu-bind="$cpu_bind" "${command[@]}" "$@" \
        --output "$work/ranks" --threads "$threads" --mpi-shards "$shards"
    echo "Merging rank outputs"
    srun --ntasks=1 --cpus-per-task="$threads" "$python" -u -m neuronsim.merge_mpi \
        --run "$work/ranks" --output "$work/results"
else
    srun --ntasks=1 --cpu-bind="$cpu_bind" "${command[@]}" "$@" \
        --output "$work/results" --threads "$threads"
fi
if [[ "$runner" == studio || "$runner" == studio-mpi ]]; then
    echo "Studio stage: publishing"
fi

if [[ "$runner" == l23 ]]; then
    test -s "$work/results/summary.json" && test -s "$work/results/recordings.npz" || exit 1
else
    "$python" - "$work/results" <<'PY'
from pathlib import Path
import sys

results = Path(sys.argv[1])
summaries = [path for path in results.glob("*/summary.json") if not path.parent.name.startswith("_")]
if not summaries or any(
    not (summary.parent / "recordings.npz").stat().st_size for summary in summaries
):
    raise SystemExit("No complete recording sets to publish")
PY
fi
read -r finished _ < /proc/uptime
elapsed_cs=$(( 10#${finished/./} - 10#${started/./} ))
timing="$work/results/execution.json"
if [[ "$runner" == studio-mpi ]]; then
    timing="$work/results/timing.json"
fi
printf '{"elapsed_seconds": %d.%02d}\n' \
    "$((elapsed_cs / 100))" "$((elapsed_cs % 100))" > "$timing"
mv -T "$work/results" "$run/results"
echo "NeuronSim results ready"
