"""Pass the engine's native buffers to the shared Studio Rust worker."""
import importlib.util
import json
import os
from pathlib import Path

import numpy as np


def load_native():
    default = Path(__file__).resolve().parents[1] / "target/release/libneuronsim_worker.so"
    library = Path(os.environ.get("NEURONSIM_WORKER_LIBRARY", default))
    if not library.is_file():
        raise RuntimeError(f"Missing Studio worker library {library}; build and stage the release on the worker")
    spec = importlib.util.spec_from_file_location("neuronsim_worker", library)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


native = load_native()
# Each simulation attempt runs in its own process.
allocated_threads = 1


def sampled_vectors(vectors, stride):
    rows = [v.as_numpy() for v in vectors]
    result = np.empty((len(rows), (len(rows[0]) + stride - 1) // stride), dtype=np.float64)
    native.sample_rows(rows, stride, result, allocated_threads)
    return result


def save_npz(path, **arrays):
    entries = []
    for name, array in arrays.items():
        contiguous = np.ascontiguousarray(array)
        entries.append((name, contiguous.dtype.str, contiguous.shape, memoryview(contiguous).cast("B")))
    native.save_npz(path, entries)


def recording_types():
    from neuronsim.recording import PopulationRecording

    class Population(PopulationRecording):
        def read(self, dt_ms, stride):
            voltage = sampled_vectors(self.vectors, stride)
            times = np.arange(voltage.shape[1]) * (dt_ms * stride)
            events, roots = native.sorted_events(self.spike_times.as_numpy(), self.spike_gids.as_numpy(),
                                                 self.gid_to_root)
            return times, voltage, np.asarray(events, dtype=float), np.asarray(roots, dtype=str)

        def save(self, destination, times, voltages, event_times, roots):
            save_npz(destination / "recordings.npz", time_ms=times, soma_mv=voltages,
                     root_ids=np.asarray(self.ordered), spike_times_ms=event_times, spike_root_ids=roots)

    class Branch:
        def __init__(self, cells, roots, section_names, output):
            from neuron import h

            self.owners = []
            self.vectors = []
            self._geometry_path = output
            sections = []
            for root in roots:
                owner = h.IClamp(cells[root].soma[0](0.5))
                owner.amp = owner.dur = 0.0
                self.owners.append(owner)
                for name, section in section_names[root].items():
                    centers = []
                    for segment in section:
                        self.vectors.append(h.Vector().record(owner, segment._ref_v))
                        centers.append(segment.x)
                    sections.append((root, name, section, centers))
            native.write_probe_geometry(output, roots, sections)

        @property
        def geometry(self):
            return json.loads(self._geometry_path.read_text())

        def save(self, destination, times, stride=4):
            native.save_branches(destination / "branch_recordings.npz", times,
                                 [v.as_numpy() for v in self.vectors], stride, allocated_threads)
            return {"segments": len(self.vectors), "samples": len(self.vectors) * len(times),
                    "storage_dtype": "float32",
                    "interpretation": "Visualization copies of native voltage recordings, sampled every four fixed steps"}

    return Population, Branch


def save_archive(destination, selected, times, voltages):
    save_npz(destination / "recordings.npz", time_ms=times, soma_mv=voltages, cell_ids=np.asarray(selected))
    native.save_voltage_csv(destination / "soma_voltage.csv", selected, times, voltages)
