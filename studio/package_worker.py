"""Prepare packaged jobs and execute contributed code in a rootless, offline container."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile


def container(image, mounts, work, command, threads):
    if os.getuid() == 0 or not re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", image):
        raise ValueError("Packaged models require rootless Podman and a digest-pinned image")
    args = ["podman", "run", "--rm", "--pull=never", "--network=none", "--read-only",
            "--cap-drop=all", "--security-opt=no-new-privileges", "--userns=keep-id",
            "--user", f"{os.getuid()}:{os.getgid()}", "--pids-limit=512",
            "--env", "HOME=/tmp", "--env", "PYTHONDONTWRITEBYTECODE=1",
            "--env", "OPENBLAS_NUM_THREADS=1", "--env", "OMP_NUM_THREADS=1",
            "--env", "NEURON_MODULE_OPTIONS=-nogui", "--cpus", str(threads)]
    for src, dst, mode in mounts:
        args.extend(["--volume", f"{src}:{dst}:{mode}"])
    env = os.environ.copy()
    storage = Path("/etc/neuronsim-package-storage.conf")
    if storage.is_file():
        env.update(CONTAINERS_STORAGE_CONF=str(storage), XDG_RUNTIME_DIR=f"/run/user/{os.getuid()}")
    subprocess.run([*args, "--workdir", work, "--entrypoint", command[0], image, *command[1:]], check=True, env=env)


def regular_tree(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Missing regular output directory")
    for p in root.rglob("*"):
        if p.is_symlink() or not (p.is_dir() or p.is_file()) or (p.is_file() and p.stat().st_nlink != 1):
            raise ValueError("Unsupported model output file")


def library(package, image, cache, threads):
    if not package["mechanism_digest"]:
        return None
    key = hashlib.sha256(json.dumps([package["mechanism_digest"], image, platform.machine(), 1]).encode()).hexdigest()
    cache.mkdir(exist_ok=True, parents=True)
    result = cache / (key + ".so")
    with (cache / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if result.is_file():
            print("Reusing compiled mechanisms", flush=True)
            return result
        print("Compiling mechanisms with nrnivmodl", flush=True)
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            out = Path(tmp)
            container(image, [(Path(package["root"]) / "mechanisms", "/source", "ro"),
                              (out, "/build", "rw")], "/build", ["nrnivmodl", "/source"], threads)
            regular_tree(out)
            libs = list(out.glob("*/libnrnmech.so")) or list(out.glob("*/.libs/libnrnmech.so"))
            if len(libs) != 1 or not libs[0].stat().st_size:
                raise RuntimeError("Expected one compiled mechanism library")
            libs[0].replace(result)
    return result


def execute(manifest, output, threads, sweep_parent):
    from studio import worker_io
    package = manifest["package"]
    image = package["image"]
    studio = Path(__file__).resolve().parent.parent
    output.mkdir(parents=True, exist_ok=True)
    worker_io.native.prepare_inputs(json.dumps(manifest), output, sweep_parent, threads)
    print(f"Runtime revision {package['revision']}", flush=True)
    if Path("/etc/systemd/system/neuronsim-package-worker.service").is_file():
        print("Preparing the isolated worker environment", flush=True)
        subprocess.run(["sudo","-n","systemctl","start","neuronsim-package-worker.service"], check=True)
    lib = library(package, image, Path(package["cache"]), threads)
    # Only mount the individual job inputs and model; never expose the shared state directory.
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        tmp = Path(tmp)
        dst = tmp / "output"
        dst.mkdir()
        (dst / "_inputs").mkdir()
        mounts = [(studio / "studio", "/studio/studio", "ro"),
                  (studio / "target/release/libneuronsim_worker.so", "/studio/target/release/libneuronsim_worker.so", "ro"),
                  (Path(package["root"]), "/model", "ro"), (manifest["data"], "/dataset", "ro"),
                  (dst, "/results", "rw"), (output / "_inputs", "/results/_inputs", "ro")]
        if lib:
            mounts.append((lib, "/mechanism.so", "ro"))
        inside = dict(manifest, data="/dataset", model_entrypoint="/model/" + str(
            Path(package["entrypoint"]).relative_to(package["root"])))
        config = tmp / "manifest.json"
        config.write_text(json.dumps(inside))
        mounts.append((config, "/manifest.json", "ro"))
        container(image, mounts, "/studio", ["python3", "-m", "studio.package_worker", str(threads)], threads)
        results = dst / "long_protocol"
        regular_tree(results)
        if not all((results / n).is_file() for n in ("recordings.npz", "summary.json")):
            raise ValueError("Model did not produce the required replay outputs")
        results.rename(output / "long_protocol")
        versions = dst / "runtime.json"
        if versions.is_symlink() or not versions.is_file() or versions.stat().st_size > 65536:
            raise ValueError("Missing runtime version information")
        (output / "runtime.json").write_text(json.dumps({**json.loads(versions.read_text()), "image": image}))


if __name__ == "__main__":
    import importlib.util
    from studio import worker_io
    from studio.engine import write_model_summary
    from studio.model_api import ModelRun
    from studio.model_parameters import validate_overrides
    from studio.provenance import runtime_versions
    m = json.loads(Path("/manifest.json").read_text())
    entry = Path(m["model_entrypoint"])
    threads = int(sys.argv[1])
    overrides = validate_overrides(m["model_overrides"], m["model_runtime"])
    run = ModelRun(m, Path("/results"), threads, overrides, worker_io)
    worker_io.allocated_threads = threads
    if Path("/mechanism.so").is_file():
        from neuron import h
        h.nrn_load_dll("/mechanism.so")
    sys.path[:0] = [str(entry.parent), "/model"]
    spec = importlib.util.spec_from_file_location("studio_model_adapter", entry)
    adapter = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = adapter
    spec.loader.exec_module(adapter)
    adapter.simulate(run)
    write_model_summary(run.output, m, overrides)
    (run.output / "runtime.json").write_text(json.dumps(runtime_versions()))
