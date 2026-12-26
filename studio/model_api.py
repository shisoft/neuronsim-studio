"""Studio's Python model contract. Each worker process runs one attempt."""
from contextlib import contextmanager
from dataclasses import dataclass
import math
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class ParallelRun:
    rank: int
    ranks: int
    pc: object
    gids: dict[str, int]
    owners: dict[str, int]
    inputs: Path
    contacts: int


@dataclass(frozen=True)
class ModelRun:
    manifest: dict
    output: Path
    threads: int
    overrides: dict
    io: object  # studio.worker_io, backed by the Rust worker extension
    parallel: ParallelRun | None = None

    @property
    def local_ids(self):
        ctx = self.parallel
        return tuple(root for root in self.experiment["simulate"]
                     if ctx is None or ctx.owners[root] == ctx.rank)

    @property
    def experiment(self):
        return self.manifest["experiment"]

    @property
    def runtime(self):
        return self.manifest.get("model_runtime", self.experiment["model"])

    @property
    def dataset_kind(self):
        return self.manifest.get("dataset_kind", self.experiment["dataset"])

    @property
    def prepared_dataset(self):
        if self.parallel:
            return self.parallel.inputs
        return self.output / "_inputs"

    @property
    def results(self):
        return self.output / "long_protocol"

    def selected_morphologies(self):
        """Yield (cell ID, SWC path) in the requested cell order."""
        data = Path(self.manifest["data"])
        folder = {"minnie": data / "reconstructions/swc", "l23": data / "SWC_L23",
                  "cortical-archive": data / "swc"}[self.dataset_kind]
        for cell_id in self.local_ids:
            yield cell_id, folder / f"{cell_id}.swc"

    @contextmanager
    def record(self, cells, *, pc):
        """Capture fixed-step soma traces and registered NEURON spike sources."""
        from neuron import h

        dt = float(h.dt)
        interval = self.manifest["record_interval_ms"]
        stride = round(interval / dt)
        if stride < 1 or not math.isclose(stride * dt, interval):
            raise ValueError("Recording interval must be a multiple of NEURON's fixed step")
        population, _ = self.io.recording_types()
        recording = population(h, pc, cells)
        yield
        times, voltage, events, sources = recording.read(dt, stride)
        self.save_population(recording.ordered, times, voltage, events, sources)

    def save_population(self, cell_ids, time_ms, soma_mv, spike_times_ms, spike_cell_ids):
        """Publish population arrays in Studio replay order; spikes are model events."""
        import numpy as np

        ids = tuple(cell_ids)
        times = np.asarray(time_ms, dtype=float)
        voltage = np.asarray(soma_mv)
        events = np.asarray(spike_times_ms, dtype=float)
        sources = tuple(spike_cell_ids)
        selected = set(self.local_ids)
        if len(ids) != len(selected) or set(ids) != selected:
            raise ValueError("Recording rows must cover the selected cells exactly once")
        if times.ndim != 1 or not len(times) or voltage.shape != (len(ids), len(times)):
            raise ValueError("Expected one voltage row per cell and one column per sample")
        if events.shape != (len(sources),) or not selected.issuperset(sources):
            raise ValueError("Each spike must have a time and a selected cell ID")
        if not np.isfinite(times).all() or (np.diff(times) <= 0).any():
            raise ValueError("Sample times must be finite and increasing")
        if voltage.dtype not in (np.float32, np.float64):
            voltage = voltage.astype(np.float64)
        if not np.isfinite(voltage).all() or not np.isfinite(events).all():
            raise ValueError("Voltages and spike times must be finite")
        self.results.mkdir(exist_ok=True)
        self.io.save_npz(self.results / "recordings.npz", time_ms=times, soma_mv=voltage,
                         root_ids=np.asarray(ids, dtype=str), spike_times_ms=events,
                         spike_root_ids=np.asarray(sources, dtype=str))

    def save_summary(self, **fields):
        import json

        self.results.mkdir(exist_ok=True)
        (self.results / "summary.json").write_text(json.dumps(fields, indent=2) + "\n")


class Model(Protocol):
    def simulate(self, run: ModelRun) -> None:
        """Run the model and write replay artifacts before returning."""
        ...
