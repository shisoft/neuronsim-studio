"""Submit and manage single-node NeuronSim attempts with Slurm."""

import argparse
from collections import deque
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata

DEFAULT_ENGINE = Path(__file__).resolve().parents[3] / "NeuronSim"
BATCH = Path(__file__).with_name("neuronsim.sbatch").resolve()


def slurm(*arguments, check=True):
    return subprocess.run(
        arguments, text=True, capture_output=True, check=check, timeout=30,
    )


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def submit(options, runner_args):
    run = options.run.resolve()
    repo = options.repo.resolve()
    if not (repo / "neuronsim" / "__init__.py").is_file():
        raise ValueError(f"NeuronSim checkout does not exist at {repo}")
    python = (options.python or repo / ".venv/bin/python").absolute()
    if not python.is_file():
        raise ValueError(f"Python interpreter does not exist at {python}")
    if options.tasks < 1 or options.cpus < 1:
        raise ValueError("Task count and CPUs per task must be positive")
    for word in runner_args:
        flag = word.split("=", 1)[0]
        if flag.startswith("--") and any(
            managed.startswith(flag) for managed in ("--output", "--threads", "--mpi-shards")
        ):
            raise ValueError(f"Slurm manages runner argument {flag}")
    shards = options.mpi_shards.resolve() if options.mpi_shards else None
    if shards:
        if options.runner != "minnie" or not options.mpi_plugin:
            raise ValueError("MPI requires the Minnie runner and an explicit srun MPI plugin")
        manifest = json.loads((shards / "manifest.json").read_text())
        if manifest["ranks"] != options.tasks:
            raise ValueError("Requested Slurm tasks must equal the prepared shard count")
        if any(word.startswith("--branch") for word in runner_args):
            raise ValueError("The MPI runner does not support branch recording")
    elif options.runner == "studio-mpi":
        if options.tasks < 2 or not re.fullmatch(r"[A-Za-z0-9_-]+", options.mpi_plugin or ""):
            raise ValueError("Studio MPI requires multiple ranks and a Slurm MPI plugin")
        if len(runner_args) != 3:
            raise ValueError("Expected Studio worker, manifest and checkout paths")
        layout = json.loads(Path(runner_args[1]).read_text())["experiment"]["layout"]
        if (layout["ranks"], layout["threads_per_rank"]) != (options.tasks, options.cpus):
            raise ValueError("Slurm request disagrees with the Studio execution plan")
    elif options.tasks != 1 or options.mpi_plugin:
        raise ValueError("Multiple tasks and an MPI plugin require prepared MPI shards")

    # A unique attempt path prevents retries or concurrent submits from
    # silently launching a second Slurm job for the same attempt.
    if "%" in str(run):
        raise ValueError("Attempt paths cannot contain Slurm filename format markers (%)")
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    label = unicodedata.normalize("NFKD", options.job_name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", label).strip("-")[:46] or "neuronsim"
    attempt_name = slug + "-" + hashlib.sha256(str(run).encode()).hexdigest()[:16]
    command = [
        "sbatch", "--parsable", "--nodes=1", f"--ntasks={options.tasks}",
        f"--cpus-per-task={options.cpus}", f"--mem={options.memory}",
        "--no-requeue", "--open-mode=append", "--wait-all-nodes=1",
        f"--job-name={attempt_name}", f"--partition={options.partition}",
        f"--chdir={run}", f"--output={run / 'slurm.out'}", f"--error={run / 'slurm.err'}",
    ]
    if options.time is not None:
        command.append(f"--time={options.time}")
    if options.one_thread_per_core:
        command.append("--threads-per-core=1")
    if options.account:
        command.append(f"--account={options.account}")
    command += [
        str(BATCH), str(repo), str(python), str(run), options.runner,
        options.mpi_plugin or "", str(shards) if shards else "", *runner_args,
    ]
    request = {"submitted_at": datetime.now(timezone.utc).isoformat(),
               "runner": options.runner, "job_name": attempt_name, "command": command}
    write_json(run / "submission.json", request)
    receipt = slurm(*command)
    match = re.fullmatch(r"(\d+)(?:;([^\s;]+))?", receipt.stdout.strip())
    if not match:
        raise ValueError(f"Could not parse Slurm submission receipt: {receipt.stdout.strip()}")
    job = {"job_id": match[1], "cluster": match[2], "attempt": str(run),
           "namespace": os.environ.get("NEURONSIM_SLURM_NAMESPACE", "legacy")}
    write_json(run / "job.json", job)
    return job


def published_recording(run, job):
    # The batch script writes elapsed time last and atomically renames .work/results.
    # Only trust the final directory of this exact, namespace-checked attempt.
    from zipfile import BadZipFile, ZipFile

    if job.get("attempt") != str(run):
        return False
    results = run / "results"
    protocol = results / "long_protocol"
    try:
        timing = results / "timing.json"
        if not timing.exists():  # single-process jobs store elapsed time in execution.json
            timing = results / "execution.json"
        elapsed = json.loads(timing.read_text())["elapsed_seconds"]
        if type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0:
            return False
        summary = json.loads((protocol / "summary.json").read_text())
        if not isinstance(summary, dict) or not summary:
            return False
        # Inspect the archive directory without inflating potentially large matrices.
        with ZipFile(protocol / "recordings.npz") as archive:
            names = {f.filename for f in archive.infolist() if f.file_size}
        return {"time_ms.npy", "soma_mv.npy"} <= names and bool({"root_ids.npy", "cell_ids.npy"} & names)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, BadZipFile):
        return False


