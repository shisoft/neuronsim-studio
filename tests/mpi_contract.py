"""Local integration test. Requires matching MPI, NEURON and the Minnie v661/v943 column."""
import argparse
import csv
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
CELLS = """864691135292965046 864691135565696599 864691135408247241
864691135594164523 864691135349437655 864691135693213119
864691134918461194 864691136238652476 864691135013774070
864691135919495600 864691135545658408 864691135617073513""".split()


def collect(output, ranks, threads):
    paths = [output] if ranks == 1 else sorted((output / "ranks").iterdir())
    assert len(paths) == ranks
    events, voltage, sites, branches = [], {}, {}, []
    stimulated = []
    if ranks > 1:
        layout = json.loads((output / "_partitions/manifest.json").read_text())
        assert layout["gids"] == {root: i for i, root in enumerate(sorted(CELLS))}
        owners = layout["owners"]
    for rank, path in enumerate(paths):
        folder = path / "long_protocol"
        summary = json.loads((folder / "summary.json").read_text())
        assert len(summary["segments_per_thread"]) == threads
        stimulated.extend(summary["stimulus"]["cells"])
        with np.load(folder / "recordings.npz") as data:
            for root, trace in zip(data["root_ids"], data["soma_mv"], strict=True):
                assert root not in voltage and (ranks == 1 or owners[root] == rank)
                voltage[root] = trace
            events.extend(zip(data["spike_times_ms"], data["spike_root_ids"], strict=True))
            np.testing.assert_allclose(data["time_ms"], np.arange(181) / 10)
        if (folder / "branch_recordings.npz").exists():
            with np.load(folder / "branch_recordings.npz") as data:
                branches.append(data["segment_mv"])
        with gzip.open(path / "modeled_sites.csv.gz", "rt") as f:
            for row in csv.DictReader(f):
                index = int(row.pop("global_contact_index", len(sites)))
                assert index not in sites and (ranks == 1 or owners[row["post_root_id"]] == rank)
                sites[index] = row
    assert set(voltage) == set(CELLS) and len(branches) >= 1 and len(sites) == 9
    if ranks > 1:
        assert any(owners[s["pre_root_id"]] != owners[s["post_root_id"]] for s in sites.values())
    return np.stack([voltage[r] for r in CELLS]), branches[0], sorted(events), sites, sorted(stimulated)


def published(output, result, ranks, probes, video):
    dest = output / "long_protocol"
    summary = json.loads((dest / "summary.json").read_text())
    assert summary["mpi_ranks"] == ranks and summary["neurons"] == len(CELLS)
    assert summary["anatomical_contact_count"] == len(result[3])
    assert summary["recorded_neuronal_spikes"] == len(result[2])
    assert sorted(summary["stimulus"]["cells"]) == result[4]
    assert sum(summary["segments_per_thread"]) == summary["segments"]
    with np.load(dest / "recordings.npz") as data:
        assert list(data["root_ids"]) == sorted(CELLS)
        np.testing.assert_array_equal(data["soma_mv"], result[0][np.argsort(CELLS)])
        assert list(zip(data["spike_times_ms"], data["spike_root_ids"], strict=True)) == result[2]
        times = data["time_ms"]
    geometry = json.loads((output / "branch_geometry.json").read_text())
    assert geometry["roots"] == probes
    assert list(dict.fromkeys(row["root_id"] for row in geometry["rows"])) == probes
    with np.load(dest / "branch_recordings.npz") as data:
        np.testing.assert_array_equal(times, data["time_ms"])
        assert data["segment_mv"].shape == (len(geometry["rows"]), len(times))
        traces = data["segment_mv"]
    assert not list(output.rglob("voltage.f32")) and not list(output.glob(".capture-*"))
    assert (dest / "propagation.mp4").exists() == video
    if video:
        movie = summary["propagation_video"]
        assert movie["recorded_cells"] == len(CELLS) and movie["compartments"] == summary["segments"]
        np.testing.assert_allclose(movie["frame_times_ms"], times)
        frames = subprocess.check_output(["ffprobe", "-v", "error", "-count_frames", "-select_streams",
                                         "v:0", "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0",
                                         dest / "propagation.mp4"])
        assert int(frames) == movie["frames"] == len(times)
    return traces, geometry


def check(args, model, field):
    spec = dict(dataset="minnie", model=model, simulate=CELLS, stimulate=[] if field else [CELLS[9]],
                amplitude=0 if field else 1.5, branches=[CELLS[1]], duration=18, onset=5, pulse=8,
                weight=0.001)
    video = args.video and model == "downloaded"
    spec["propagation_video"] = video
    spec["branches"] = [CELLS[i] for i in (1, 6, 0)]
    if field:
        spec["field_v_m"] = [60, -80, 0]
    if field == "combined":
        spec.update(stimulate=[CELLS[9]], amplitude=1.5, field_onset=3, field_pulse=6)
    manifest = dict(engine=str(args.engine.resolve()), data=str(args.data.resolve()), experiment=spec,
                    model_profile=str(args.profile.resolve()), model_runtime=model, dataset_kind="minnie",
                    model_entrypoint="studio/morphology_model.py", dt_ms=0.025, record_interval_ms=0.1)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "manifest.json"
        for ranks in (1, 2, 4):
            threads = 1 if field or ranks == 1 else 2
            manifest["execution"] = dict(mode="manual", ranks=ranks, threads_per_rank=threads)
            path.write_text(json.dumps(manifest))
            output = Path(tmp) / str(ranks)
            p = subprocess.run([args.launcher, str(path), "--output",
                                str(output)], cwd=ROOT, env=dict(os.environ, STUDIO_PYTHON=sys.executable, NEURONSIM_KEEP_SHARDS="1"),
                               stdout=subprocess.PIPE, text=True, timeout=120)
            if p.returncode:
                print(p.stdout)
                p.check_returncode()
            result = collect(output, ranks, threads)
            traces, geometry = published(output, result, ranks, spec["branches"], video)
            if ranks == 1:
                reference_traces, reference_geometry = traces, geometry
                reference = result
                assert reference[4] == (sorted(CELLS) if field is True else [CELLS[9]])
                if model == "published" and field is True:
                    assert any(root == CELLS[9] for _, root in reference[2])
                continue
            assert reference[2:] == result[2:], "Spikes, synapse placement or stimuli differ"
            np.testing.assert_allclose(result[0], reference[0], atol=1e-7, rtol=0)
            np.testing.assert_allclose(traces, reference_traces, atol=1e-5, rtol=0)
            assert geometry == reference_geometry
            print(model, "combined" if field == "combined" else "field" if field else "current", f"{ranks}x{threads}",
                  len(result[2]), "spikes, max soma error (mV)", np.max(abs(result[0]-reference[0])),
                  flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", type=Path)
    parser.add_argument("data", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--launcher", default=ROOT / "target/release/neuronsim-worker")
    parser.add_argument("--video", action="store_true", help="Also encode and decode Mark's model videos")
    options = parser.parse_args()
    for runtime in ("published", "downloaded", "hh-multicompartment"):
        for use_field in (False, True, "combined"):
            check(options, runtime, use_field)
