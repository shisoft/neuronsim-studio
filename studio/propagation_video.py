"""Bridge live NEURON sections and voltage pointers to the Rust video worker."""
import json
import math
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory

import numpy as np


class VoltageCapture:
    def __init__(self, h, pc, cells, recording, protocol, settings, work, count):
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
        self.captured = 0
        self.samples = None
        self.soma_rows = {}

    def __getattr__(self, name):
        return getattr(self.pc, name)

    def prepare(self):
        required = len(self.times) * self.count * 4
        if required > shutil.disk_usage(self.work).free:
            raise RuntimeError(f"Propagation video needs {required / 2**30:.1f} GiB of scratch space")
        self.pointers = self.h.PtrVector(self.count)
        self.buffer = self.h.Vector(self.count)
        index = 0
        with (self.work / "sections.bin").open("wb") as geometry:
            for cell_index, root in enumerate(self.roots, 1):
                for name, section in self.cells.section_names[root].items():
                    for position, segment in enumerate(section):
                        self.pointers.pset(index + position, segment._ref_v)
                    if name == "soma_0":
                        self.soma_rows[root] = index + section.nseg // 2
                    geometry.write(struct.pack("<II", section.nseg, section.n3d()))
                    points = [(section.arc3d(i), section.x3d(i), section.y3d(i), section.z3d(i))
                              for i in range(section.n3d())]
                    geometry.write(np.asarray(points, dtype="<f8").tobytes())
                    index += section.nseg
                if cell_index % 250 == 0:
                    print(f"Prepared video geometry for {cell_index:,}/{len(self.roots):,} skeletons", flush=True)
        if index != self.count or self.soma_rows.keys() != set(self.roots):
            raise RuntimeError("The propagation recorder did not cover the simulated network")
        self.samples = (self.work / "voltage.f32").open("wb")

    def psolve(self, stop):
        if self.samples is None:
            self.prepare()
        while self.captured < len(self.times):
            time_ms = self.times[self.captured]
            if time_ms > stop + 1e-8:
                break
            if time_ms > float(self.h.t) + 1e-8:
                self.pc.psolve(time_ms)
            if abs(float(self.h.t) - time_ms) > 1e-7:
                raise RuntimeError("Propagation voltage could not be sampled at the requested time")
            self.pointers.gather(self.buffer)
            self.samples.write(self.buffer.as_numpy().astype("<f4"))
            self.captured += 1
        if stop > float(self.h.t) + 1e-8:
            self.pc.psolve(stop)


def install(simulation, output, settings):
    run = simulation.run_protocol
    shared = Path(__file__).resolve().parents[1] / "target/release/neuronsim-video"
    renderer = os.environ.get("NEURONSIM_VIDEO_RENDERER") or (
        str(shared) if shared.is_file() else shutil.which("neuronsim-video"))
    if not renderer:
        raise RuntimeError("Install the neuronsim-video Rust executable on the worker")
    env = os.environ.copy()
    env["NEURONSIM_ENGINE_PREFIX"] = sys.prefix
    subprocess.run([renderer, "--check"], env=env, check=True)

    def handle_term(signum, _frame):
        raise SystemExit(128 + signum)

    def run_with_video(h, pc, protocol, folder, shared, column, cells, contacts,
                       partition, clamps, recording, branches, first):
        old_signal = signal.signal(signal.SIGTERM, handle_term)
        try:
            with TemporaryDirectory(prefix=".video-", dir=output) as scratch:
                work = Path(scratch)
                capture = VoltageCapture(h, pc, cells, recording, protocol, settings, work, shared["segments"])
                try:
                    run(h, capture, protocol, folder, shared, column, cells, contacts,
                        partition, clamps, recording, branches, first)
                finally:
                    if capture.samples is not None:
                        capture.samples.close()
                if capture.captured != len(capture.times):
                    raise RuntimeError("The propagation recording is incomplete")
                somas = {root: {"compartment": capture.soma_rows[root],
                                "position": [float(column.lookup[root][axis]) for axis in ("x_um", "y_um", "z_um")]}
                         for root in capture.roots}
                manifest = dict(times=capture.times, compartments=capture.count, somas=somas,
                                targets=list(protocol.cells), onset=protocol.onset_ms, pulse=protocol.pulse_ms)
                (work / "capture.json").write_text(json.dumps(manifest, allow_nan=False))
                print("Studio stage: rendering", flush=True)
                subprocess.run([renderer, work, folder / protocol.label], env=env, check=True)
        finally:
            signal.signal(signal.SIGTERM, old_signal)

    simulation.run_protocol = run_with_video