def status(run, job):
    job_id = job["job_id"]
    queue = slurm("squeue", "--noheader", f"--jobs={job_id}", "--format=%T|%r", check=False)
    if queue.returncode == 0 and queue.stdout.strip():
        state, _, reason = queue.stdout.strip().partition("|")
        result = {"slurm_state": state, "reason": reason, "source": "squeue"}
    else:
        controller = slurm("scontrol", "--oneliner", "show", "job", job_id, check=False)
        fields = dict(re.findall(r"(?:^|\s)(JobState|Reason|ExitCode)=(\S+)", controller.stdout))
        if controller.returncode == 0 and "JobState" in fields:
            result = {"slurm_state": fields["JobState"], "reason": fields.get("Reason"),
                      "exit_code": fields.get("ExitCode"), "source": "scontrol"}
        else:
            try:
                accounting = slurm(
                    "sacct", "--allocations", "--noheader", "--parsable2", f"--jobs={job_id}",
                    "--format=JobIDRaw,State%64,ExitCode", check=False,
                )
            except FileNotFoundError:
                accounting = None
            result = {"slurm_state": "UNKNOWN", "source": None}
            if accounting is not None and accounting.returncode == 0:
                for line in accounting.stdout.splitlines():
                    row = line.split("|")
                    if len(row) == 3 and row[0] == job_id:
                        result = {"slurm_state": row[1], "exit_code": row[2], "source": "sacct"}
                        break
    if result["slurm_state"] == "UNKNOWN" and published_recording(run, job):
        result = {"slurm_state": "COMPLETED", "source": "publication",
                  "reason": "Recovered from published recordings after Slurm history became unavailable"}
    return {**job, **result, "results_ready": (run / "results").is_dir()}


def main():
    # A separate delimiter keeps Slurm options and runner options unambiguous.
    args = sys.argv[1:]
    runner_args = []
    if "--" in args:
        separator = args.index("--")
        args, runner_args = args[:separator], args[separator + 1:]

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    launch = commands.add_parser("submit")
    for command in (launch, *(commands.add_parser(name) for name in ("status", "cancel", "logs"))):
        command.add_argument("run", type=Path, help="Unique run attempt directory")
    launch.add_argument("--runner", choices=("minnie", "l23", "studio", "studio-mpi"), required=True)
    launch.add_argument("--repo", type=Path, default=DEFAULT_ENGINE, help="NeuronSim checkout (defaults to sibling NeuronSim)")
    launch.add_argument("--python", type=Path, help="Defaults to the checkout’s .venv/bin/python")
    launch.add_argument("--partition", default="neuronsim")
    launch.add_argument("--account")
    launch.add_argument("--cpus", type=int, default=4)
    launch.add_argument("--job-name", default="neuronsim", help="Label for the Slurm allocation")
    launch.add_argument("--one-thread-per-core", action="store_true", help="Allocate one hardware thread per physical core")
    launch.add_argument("--tasks", type=int, default=1)
    launch.add_argument("--memory", default="4G")
    launch.add_argument("--time", help="Override the partition's default wall time")
    launch.add_argument("--mpi-shards", type=Path)
    launch.add_argument("--mpi-plugin", help="MPI plugin reported by srun --mpi=list")
    options = parser.parse_args(args)

    try:
        if options.command == "submit":
            result = submit(options, runner_args)
        else:
            if runner_args:
                raise ValueError("Runner arguments are only accepted by submit")
            run = options.run.resolve()
            job = json.loads((run / "job.json").read_text())
            job_id = job["job_id"]
            if not re.fullmatch(r"\d+", job_id):
                raise ValueError("Invalid Slurm job ID in receipt")
            if options.command in {"status", "cancel"} and (
                job.get("namespace", "legacy") != os.environ.get("NEURONSIM_SLURM_NAMESPACE", "legacy")
            ):
                raise ValueError("This job belongs to a different Slurm deployment")
            if options.command == "status":
                result = status(run, job)
            elif options.command == "cancel":
                slurm("scancel", job_id)
                result = {**job, "cancel_requested": True}
            else:
                result = {}
                for stream in ("out", "err"):
                    try:
                        with (run / f"slurm.{stream}").open(errors="replace") as log:
                            result[stream] = "".join(deque(log, maxlen=100))
                    except FileNotFoundError:
                        result[stream] = ""
        print(json.dumps(result))
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"{error.cmd[0]}: {error.stderr.strip() or error}\n")
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
