"""Server-side dataset and recording access. Neuron IDs stay as strings."""
from collections import Counter, defaultdict
from contextlib import closing
from functools import cached_property, lru_cache
from pathlib import Path
import csv
import gzip
import json
import math
import os
import sqlite3
from uuid import uuid4

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
CORTICAL_ARCHIVE = "cortical-archive"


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
        if self.kind == CORTICAL_ARCHIVE:
            self.swc = self.path / "swc"
        self.contacts = self.path / ("contacts.csv" if self.kind == CORTICAL_ARCHIVE else "L23_all.csv")

    @cached_property
    def cells(self):
        if self.minnie:
            return {
                r["root_id"]: {"id": r["root_id"], "type": r["manual_cell_type"], "ei": r["ei_class"],
                               "position": [float(r[k]) for k in ("x_um", "y_um", "z_um")], "eligible": True}
                for r in rows(self.path / "column/nodes.csv")
            }
        labels = {}
        if self.kind == CORTICAL_ARCHIVE:
            labels = {r["root_id"]: (r["cell_type"], r["ei_class"]) for r in rows(self.path / "cells.csv")}
        result = {}
        for path in sorted(self.swc.glob("*.swc")):
            points = np.loadtxt(path, usecols=(1, 2, 3, 4, 5), ndmin=2)
            soma = points[points[:, 0] == 1][0, 1:4]
            cell_type, ei = labels[path.stem] if self.kind == CORTICAL_ARCHIVE else ("L2/3", "")
            result[path.stem] = {"id": path.stem, "type": cell_type, "ei": ei,
                                 "position": soma.tolist(), "eligible": bool((points[:, 4] > 0).all())}
        return result

    @cached_property
    def connectivity(self):
        path = self.path / "column/edges.csv" if self.minnie else self.contacts
        incoming, outgoing = defaultdict(Counter), defaultdict(Counter)
        for row in rows(path):
            pre, post = row["pre_pt_root_id"], row["post_pt_root_id"]
            if pre in self.cells and post in self.cells:
                count = int(row.get("n_syn", 1))
                incoming[post][pre] += count
                outgoing[pre][post] += count
        return incoming, outgoing

    @property
    def index_path(self):
        path = self.path / ".studio-index/dataset.sqlite3"
        return path if self.minnie and path.is_file() else None

    @cached_property
    def storage_size(self):
        """Count logical file bytes once for this prepared dataset revision."""
        index = self.path / ".studio-index"
        try:
            reported = read_json(index / "size-report.json").get("source_bytes")
            if type(reported) is not int or reported < 0:
                reported = None
        except (OSError, ValueError, AttributeError):
            reported = None
        if not self.path.is_dir():
            return None

        def files_size(root, skip=None):
            def raise_error(error):
                raise error

            total = 0
            for folder, dirs, files in os.walk(root, onerror=raise_error):
                if skip in dirs and Path(folder) == root:
                    dirs.remove(skip)
                total += sum((Path(folder) / name).stat().st_size for name in files)
            return total

        try:
            data_bytes = reported if reported is not None else files_size(self.path, index.name)
            index_bytes = files_size(index) if index.is_dir() else 0
        except OSError:
            return None
        return {"data_bytes": data_bytes, "index_bytes": index_bytes}

    def open_index(self):
        path = self.index_path.resolve()
        if not path.is_relative_to(self.path.resolve()):
            raise ValueError("Dataset index must be inside its dataset directory")
        return closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True))

    def validate_connectivity(self):
        if not self.index_path:
            self.connectivity
            return
        summary = read_json(self.path / "column/summary.json")
        with self.open_index() as db:
            if db.execute("PRAGMA user_version").fetchone() != (1,):
                raise ValueError("Unsupported dataset index format")
            roots = {root for root, in db.execute("SELECT root_id FROM cells")}
            if roots != self.cells.keys():
                raise ValueError("Index and dataset have different cell IDs")
            pairs, contacts = db.execute("SELECT count(*), sum(n_syn) FROM edges").fetchone()
            if (pairs, contacts) != (summary["internal_directed_pairs"], summary["internal_anatomical_synapses"]):
                raise ValueError("Index and dataset have different connectivity totals")

    @cached_property
    def degrees(self):
        if not self.index_path:
            return tuple({key: counts.total() for key, counts in direction.items()}
                         for direction in self.connectivity)
        with self.open_index() as db:
            if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='degrees'").fetchone():
                entries = db.execute("SELECT c.root_id, d.incoming, d.outgoing FROM degrees d JOIN cells c USING (cell_key)")
                incoming, outgoing = {}, {}
                for root, inc, out in entries:
                    incoming[root], outgoing[root] = inc, out
                return incoming, outgoing
            return tuple(dict(db.execute(
                f"SELECT c.root_id, d.total FROM (SELECT {side}_key AS cell_key, sum(n_syn) AS total "
                f"FROM edges GROUP BY {side}_key) d JOIN cells c USING (cell_key)"))
                for side in ("post", "pre"))

    def topology(self, roots):
        incoming, outgoing = self.degrees
        if len(roots) == len(self.cells):
            return {"retained": sum(outgoing.values()), "incoming_cut": 0, "outgoing_cut": 0}
        if self.index_path:
            with self.open_index() as db:
                db.execute("CREATE TEMP TABLE selected(cell_key INTEGER PRIMARY KEY)")
                db.executemany("INSERT INTO selected SELECT cell_key FROM cells WHERE root_id = ?",
                               ((root,) for root in roots))
                inside, = db.execute(
                    "SELECT coalesce(sum(n_syn), 0) FROM selected s "
                    "CROSS JOIN edges e ON e.pre_key = s.cell_key "
                    "WHERE e.post_key IN (SELECT cell_key FROM selected)").fetchone()
        else:
            inside = sum(n for root in roots for peer, n in self.connectivity[1][root].items() if peer in roots)
        return {"retained": inside,
                "incoming_cut": sum(incoming.get(root, 0) for root in roots) - inside,
                "outgoing_cut": sum(outgoing.get(root, 0) for root in roots) - inside}

    def payload(self):
        incoming, outgoing = self.degrees
        items = [{**cell, "incoming": incoming.get(cell["id"], 0), "outgoing": outgoing.get(cell["id"], 0)}
                 for cell in self.cells.values()]
        return {"id": self.key, "name": self.name, "revision": self.revision, "kind": self.kind, "cells": items}

    @lru_cache(maxsize=4096)
    def skeleton_outline(self, root):
        """Trace representative SWC paths for the zoomed-out population view."""
        if root not in self.cells:
            raise KeyError("Unknown cell")
        path = self.swc / f"{root}.swc"
        if not path.is_file():
            return []
        raw = np.loadtxt(path, usecols=(0, 2, 3, 4, 6), ndmin=2)
        if len(raw) < 2:
            return []
        ids = raw[:, 0].astype(int)
        parents = dict(zip(ids, raw[:, 4].astype(int)))
        positions = raw[:, 1:4]
        # Extremes along axes and diagonals preserve the arbor's spatial reach.
        tips = set()
        for direction in ((1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 1),
                          (1, 1, -1), (1, -1, 1), (-1, 1, 1)):
            projection = np.sum(positions * direction, axis=1)
            tips.update((ids[projection.argmin()], ids[projection.argmax()]))
        index = dict(zip(ids, range(len(ids))))
        paths = []
        for tip in sorted(tips):
            chain = []
            seen = set()
            while tip in index and tip not in seen:
                seen.add(tip)
                chain.append(index[tip])
                tip = parents[tip]
            if len(chain) > 1:
                points = positions[chain]
                lengths = np.r_[0., np.linalg.norm(np.diff(points, axis=0), axis=1).cumsum()]
                samples = np.linspace(0, lengths[-1], min(len(chain), 24))
                keep = np.unique(np.searchsorted(lengths, samples))
                if len(keep) > 1:
                    paths.append(points[keep].round(2).tolist())
        return paths

    def inspect(self, root):
        cell = self.cells[root]
        path = self.swc / f"{root}.swc"
        raw = np.loadtxt(path, ndmin=2)
        ids = {int(row[0]): i for i, row in enumerate(raw)}
        def partners(items):
            return [{"id": peer, "count": count, "type": self.cells[peer]["type"]}
                    for peer, count in items]
        if self.index_path:
            with self.open_index() as db:
                incoming, outgoing = (partners(db.execute(
                    f"SELECT p.root_id, e.n_syn FROM edges e JOIN cells p ON p.cell_key = e.{peer}_key "
                    f"WHERE e.{side}_key = (SELECT cell_key FROM cells WHERE root_id = ?) "
                    "ORDER BY e.n_syn DESC, p.root_id LIMIT 75", (root,)))
                    for side, peer in (("post", "pre"), ("pre", "post")))
        else:
            incoming, outgoing = (partners(direction[root].most_common(75)) for direction in self.connectivity)
        return {**cell, "points": raw[:, 2:5].tolist(), "types": raw[:, 1].astype(int).tolist(),
                "parents": [ids.get(int(parent), -1) for parent in raw[:, 6]],
                "incoming": incoming, "outgoing": outgoing}

    @cached_property
    def synapse_locations(self):
        """Index anatomical endpoints in the same micrometers as the SWCs."""
        path = self.path / "column/synapses.csv.gz" if self.minnie else self.contacts
        if not path.is_file():
            return None
        columns = {side: [f"{side}_pt_position_{axis}" for axis in "xyz"]
                   for side in ("pre", "post")}
        locations = {"pre": defaultdict(list), "post": defaultdict(list)}
        stream = gzip.open(path, "rt", newline="") if self.minnie else path.open(newline="")
        with stream:
            reader = csv.DictReader(stream)
            fields = {"pre_pt_root_id", "post_pt_root_id", *columns["pre"], *columns["post"]}
            if not fields.issubset(reader.fieldnames or ()):
                return None
            for row in reader:
                pre, post = row["pre_pt_root_id"], row["post_pt_root_id"]
                if pre not in self.cells or post not in self.cells:
                    continue
                for side, root in (("pre", pre), ("post", post)):
                    try:
                        point = [float(row[field]) / 1000 for field in columns[side]]
                    except (TypeError, ValueError):
                        continue
                    if all(map(math.isfinite, point)):
                        locations[side][root].append(point)
        return locations

    def synapses(self, root):
        locations = self.synapse_locations
        return {"available": locations is not None,
                **{side: locations[side].get(root, []) if locations else []
                   for side in ("pre", "post")}}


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
        parent = self.folder.parent
        geometry = read_json(parent / "branch_geometry.json")
        with np.load(file, allow_pickle=False) as archive:
            return geometry, archive["segment_mv"]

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
        video = self.summary.get("propagation_video") if (self.folder / "propagation.mp4").is_file() else None
        return {"ids": self.ids, "duration": float(self.t[-1]), "samples": len(self.t), "stimulus": stimulus,
                "propagation_video": video,
                "counts": {root: len(self.events.get(root, ())) for root in self.ids},
                "first": {root: times[0] for root, times in self.events.items() if times},
                "events": events[::step], "events_decimated": step > 1,
                "branches": self.branches[0]["roots"] if self.branches else []}

    def trace(self, root, full=False):
        if root not in self.index:
            return {"recorded": False}
        stride = 1 if full else max(1, len(self.t) // 1600)
        data = self.v[self.index[root]]
        # Keep extrema from each interval so brief peaks remain visible.
        use = slice(None) if stride == 1 else sorted({0, len(self.t)-1} | {
            offset + int(index)
            for offset in range(0, len(data), stride)
            for index in (data[offset:offset+stride].argmin(), data[offset:offset+stride].argmax())
        })
        return {"recorded": True, "t": self.t[use].round(5).tolist(),
                "v": data[use].round(3).tolist(), "spikes": list(self.events.get(root, ()))}

    def frames(self, time, root, count=1, step=1):
        start = min(max(0, int(np.searchsorted(self.t, time, side="left"))), len(self.t)-1)
        indices = np.minimum(start + np.arange(count) * step, len(self.t)-1)
        times = self.t[indices]
        starts = self.spike_times.searchsorted(times - 1)
        stops = self.spike_times.searchsorted(times + 1e-9, side="right")
        result = {"times": times.round(5).tolist(),
                  "soma": self.v[:, indices].T.round(2).tolist(),
                  "recent_spikes": [list(dict.fromkeys(root for _, root in self.spike_events[a:b]))
                                    for a, b in zip(starts, stops, strict=True)]}
        if self.branches and root in self.branches[0]["roots"]:
            geometry, voltage = self.branches
            selected = [i for i, row in enumerate(geometry["rows"]) if row["root_id"] == root]
            result["branch"] = voltage[np.ix_(selected, indices)].T.round(2).tolist()
        return result


@lru_cache(maxsize=2)
def recording(folder):
    return Recording(folder)
