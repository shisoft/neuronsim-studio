"""Exercise HTTP -> sbatch -> Rust -> NEURON -> replay without a live Slurm controller."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.request import Request, urlopen

from mpi_contract import CELLS, ROOT
from server_contract import fake_slurm, put


def exercise(binary, engine, data, profile):
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        commands = fake_slurm(root)
        # Verify the exact step flags, then replace only the missing scheduler with MPICH.
        put(commands / "srun", """#!/bin/bash
set -eu
test "$1" = --mpi=pmi2
test "$2" = --kill-on-bad-exit=1
test "$3" = --nodes=1
test "$4" = --ntasks="$SLURM_NTASKS"
test "$5" = --cpus-per-task="$SLURM_CPUS_PER_TASK"
test "$6" = --cpu-bind=cores
ranks=$SLURM_NTASKS
shift 6
unset SLURM_NTASKS SLURM_JOB_ID SLURM_CPUS_PER_TASK SLURM_JOB_NUM_NODES
exec mpiexec -n "$ranks" "$@"
""")
        (commands / "srun").chmod(0o755)
        state = root / "runs"
        scheduler = root / "scheduler"
        config = root / "studio.json"
        put(config, dict(engine=str(engine), state=str(state), data={"minnie": str(data)},
                         model_runtimes={"downloaded": {"entrypoint": "studio/morphology_model.py",
                                                        "profile": str(profile)}},
                         scheduler="slurm", mpi_plugin="pmi2", max_threads=16,
                         worker_path=str(binary.with_name("neuronsim-worker"))))
        env = dict(os.environ, PATH=str(commands) + os.pathsep + os.environ["PATH"],
                   NEURONSIM_STUDIO_CONFIG=str(config), SCHEDULER_STATE=str(scheduler))
        process = subprocess.Popen([binary, "--port", "0"], cwd=ROOT, env=env,
                                   stdout=subprocess.PIPE, text=True)
        try:
            base = process.stdout.readline().strip().split()[-1] + "/api/"

            def api(path, payload=None):
                body = json.dumps(payload).encode() if payload is not None else None
                with urlopen(Request(base + path, body, {"Content-Type": "application/json"}), timeout=30) as r:
                    return json.load(r)

            for vector in (None, [60, -80, 0], [0, 0, 0], [0, 40, 0], "baseline"):
                combined = vector == [0, 40, 0]
                baseline = vector == "baseline"
                if baseline:
                    vector = None
                field = vector is not None
                spec = dict(dataset="minnie", model="downloaded", simulate=CELLS,
                            stimulate=[] if field else [CELLS[9]], branches=CELLS[:2],
                            duration=3, onset=0.5, pulse=2, weight=0.001, amplitude=0 if field else 1,
                            propagation_video=field, execution={"mode": "auto", "total_cpus": 8})
                if field:
                    spec["field_v_m"] = vector
                if combined:
                    spec.update(stimulate=[CELLS[9]], amplitude=1, field_onset=1, field_pulse=1)
                if baseline:
                    spec.update(stimulate=[], amplitude=0, baseline=True)
                plan = api("estimate", spec)["layout"]
                ranks, threads = (8, 1) if field else (2, 4)
                assert (plan["ranks"], plan["threads_per_rank"]) == (ranks, threads)
                put(scheduler, "PENDING|Resources\n")
                queued = api("runs", spec)
                assert queued["state"] == "PENDING", queued
                assert api("runs/" + queued["id"] + "/cancel", {})["state"] == "CANCELLED"
                put(scheduler, "PENDING|Resources\n")
                run = api("runs", spec)
                prefix = "runs/" + run["id"] + "/"
                attempt = state / run["id"] / "slurm"
                args = json.loads((attempt / "submission.json").read_text())["command"]
                assert "--nodes=1" in args and f"--ntasks={ranks}" in args
                assert f"--cpus-per-task={threads}" in args and "studio-mpi" in args
                assert not any(arg.startswith("--time=") for arg in args)
                script = next(i for i, arg in enumerate(args) if arg.endswith(".sbatch"))
                put(scheduler, "RUNNING|None\n")
                assert api(prefix + "status")["state"] == "RUNNING"
                allocation = dict(env, SLURM_JOB_ID="1234", SLURM_JOB_NUM_NODES="1",
                                  SLURM_NTASKS=str(ranks), SLURM_CPUS_PER_TASK=str(threads))
                with (attempt / "slurm.out").open("w") as log:
                    subprocess.run(["bash", *args[script:]], cwd=attempt, env=allocation,
                                   stdout=log, check=True, timeout=120)
                # Exercise recovery for MPI output when Slurm no longer has the job.
                put(scheduler, "" if vector == [0, 0, 0] else "COMPLETED|None\n")
                result = api(prefix + "status")
                assert result["state"] == "COMPLETED" and result["elapsed_seconds"] > 0, result
                assert "Studio stage: aggregating" in api(prefix + "logs")["log"]
                assert api(prefix + "summary.json")["execution"] == plan
                overview = api(prefix + "overview")
                assert overview["ids"] == sorted(CELLS) and overview["branches"] == CELLS[:2]
                if field:
                    assert overview["stimulus"]["field_v_m"] == vector
                    assert overview["propagation_video"]["frames"] == 31
                if combined:
                    stimulus = overview["stimulus"]
                    assert stimulus["cells"] == [CELLS[9]] and stimulus["amplitude_na"] == 1
                    assert (stimulus["onset_ms"], stimulus["duration_ms"]) == (0.5, 2)
                    assert (stimulus["field_onset_ms"], stimulus["field_duration_ms"]) == (1, 1)
                if baseline:
                    assert not overview["stimulus"]["cells"]
                print(f"Passed {ranks} × {threads} Slurm simulation and HTTP replay")
        finally:
            process.terminate()
            process.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("binary", "engine", "data", "profile"):
        parser.add_argument(name, type=lambda s: Path(s).resolve())
    exercise(**vars(parser.parse_args()))
