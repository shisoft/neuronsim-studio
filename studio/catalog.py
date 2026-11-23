"""Server-side dataset and recording access. Neuron IDs stay as strings."""
from collections import Counter, defaultdict
from functools import cached_property, lru_cache
from pathlib import Path
import csv
import json
import os
from uuid import uuid4

import numpy as np

ROOT = Path(__file__).resolve().parents[1]


def read_json(path):
    return json.loads(path.read_text())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, indent=2))
    temporary.replace(path)


def rows(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def load_settings():
    config = os.getenv("NEURONSIM_STUDIO_CONFIG")
    if config:
        return read_json(Path(config))
    engine = ROOT.parent / "NeuronSim"
    out = engine / "outputs"
    minnie = out / "NeuronSim-minnie-column.WCVsAeuu"
    l23 = Path.home() / "Downloads/neuron_10-26-2026-20261027T002512Z-1-001/neuron_10-26-2026"
    custom = out / "mech-20261122"
    return {
        "engine": str(engine), "custom_launcher": str(custom / "rerun.py"),
        "data": {"minnie": str(minnie / "data"), "l23": str(l23)},
        "reference_runs": {
            "minnie-published": str(minnie / "outputs/aberra241165_ei96_1s/long_protocol"),
            "minnie-downloaded": str(custom / "genoa/minnie/long_protocol"),
            "l23-published": str(out / "NeuronSim-l23-current.9iguVDCM/outputs/parallel32_1s"),
            "l23-downloaded": str(custom / "genoa/l23"),
        },
        "scheduler": "local", "state": str(ROOT / "outputs/studio"),
    }


class Dataset:
    def __init__(self, key, path, *, kind=None, name=None, revision=None):
        self.key, self.path = key, Path(path)
        self.kind = kind or key
        self.minnie = self.kind == "minnie"
        self.name = name or ("Minnie cortical column" if self.minnie else "Layer 2/3 archive")
        self.revision = revision or ("Wiring v943 · skeletons v661" if self.minnie else "October 2026 archive")
        self.swc = self.path / ("reconstructions/swc" if self.minnie else "SWC_L23")

    @cached_property
    def cells(self):
        if self.minnie:
            return {
                r["root_id"]: {"id": r["root_id"], "type": r["manual_cell_type"], "ei": r["ei_class"],
                               "position": [float(r[k]) for k in ("x_um", "y_um", "z_um")], "eligible": True}
                for r in rows(self.path / "column/nodes.csv")
            }
        result = {}
        for path in sorted(self.swc.glob("*.swc")):
            points = np.loadtxt(path, usecols=(1, 2, 3, 4, 5), ndmin=2)
            soma = points[points[:, 0] == 1][0, 1:4]
            result[path.stem] = {"id": path.stem, "type": "L2/3", "ei": "",
                                 "position": soma.tolist(), "eligible": bool((points[:, 4] > 0).all())}
        return result

    @cached_property
    def connectivity(self):
        path = self.path / ("column/edges.csv" if self.minnie else "L23_all.csv")
        incoming, outgoing = defaultdict(Counter), defaultdict(Counter)
        for row in rows(path):
            pre, post = row["pre_pt_root_id"], row["post_pt_root_id"]
            if pre in self.cells and post in self.cells:
                count = int(row.get("n_syn", 1))
                incoming[post][pre] += count
                outgoing[pre][post] += count
        return incoming, outgoing

    def payload(self):
        incoming, outgoing = self.connectivity
        items = [{**cell, "incoming": incoming[cell["id"]].total(), "outgoing": outgoing[cell["id"]].total()}
                 for cell in self.cells.values()]
        return {"id": self.key, "name": self.name, "revision": self.revision, "kind": self.kind, "cells": items}

    def inspect(self, root):
        cell = self.cells[root]
        path = self.swc / f"{root}.swc"
        raw = np.loadtxt(path, ndmin=2)
        ids = {int(row[0]): i for i, row in enumerate(raw)}
        incoming, outgoing = self.connectivity
        def partners(items):
            return [{"id": peer, "count": count, "type": self.cells[peer]["type"]}
                    for peer, count in items.most_common(75)]
        return {**cell, "points": raw[:, 2:5].tolist(), "types": raw[:, 1].astype(int).tolist(),
                "parents": [ids.get(int(parent), -1) for parent in raw[:, 6]],
                "incoming": partners(incoming[root]), "outgoing": partners(outgoing[root])}


class Recording:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.summary = read_json(self.folder / "summary.json")
        with np.load(self.folder / "recordings.npz", allow_pickle=False) as archive:
            self.t = archive["time_ms"]
            self.v = archive["soma_mv"]
            key = "root_ids" if "root_ids" in archive else "cell_ids"
            self.ids = archive[key].astype(str).tolist()
            if "spike_root_ids" in archive:
                events = defaultdict(list)
                for root, time in zip(archive["spike_root_ids"], archive["spike_times_ms"], strict=True):
                    events[str(root)].append(float(time))
                self.events = events
            else:
                self.events = read_json(self.folder / "soma_spikes.json")
        self.index = {root: idx for idx, root in enumerate(self.ids)}

    @cached_property
    def branches(self):
        file = self.folder / "branch_recordings.npz"
        if not file.is_file():
            return None
        geometry = read_json(self.folder.parent / "branch_geometry.json")
        with np.load(file, allow_pickle=False) as archive:
            return geometry, archive["segment_mv"]

    @cached_property
    def branch_ranges(self):
        index = self.folder / "branch_index.json"
        return read_json(index)["row_ranges"] if index.is_file() else {}

    @cached_property
    def branch_voltage(self):
        return np.load(self.folder / "branch_voltage.npy", mmap_mode="r", allow_pickle=False)

    def branch_rows(self, root):
        if root in self.branch_ranges:
            return read_json(self.folder.parent / "branch_geometry" / f"{root}.json")["rows"]
        if self.branches:
            return [row for row in self.branches[0]["rows"] if row["root_id"] == root]
        return []

    @cached_property
    def population_branches(self):
        """Sample display geometry uniformly in recorded row order within each cell."""
        indices, lines = [], []
        for root, (start, stop) in self.branch_ranges.items():
            rows = self.branch_rows(root)
            for row in np.linspace(0, stop - start - 1, min(stop - start, 8), dtype=int):
                points = rows[row]["points_um"]
                indices.append(start + row)
                lines.append([points[0], points[-1]])
        return np.asarray(indices, dtype=int), lines

    @cached_property
    def spike_events(self):
        return sorted((time, root) for root, times in self.events.items() for time in times)

    @cached_property
    def spike_times(self):
        return np.asarray([time for time, _ in self.spike_events])

    def overview(self):
        cap = 35000
        events = self.spike_events
        step = max(1, (len(events) + cap - 1) // cap)
        stimulus = self.summary.get("stimulus", {})
        if self.branch_ranges:
            branch_roots, branch_format = list(self.branch_ranges), "npy"
        elif self.branches:
            branch_roots, branch_format = self.branches[0]["roots"], "npz"
        else:
            branch_roots, branch_format = [], None
        return {"ids": self.ids, "duration": float(self.t[-1]), "samples": len(self.t), "stimulus": stimulus,
                "counts": {root: len(self.events.get(root, ())) for root in self.ids},
                "first": {root: times[0] for root, times in self.events.items() if times},
                "events": events[::step], "events_decimated": step > 1,
                "branches": branch_roots, "branch_format": branch_format,
                "branch_segments": self.summary.get("branch_recording", {}).get("segments")}

    def trace(self, root):
        if root not in self.index:
            return {"recorded": False}
        stride = max(1, len(self.t) // 1600)
        data = self.v[self.index[root]]
        # Keep extrema from each interval so brief peaks remain visible.
        use = sorted({0, len(self.t)-1} | {
            offset + int(index)
            for offset in range(0, len(data), stride)
            for index in (data[offset:offset+stride].argmin(), data[offset:offset+stride].argmax())
        })
        return {"recorded": True, "t": self.t[use].round(5).tolist(),
                "v": data[use].round(3).tolist(), "spikes": list(self.events.get(root, ()))}

    def frames(self, time, root, count=1, step=1, population=False):
        start = min(max(0, int(np.searchsorted(self.t, time, side="left"))), len(self.t)-1)
        indices = np.minimum(start + np.arange(count) * step, len(self.t)-1)
        times = self.t[indices]
        starts = self.spike_times.searchsorted(times - 1)
        stops = self.spike_times.searchsorted(times + 1e-9, side="right")
        result = {"times": times.round(5).tolist(),
                  "soma": self.v[:, indices].T.round(2).tolist(),
                  "recent_spikes": [list(dict.fromkeys(root for _, root in self.spike_events[a:b]))
                                    for a, b in zip(starts, stops, strict=True)]}
        if population and self.branch_ranges:
            selected, _ = self.population_branches
            values = self.branch_voltage[np.ix_(selected, indices)]
        elif root in self.branch_ranges:
            start_row, end_row = self.branch_ranges[root]
            values = self.branch_voltage[start_row:end_row, indices]
        elif self.branches and root in self.branches[0]["roots"]:
            geometry, voltage = self.branches
            selected = [i for i, row in enumerate(geometry["rows"]) if row["root_id"] == root]
            values = voltage[np.ix_(selected, indices)]
        else:
            values = None
        if values is not None:
            result["branch"] = values.T.astype(float).round(2).tolist()
        return result


@lru_cache(maxsize=2)
def recording(folder):
    return Recording(folder)
