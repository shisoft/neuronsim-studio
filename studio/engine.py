"""Run a resolved Studio experiment using the installed NeuronSim engine."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import sys

# The Slurm entry point executes this file by path. Expose the same public
# studio.model_api import to adapters as a package-based local invocation.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from studio.model_api import Model, ModelRun
from studio.model_parameters import validate_overrides
from studio.provenance import runtime_versions


def write_model_summary(output, manifest, overrides):
    summary_path = output / "long_protocol/summary.json"
    summary = json.loads(summary_path.read_text())
    summary["studio_model"] = {"name": manifest.get("model_name"), "revision": manifest.get("model_revision"),
                               "runtime": manifest.get("model_runtime"), "overrides": overrides}
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")


def run(manifest, output, threads, sweep_parent=None):
    print("Studio stage: preparing", flush=True)
    output.mkdir(parents=True, exist_ok=True)
    os.environ.update(NEURON_MODULE_OPTIONS="-nogui", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
    if manifest.get("package"):
        from studio.package_worker import execute
        return execute(manifest, output, threads, sweep_parent)
    from studio import worker_io
    engine = Path(manifest["engine"])
    sys.path[:0] = [str(engine), str(engine / "tools")]
    versions = output / ".runtime.json.tmp"
    versions.write_text(json.dumps(runtime_versions(), indent=2) + "\n")
    versions.rename(output / "runtime.json")
    worker_io.allocated_threads = threads
    worker_io.native.prepare_inputs(json.dumps(manifest), output, sweep_parent, threads)
    dispatch(manifest, output, threads, worker_io)


def dispatch(manifest, output, threads, worker_io, parallel=None):
    spec = manifest["experiment"]
    runtime = manifest.get("model_runtime", spec["model"])
    overrides = validate_overrides(manifest.get("model_overrides", {}), runtime)
    run_context = ModelRun(manifest, output, threads, overrides, worker_io, parallel)
    # Jobs saved before entrypoints were explicit retain their original dispatch.
    entry = manifest.get("model_entrypoint")
    if entry is None:
        if manifest.get("model_interface") == "python-v1":
            entry = manifest["custom_launcher"]
        else:
            entry = "studio/point_models.py" if runtime in ("hh", "lif") else "studio/morphology_model.py"
    launcher = Path(entry)
    adapter: Model
    if entry in ("studio/point_models.py", "studio/morphology_model.py"):
        adapter = importlib.import_module("studio." + launcher.stem)
    else:
        sys.path.insert(0, str(launcher.parent))
        module_spec = importlib.util.spec_from_file_location("studio_model_adapter", launcher)
        adapter = importlib.util.module_from_spec(module_spec)
        sys.modules[module_spec.name] = adapter
        module_spec.loader.exec_module(adapter)
    adapter.simulate(run_context)
    write_model_summary(output, manifest, overrides)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--threads", type=int, required=True)
    options = parser.parse_args()
    run(json.loads(options.manifest.read_text()), options.output.resolve(), options.threads,
        options.manifest.resolve().parent.parent)
