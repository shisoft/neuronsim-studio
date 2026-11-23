"""Durable experiment manifests and local or Slurm-backed execution."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import uuid

from .catalog import ROOT, read_json, write
from .point_models import POINT_MODELS


def bounded(value, low, high, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


class Jobs:
    def __init__(self, settings, registry):
        self.settings, self.registry, self.datasets = settings, registry, registry.datasets
        self.root = Path(settings["state"]).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.scheduler = settings.get("scheduler", "local")
        if self.scheduler not in {"local", "slurm"}:
            raise ValueError("scheduler must be local or slurm")
        self.lock = RLock()
        self.compartment_locks = {}
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.processes = {}
        if self.scheduler == "local":
            for path in self.root.glob("*/state.json"):
                state = read_json(path)
                if state["state"] in {"QUEUED", "RUNNING"}:
                    write(path, {"state": "INTERRUPTED", "detail": "Local worker restarted"})

    def defaults(self, kind):
        minnie = kind == "minnie"
        model = next((key for key, entry in self.registry.entries["models"].items()
                      if not entry["archived"] and self.registry.available(entry["runtime"])), "")
        return {
            "model": model, "duration": 25, "onset": 5 if minnie else 0,
            "pulse": 10 if minnie else 1, "amplitude": 0.5 if minnie else 1,
            "weight": 0.01, "threads": self.settings.get("max_threads", 16),
        }

    def automatic_name(self, data, spec, model, defaults):
        def number_text(value):
            return str(int(value)) if value == int(value) else str(value)

        changes = [
            f"{label} {number_text(spec[key])} {units}".rstrip()
            for key, label, units in (
                ("duration", "duration", "ms"), ("amplitude", "current", "nA"),
                ("onset", "onset", "ms"), ("pulse", "pulse", "ms"),
                ("weight", "synapse", "µS"), ("threads", "threads", ""),
            )
            if spec[key] != defaults[key]
        ]
        if spec["model"] != defaults["model"]:
            changes.append(f"model {model['name']} ({model['revision']})")
        if spec["compartments_per_cell"] is not None:
            changes.append(f"{spec['compartments_per_cell']} compartments/cell")
        for group, label, count in (
            ("simulate", "cells", sum(cell["eligible"] for cell in data.cells.values())),
            ("stimulate", "targets", 1),
            ("branches", "branch probes", int(data.minnie and model["runtime"] not in POINT_MODELS)),
        ):
            if len(spec[group]) != count:
                changes.append(f"{len(spec[group])} {label}")
        return " · ".join([data.name, *(changes or ["Default settings"])])

    def validate(self, spec):
        if not isinstance(spec, dict):
            raise ValueError("An experiment must be an object")
        key = spec.get("dataset")
        if not isinstance(key, str) or key not in self.datasets:
            raise ValueError("Choose a dataset")
        data = self.datasets[key]
        if self.registry.entries["datasets"][key]["archived"]:
            raise ValueError("Restore the dataset revision before starting a new experiment")
        groups = {}
        for name in ("simulate", "stimulate", "branches"):
            ids = spec.get(name, [])
            if not isinstance(ids, list) or not all(isinstance(root, str) and root in data.cells for root in ids):
                raise ValueError(f"{name} must contain exact dataset cell IDs")
            if len(ids) != len(set(ids)):
                raise ValueError(f"{name} contains duplicate cell IDs")
            groups[name] = ids
        roots = set(groups["simulate"])
        if not roots or any(not data.cells[root]["eligible"] for root in roots):
            raise ValueError("Select at least one usable simulation cell")
        if not groups["stimulate"] or not set(groups["stimulate"] + groups["branches"]).issubset(roots):
            raise ValueError("Stimulus targets and recording sites must belong to the simulated network")
        if len(groups["branches"]) > 8 or (not data.minnie and (len(groups["stimulate"]) != 1 or groups["branches"])):
            raise ValueError("L2/3 supports one stimulus target and soma recording. Minnie supports up to eight branch probes.")
        model = spec.get("model")
        model_entry, _ = self.registry.model(model)
        runtime = model_entry["runtime"]
        if runtime in POINT_MODELS and groups["branches"]:
            raise ValueError("Single-compartment models record soma voltage and spikes")
        compartment_target = spec.get("compartments_per_cell")
        if compartment_target is not None:
            if runtime in POINT_MODELS:
                raise ValueError("This model uses one compartment per cell")
            compartment_target = bounded(compartment_target, 1, 2**31 - 1, "Compartments per cell")
            if int(compartment_target) != compartment_target:
                raise ValueError("Enter a positive whole number for compartments per cell")
            compartment_target = int(compartment_target)
        defaults = self.defaults(data.kind)
        duration = bounded(spec.get("duration"), 1, 1000, "Duration")
        if abs(round(duration * 10) - duration * 10) > 1e-9:
            raise ValueError("Duration must align with the 0.1 ms recording grid")
        max_threads = 1 if runtime == "lif" else defaults["threads"]
        threads = bounded(spec.get("threads", max_threads), 1, max_threads, "Threads")
        if int(threads) != threads:
            raise ValueError("Threads must be a whole number")
        onset = bounded(spec.get("onset", 0), 0, duration, "Stimulus onset") if data.minnie else 0
        pulse = bounded(spec.get("pulse", 1), 0.025, duration, "Pulse duration") if data.minnie else 1
        if onset + pulse > duration + 1e-9:
            raise ValueError("The stimulus pulse extends past the simulation")
        name = spec.get("name", "")
        if not isinstance(name, str):
            raise ValueError("Job name must be text")
        name = name.strip()
        if len(name) > 80 or (name and not name.isprintable()):
            raise ValueError("Job name must be printable and at most 80 characters")
        resolved = {"dataset": key, "model": model, **groups, "duration": duration,
                    "onset": onset, "pulse": pulse, "threads": int(threads),
                    "compartments_per_cell": compartment_target,
                    "amplitude": bounded(spec.get("amplitude"), -5, 5, "Current"),
                    "weight": bounded(spec.get("weight"), 0, 1, "Synaptic conductance")}
        return {**resolved, "name": name or self.automatic_name(data, resolved, model_entry, defaults),
                "name_source": "custom" if name else "auto"}

    def estimate(self, spec):
        data = self.datasets[spec["dataset"]]
        use = set(spec["simulate"])
        incoming, outgoing = data.connectivity
        if len(use) == len(data.cells):
            return {"retained": sum(counts.total() for counts in outgoing.values()),
                    "incoming_cut": 0, "outgoing_cut": 0}
        inside = sum(n for root in use for peer, n in outgoing[root].items() if peer in use)
        cin = sum(n for root in use for peer, n in incoming[root].items() if peer not in use)
        cout = sum(n for root in use for peer, n in outgoing[root].items() if peer not in use)
        return {"retained": inside, "incoming_cut": cin, "outgoing_cut": cout}

    def native_compartment_defaults(self, body):
        if not isinstance(body, dict) or not isinstance(body.get("dataset"), str):
            raise ValueError("Choose a dataset")
        data = self.datasets[body["dataset"]]
        roots = body.get("cells")
        if not isinstance(roots, list) or not roots or not all(
            isinstance(root, str) and root in data.cells and data.cells[root]["eligible"] for root in roots
        ) or len(roots) != len(set(roots)):
            raise ValueError("Choose usable cells from the dataset")
        # Avoid importing tens of thousands of SWCs just to preview a default.
        sampled = len(roots) > 2048
        if sampled:
            ordered = sorted(roots)
            roots = [ordered[i * (len(ordered) - 1) // 63] for i in range(64)]
        engine = Path(self.settings["engine"]).resolve()
        python = engine / ".venv/bin/python"
        cache = self.root / "compartment-defaults" / f"{data.key}.json"
        paths = {root: data.swc / f"{root}.swc" for root in roots}
        signatures = {root: [path.stat().st_size, path.stat().st_mtime_ns]
                      for root, path in paths.items()}
        source = (engine / "neuronsim/cell.py").stat()
        version = [source.st_size, source.st_mtime_ns]
        with self.lock:
            lock = self.compartment_locks.setdefault(data.key, RLock())
        with lock:
            snapshot = read_json(cache) if cache.is_file() else {}
            cached = snapshot["cells"] if snapshot.get("version") == version else {}
            missing = [root for root in roots if cached.get(root, {}).get("geometry") != signatures[root]]
            if missing:
                with TemporaryDirectory() as directory:
                    output = Path(directory) / "counts.json"
                    process = subprocess.run(
                        [str(python), str(ROOT / "studio/compartment_defaults.py"), str(engine), str(output)],
                        input=json.dumps([str(paths[root]) for root in missing]),
                        capture_output=True, text=True, timeout=300,
                        env={**os.environ, "NEURON_MODULE_OPTIONS": "-nogui",
                             "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
                    )
                    if process.returncode:
                        raise RuntimeError("Could not measure native compartment counts")
                    measured = read_json(output)
                for root in missing:
                    cached[root] = {"geometry": signatures[root], "count": measured[root]}
                write(cache, {"version": version, "cells": cached})
            counts = [cached[root]["count"] for root in roots]
        return {"average": round(sum(counts) / len(counts)), "min": min(counts), "max": max(counts),
                **({"sample_size": len(counts)} if sampled else {})}

    def launch(self, spec):
        experiment = self.validate(spec)
        key = uuid.uuid4().hex
        base = self.root / key
        data = self.datasets[experiment["dataset"]]
        engine = Path(self.settings["engine"]).resolve()
        model, runtime = self.registry.model(experiment["model"])
        launcher = runtime["launcher"]
        files = [data.swc / f"{rid}.swc" for rid in experiment["simulate"]]
        if data.minnie:
            files += [data.path / "column" / name for name in ("nodes.csv", "edges.csv", "summary.json")]
            files.append(data.path / "reconstructions/manifest.json")
        else:
            files.append(data.path / "L23_all.csv")
        _, model_sources, model_libraries = self.registry.runtime_files(model["runtime"])
        model_files = model_sources + model_libraries
        if experiment["compartments_per_cell"] is not None:
            model_files.append(ROOT / "studio/engine.py")
        manifest = {"id": key, "created": datetime.now(timezone.utc).isoformat(),
                    "engine": str(engine), "experiment": experiment, "dataset_revision": data.revision,
                    "data": str(data.path), "dataset_kind": data.kind, "dataset_name": data.name,
                    "custom_launcher": launcher, "model_runtime": model["runtime"],
                    "model_name": model["name"], "model_revision": model["revision"],
                    "model_overrides": model.get("overrides", {}),
                    "input_sha256": {str(path.relative_to(data.path)): hashlib.sha256(path.read_bytes()).hexdigest()
                                     for path in files},
                    "model_sha256": {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                                     for path in model_files},
                    "topology": self.estimate(experiment), "dt_ms": 0.025, "record_interval_ms": 0.1}
        write(base / "manifest.json", manifest)
        write(base / "state.json", {"state": "QUEUED"})
        if self.scheduler == "slurm":
            spec = manifest["experiment"]
            walltime = self.settings.get("time")
            try:
                self.adapter("submit", base, "--repo", str(engine), "--runner", "studio",
                             "--partition", self.settings.get("partition", "neuronsim"),
                             "--cpus", str(spec["threads"]), "--job-name", spec["name"],
                             *(["--one-thread-per-core"] if self.settings.get("physical_cores_only") else []),
                             "--memory", self.settings.get("memory", "12G"),
                             *(["--time", str(walltime)] if walltime is not None else []), "--",
                             str(ROOT / "studio/engine.py"), str(base / "manifest.json"))
            except RuntimeError as error:
                write(base / "state.json", {"state": "SUBMISSION_UNKNOWN", "detail": str(error)})
        else:
            self.worker.submit(self.run_local, base, experiment["threads"])
        return self.info(key)

    def adapter(self, operation, base, *args):
        # The CLI owns a separate attempt directory beside the Studio manifest.
        receipt = base / "slurm"
        result = subprocess.run([sys.executable, str(ROOT / "tools/slurm/jobs.py"), operation,
                                 str(receipt), *args], capture_output=True, text=True, timeout=35)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Slurm command failed")
        return json.loads(result.stdout)

    def run_local(self, base, threads):
        path = base / "state.json"
        work = base / ".work"
        manifest = read_json(base / "manifest.json")
        python = Path(manifest["engine"]) / ".venv/bin/python"
        try:
            with (base / "local.log").open("w") as log:
                with self.lock:
                    if read_json(path)["state"] == "CANCELLED":
                        return
                    started = time.monotonic()
                    child = subprocess.Popen(
                        [str(python), "-u", str(ROOT / "studio/engine.py"), str(base / "manifest.json"),
                         "--output", str(work), "--threads", str(threads)],
                        stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                    )
                    self.processes[base.name] = child
                    write(path, {"state": "RUNNING"})
                code = child.wait()
            with self.lock:
                self.processes.pop(base.name, None)
                if read_json(path)["state"] == "CANCELLED":
                    return
                ready = work / "long_protocol"
                if code or not all((ready / name).is_file() for name in ("summary.json", "recordings.npz")):
                    write(path, {"state": "FAILED", "detail": f"Engine exited with status {code}. See the job log."})
                    return
                work.rename(base / "results")
                write(path, {"state": "COMPLETED", "elapsed_seconds": time.monotonic() - started})
        except OSError as error:
            with self.lock:
                if read_json(path)["state"] != "CANCELLED":
                    write(path, {"state": "FAILED", "detail": str(error)})

    def base(self, key):
        if not re.fullmatch(r"[0-9a-f]{32}", key) or not (self.root / key / "manifest.json").is_file():
            raise KeyError("Unknown run")
        return self.root / key

    def completed_timing(self, base):
        slurm = self.scheduler == "slurm"
        timing = base / "slurm/results/execution.json"
        if slurm and timing.is_file():
            return read_json(timing)

        # Older attempts did not store execution timing. The worker/scheduler
        # opened the log at startup, and its final write preceded completion.
        log = base / ("slurm/slurm.out" if slurm else "local.log")
        try:
            ended = log.stat().st_mtime
            stat = subprocess.run(["stat", "--format=%w", "--", str(log)],
                                  capture_output=True, text=True, check=True, timeout=2)
            started = datetime.fromisoformat(stat.stdout.strip()).timestamp()
        except (OSError, subprocess.SubprocessError, ValueError):
            return {}
        if started <= ended:
            return {"elapsed_seconds": ended - started, "elapsed_estimated": True}
        return {}

    def info(self, key):
        base = self.base(key)
        meta = read_json(base / "manifest.json")
        state = read_json(base / "state.json")
        if self.scheduler == "slurm" and (base / "slurm/job.json").is_file():
            if state["state"] not in {"COMPLETED", "CANCELLED", "FAILED", "TIMEOUT", "OUT_OF_MEMORY"}:
                try:
                    info = self.adapter("status", base)
                    state = {"state": info["slurm_state"], "job_id": info["job_id"],
                             "detail": info.get("reason") or ""}
                    if state["state"] in {"COMPLETED", "CANCELLED", "FAILED", "TIMEOUT", "OUT_OF_MEMORY"}:
                        if state["state"] == "COMPLETED" and not info["results_ready"]:
                            state.update(state="FAILED", detail="Slurm finished without published recordings")
                        write(base / "state.json", state)
                except (RuntimeError, subprocess.TimeoutExpired) as error:
                    state = {"state": "UNKNOWN", "detail": str(error)}
        if state["state"] == "COMPLETED":
            updates = {}
            if "elapsed_seconds" not in state:
                updates.update(self.completed_timing(base))
            if meta["experiment"].get("compartments_per_cell") and "compartment_counts" not in state:
                results = base / ("slurm/results" if self.scheduler == "slurm" else "results")
                summary_path = results / "long_protocol/summary.json"
                if summary_path.is_file():
                    counts = read_json(summary_path).get("compartment_counts")
                    if counts:
                        updates["compartment_counts"] = counts
            if updates:
                state.update(updates)
                write(base / "state.json", state)
        info = {**meta, **state, "source": self.scheduler}
        return {k: v for k, v in info.items() if k not in {"engine", "data", "custom_launcher", "input_sha256", "model_sha256"}}

    def log(self, key):
        base = self.base(key)
        paths = [base / "slurm/slurm.out", base / "slurm/slurm.err"] if self.scheduler == "slurm" else [base / "local.log"]
        text = ""
        for file in paths:
            if file.is_file():
                with file.open("rb") as stream:
                    stream.seek(max(0, file.stat().st_size - 12000))
                    text += stream.read().decode(errors="replace")
        return text

    def cancel(self, key):
        base = self.base(key)
        if self.scheduler == "slurm":
            self.adapter("cancel", base)
        else:
            with self.lock:
                path = base / "state.json"
                if read_json(path)["state"] not in {"RUNNING", "QUEUED"}:
                    raise ValueError("This run is no longer active")
                write(path, {"state": "CANCELLED"})
                process = self.processes.get(key)
                if process:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
        return self.info(key)

    def folder(self, key):
        base = self.base(key)
        if self.info(key)["state"] != "COMPLETED":
            raise ValueError("This run has no completed results")
        prefix = base / ("slurm/results" if self.scheduler == "slurm" else "results")
        return prefix / "long_protocol"
