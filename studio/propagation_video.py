"""Bridge live NEURON sections and voltage pointers to the Rust video worker."""
from contextlib import nullcontext
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from tempfile import TemporaryDirectory


if __package__:
    from .worker_io import native
else:
    from worker_io import native


class VoltageCapture:
    def __init__(self, h, pc, cells, recording, protocol, settings, work, count, renderer, threads):
        self.h, self.pc = h, pc
        self.cells, self.roots = cells, recording.ordered
        interval = settings.dt_ms * settings.record_stride
        last = round(protocol.duration_ms / interval)
        stride = max(1, math.ceil(last / 1200))
        indices = list(range(0, last + 1, stride))
        if indices[-1] != last:
            indices.append(last)
        self.times = [i * interval for i in indices]
        self.work, self.count = work, count
        self.renderer, self.threads = renderer, threads
        self.captured = 0
        self.duration_ms = protocol.duration_ms
        self.solve_started = None
        self.last_report = None
        self.samples = None
        self.soma_rows = {}

    def __getattr__(self, name):
        return getattr(self.pc, name)

    def prepare(self):
        required = len(self.times) * self.count * 4
        if int(self.pc.nhost()) > 1:
            required = self.pc.allreduce(required, 1)
        if required > shutil.disk_usage(self.work).free:
            raise RuntimeError(f"Propagation video needs {required / 2**30:.1f} GiB of scratch space")
        self.pointers = self.h.PtrVector(self.count)
        self.buffer = self.h.Vector(self.count)
        def bind(path):
            return native.bind_sections(path, self.roots, self.cells.section_names,
                                        self.pointers, self.count)

        if self.threads == 1 or int(self.pc.nhost()) > 1:
            self.soma_rows = bind(self.work / "sections.bin")
        else:
            # Only the simulator touches live voltage pointers. The bounded OS pipe
            # feeds immutable vertex snapshots to Rust as subsequent cells are bound.
            print(f"Preparing video geometry with {self.threads} allocated CPUs", flush=True)
            command = [self.renderer, "--prepare", str(self.count),
                       self.work / "projected.bin", str(self.threads - 1)]
            with subprocess.Popen(command, stdin=subprocess.PIPE) as worker:
                try:
                    self.soma_rows = bind(Path(f"/proc/self/fd/{worker.stdin.fileno()}"))
                finally:
                    worker.stdin.close()
                if worker.wait() != 0:
                    raise RuntimeError("Rust video geometry preparation failed")
        self.samples = native.CaptureStream(self.work / "voltage.f32", self.count, len(self.times))

    def psolve(self, stop):
        if self.samples is None:
            self.prepare()
        while self.captured < len(self.times):
            time_ms = self.times[self.captured]
            if time_ms > stop + 1e-8:
                break
            if time_ms > float(self.h.t) + 1e-8:
                if self.solve_started is None:
                    self.solve_started = self.last_report = time.monotonic()
                    if int(self.pc.id()) == 0:
                        print("Studio stage: integrating", flush=True)
                        print(f"Integrating first {time_ms:g} ms of {self.duration_ms:g} ms", flush=True)
                self.pc.psolve(time_ms)
                now = time.monotonic()
                if int(self.pc.id()) == 0 and (self.captured == 1 or now - self.last_report >= 10):
                    print(f"long_protocol: {time_ms:g}/{self.duration_ms:g} ms; "
                          f"solve {now - self.solve_started:.2f} s", flush=True)
                    self.last_report = now
            if abs(float(self.h.t) - time_ms) > 1e-7:
                raise RuntimeError("Propagation voltage could not be sampled at the requested time")
            self.pointers.gather(self.buffer)
            self.samples.append(self.buffer.as_numpy())
            self.captured += 1
        if stop > float(self.h.t) + 1e-8:
            self.pc.psolve(stop)


def install(simulation, output, settings, spec):
    run = simulation.run_protocol
    shared = Path(__file__).resolve().parents[1] / "target/release/neuronsim-video"
    renderer = os.environ.get("NEURONSIM_VIDEO_RENDERER") or (
        str(shared) if shared.is_file() else shutil.which("neuronsim-video"))
    if not renderer:
        raise RuntimeError("Install the neuronsim-video Rust executable on the worker")
    env = os.environ.copy()
    env["NEURONSIM_ENGINE_PREFIX"] = sys.prefix
    scratch_root = os.environ.get("NEURONSIM_MPI_CAPTURE")
    if not scratch_root:
        subprocess.run([renderer, "--check"], env=env, check=True)

    def handle_term(signum, _frame):
        raise SystemExit(128 + signum)

    def run_with_video(h, pc, protocol, folder, shared, column, cells, contacts,
                       partition, clamps, recording, branches, first):
        old_signal = signal.signal(signal.SIGTERM, handle_term)
        try:
            if scratch_root:
                directory = Path(scratch_root) / output.name
                directory.mkdir()
                scratch_dir = nullcontext(directory)
            else:
                scratch_dir = TemporaryDirectory(prefix=".video-", dir=output)
            with scratch_dir as scratch:
                work = Path(scratch)
                capture = VoltageCapture(h, pc, cells, recording, protocol, settings, work, shared["segments"],
                                         renderer, shared["threads"])
                try:
                    run(h, capture, protocol, folder, shared, column, cells, contacts,
                        partition, clamps, recording, branches, first)
                    if capture.samples is None:
                        raise RuntimeError("Missing propagation recording")
                    capture.samples.finish()
                finally:
                    capture.samples = None
                somas = {root: {"compartment": capture.soma_rows[root],
                                "position": [float(column.lookup[root][axis]) for axis in ("x_um", "y_um", "z_um")]}
                         for root in capture.roots}
                manifest = dict(times=capture.times, compartments=capture.count, somas=somas,
                                targets=list(protocol.cells), onset=protocol.onset_ms, pulse=protocol.pulse_ms)
                if spec.get("field_v_m"):
                    manifest["field_v_m"] = spec["field_v_m"]
                    if spec["stimulate"]:
                        manifest.update(field_onset=spec["field_onset"], field_pulse=spec["field_pulse"])
                    else:
                        manifest["targets"] = []
                (work / "capture.json").write_text(json.dumps(manifest, allow_nan=False))
                if scratch_root:
                    return  # The Rust coordinator renders once after all ranks exit.
                print("Studio stage: rendering", flush=True)
                subprocess.run([renderer, work, folder / protocol.label, str(shared["threads"])],
                               env=env, check=True)
        finally:
            signal.signal(signal.SIGTERM, old_signal)

    simulation.run_protocol = run_with_video
