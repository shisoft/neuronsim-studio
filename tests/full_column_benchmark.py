"""Benchmark a local v1926 MICrONS column on 16 CPUs. Requires the Studio MPI environment."""
import argparse
from collections import Counter
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
LAYOUTS = {"native": (1, 16), "hybrid": (4, 4), "balanced": (8, 2), "ranks": (16, 1),
           "field": (16, 1), "movie": (16, 1)}


def manifest(args, name):
    column = args.data / "column"
    info = json.loads((column / "summary.json").read_text())
    if info["materialization_version"] != 1926:
        raise ValueError("Expected MICrONS v1926")
    with (column / "nodes.csv").open() as stream:
        cells = list(csv.DictReader(stream))
    with (column / "edges.csv").open() as stream:
        outgoing = Counter()
        for row in csv.DictReader(stream):
            outgoing[row["pre_pt_root_id"]] += int(row["n_syn"])
    target = max((c["root_id"] for c in cells if c["manual_cell_type"] == "4P" and c["ei_class"] == "E"),
                 key=outgoing.get)
    field = name in ("field", "movie")
    spec = dict(dataset="minnie", model="downloaded", simulate=[c["root_id"] for c in cells],
                stimulate=[] if field else [target], amplitude=0 if field else 2,
                branches=[target], duration=5, onset=1, pulse=3, weight=0.001, threads=16,
                propagation_video=name == "movie")
    if field:
        spec["field_v_m"] = [60, -80, 0]
    ranks, threads = LAYOUTS[name]
    return dict(engine=str(args.engine), data=str(args.data), model_profile=str(args.profile),
                experiment=spec, model_runtime="downloaded", dataset_kind="minnie", dt_ms=0.025,
                record_interval_ms=0.1, execution=dict(mode="manual", ranks=ranks, threads_per_rank=threads))


def run(args, name):
    output = args.output / name
    if output.exists():
        raise FileExistsError(output)
    path = output.with_suffix(".json")
    path.write_text(json.dumps(manifest(args, name)))
    with output.with_suffix(".log").open("w") as log:
        start = time.monotonic()
        subprocess.run([args.worker, path, "--output", output], cwd=ROOT,
                       env=dict(os.environ, STUDIO_PYTHON=sys.executable),
                       stdout=log, stderr=subprocess.STDOUT, check=True)
        elapsed = time.monotonic() - start
    (output / "wall_seconds.json").write_text(json.dumps(elapsed))
    print(name, f"{elapsed:.2f} s", flush=True)


def validate(trial, name):
    result = trial / "long_protocol"
    summary = json.loads((result / "summary.json").read_text())
    assert (summary["neurons"], summary["anatomical_contact_count"], summary["segments"]) == (
        1571, 311216, 1208096)
    assert (summary["mpi_ranks"], summary["threads"]) == LAYOUTS[name]
    with np.load(result / "recordings.npz") as data:
        arrays = dict(data)
    with np.load(result / "branch_recordings.npz") as branch:
        np.testing.assert_array_equal(arrays["time_ms"], branch["time_ms"])
        arrays["segment_mv"] = branch["segment_mv"]
    assert arrays["soma_mv"].shape == (1571, 51)
    assert len(set(arrays["root_ids"])) == 1571
    for key in ("soma_mv", "segment_mv"):
        assert np.isfinite(arrays[key]).all()
    if name == "movie":
        video = summary["propagation_video"]
        assert video["recorded_cells"] == 1571 and video["compartments"] == summary["segments"]
        np.testing.assert_allclose(video["frame_times_ms"], arrays["time_ms"])
        frames = subprocess.check_output(["ffprobe", "-v", "error", "-count_frames", "-select_streams",
                                          "v:0", "-show_entries", "stream=nb_read_frames", "-of",
                                          "csv=p=0", result / "propagation.mp4"])
        assert int(frames) == video["frames"] == 51
        assert not list(trial.rglob("voltage.f32"))
    return arrays


def compare(folder, names):
    reference = validate(folder / names[0], names[0])
    for name in names[1:]:
        data = validate(folder / name, name)
        for key, a in reference.items():
            if key.endswith("_mv"):
                np.testing.assert_allclose(data[key], a, rtol=0, atol=1e-5 if key == "segment_mv" else 1e-7)
                print(names[0], name, key, "max difference (mV)", np.max(np.abs(data[key] - a)))
            else:
                np.testing.assert_array_equal(data[key], a)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("engine", "data", "profile", "output"):
        parser.add_argument(arg, type=lambda value: Path(value).resolve())
    parser.add_argument("--worker", type=Path, default=ROOT / "target/release/neuronsim-worker")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--slurm-run", action="append", default=[], metavar="LAYOUT=RUN_DIR",
                        help="Compare a Slurm run directory with a matching local trial")
    args = parser.parse_args()
    if not args.verify_only:
        args.output.mkdir(parents=True, exist_ok=False)
        for name in LAYOUTS:
            run(args, name)
    compare(args.output, ["native", "hybrid", "balanced", "ranks"])
    compare(args.output, ["field", "movie"])
    for pair in args.slurm_run:
        layout, sep, run_dir = pair.partition("=")
        if not sep or layout not in LAYOUTS or not run_dir:
            parser.error("--slurm-run requires LAYOUT=RUN_DIR")
        local = validate(args.output / layout, layout)
        remote = validate(Path(run_dir) / "slurm/results", layout)
        assert local.keys() == remote.keys()
        for key, values in local.items():
            np.testing.assert_array_equal(values, remote[key], err_msg=f"{layout} {key}")
        print(layout, "Slurm recordings match exactly")
