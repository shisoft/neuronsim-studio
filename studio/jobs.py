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
import uuid

from .catalog import ROOT, read_json


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(value, indent=2))
    tmp.replace(path)


def bounded(value, low, high, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


class Jobs:
    def __init__(self, settings, datasets):
        self.settings, self.datasets = settings, datasets
        self.root = Path(settings["state"]).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.scheduler = settings.get("scheduler", "local")
        if self.scheduler not in {"local", "slurm"}:
            raise ValueError("scheduler must be local or slurm")
        self.lock = RLock()
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.processes = {}
        if self.scheduler == "local":
            for path in self.root.glob("*/state.json"):
                state = read_json(path)
                if state["state"] in {"QUEUED", "RUNNING"}:
                    write(path, {"state": "INTERRUPTED", "detail": "Local worker restarted"})

    def validate(self, spec):
        if not isinstance(spec, dict):
            raise ValueError("An experiment must be an object")
        key = spec.get("dataset")
        if not isinstance(key, str) or key not in self.datasets:
            raise ValueError("Choose a dataset")
        data = self.datasets[key]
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
        if len(groups["branches"]) > 8 or (key == "l23" and (len(groups["stimulate"]) != 1 or groups["branches"])):
            raise ValueError("L2/3 supports one stimulus target and soma recording. Minnie supports up to eight branch probes.")
        model = spec.get("model")
        if model not in ("published", "downloaded"):
            raise ValueError("Choose a model")
        if model == "downloaded" and not Path(self.settings.get("custom_launcher") or "/nonexistent").is_file():
            raise ValueError("The downloaded mechanism profile is unavailable on this host")
        duration = bounded(spec.get("duration"), 1, 1000, "Duration")
        if abs(round(duration * 10) - duration * 10) > 1e-9:
            raise ValueError("Duration must align with the 0.1 ms recording grid")
        threads = bounded(spec.get("threads", 4), 1, self.settings.get("max_threads", 16), "Threads")
        if int(threads) != threads:
            raise ValueError("Threads must be a whole number")
        onset = bounded(spec.get("onset", 0), 0, duration, "Stimulus onset") if key == "minnie" else 0
        pulse = bounded(spec.get("pulse", 1), 0.025, duration, "Pulse duration") if key == "minnie" else 1
        if onset + pulse > duration + 1e-9:
            raise ValueError("The stimulus pulse extends past the simulation")
        return {"dataset": key, "model": model, **groups, "duration": duration,
                "onset": onset, "pulse": pulse, "threads": int(threads),
                "amplitude": bounded(spec.get("amplitude"), -5, 5, "Current"),
                "weight": bounded(spec.get("weight"), 0, 1, "Synaptic conductance")}

    def estimate(self, spec):
        data = self.datasets[spec["dataset"]]
        use = set(spec["simulate"])
        incoming, outgoing = data.connectivity
        inside = sum(n for root in use for peer, n in outgoing[root].items() if peer in use)
        cin = sum(n for root in use for peer, n in incoming[root].items() if peer not in use)
        cout = sum(n for root in use for peer, n in outgoing[root].items() if peer not in use)
        return {"retained": inside, "incoming_cut": cin, "outgoing_cut": cout}

    def launch(self, spec):
        experiment = self.validate(spec)
        key = uuid.uuid4().hex
        base = self.root / key
        data = self.datasets[experiment["dataset"]]
        engine = Path(self.settings["engine"]).resolve()
        files = ([data.path / "column/nodes.csv", data.path / "column/edges.csv",
                  data.path / "reconstructions/manifest.json"] if data.minnie else
                 [data.path / "L23_all.csv", *(data.swc / f"{rid}.swc" for rid in experiment["simulate"])])
        model_dir = (Path(self.settings["custom_launcher"]).parent if experiment["model"] == "downloaded"
                     else engine / "vendor/aberra2018")
        model_files = list((model_dir / "mechanisms").glob("*.mod"))
        if experiment["model"] == "downloaded":
            model_files.extend([Path(self.settings["custom_launcher"]), model_dir / "cell_no_field.py"])
        else:
            model_files.extend([model_dir / "SOURCE_MANIFEST.json",
                                model_dir / "cells/L4_LBC_cACint209_1/biophysics.hoc"])
        manifest = {"id": key, "created": datetime.now(timezone.utc).isoformat(),
                    "engine": str(engine), "experiment": experiment, "dataset_revision": data.revision,
                    "data": str(data.path), "custom_launcher": self.settings.get("custom_launcher"),
                    "input_sha256": {str(path.relative_to(data.path)): hashlib.sha256(path.read_bytes()).hexdigest()
                                     for path in files},
                    "model_sha256": {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                                     for path in model_files},
                    "topology": self.estimate(experiment), "dt_ms": 0.025, "record_interval_ms": 0.1}
        write(base / "manifest.json", manifest)
        write(base / "state.json", {"state": "QUEUED"})
        if self.scheduler == "slurm":
            spec = manifest["experiment"]
            try:
                self.adapter("submit", base, "--repo", str(engine), "--runner", "studio",
                             "--partition", self.settings.get("partition", "neuronsim"),
                             "--cpus", str(spec["threads"]), "--memory", self.settings.get("memory", "12G"),
                             "--time", self.settings.get("time", "00:30:00"), "--",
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
                write(path, {"state": "COMPLETED"})
        except OSError as error:
            with self.lock:
                if read_json(path)["state"] != "CANCELLED":
                    write(path, {"state": "FAILED", "detail": str(error)})

    def base(self, key):
        if not re.fullmatch(r"[0-9a-f]{32}", key) or not (self.root / key / "manifest.json").is_file():
            raise KeyError("Unknown run")
        return self.root / key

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
