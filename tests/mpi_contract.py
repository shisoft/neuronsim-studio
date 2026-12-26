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
    assert set(voltage) == set(CELLS) and len(branches) == 1 and len(sites) == 9
    if ranks > 1:
        assert any(owners[s["pre_root_id"]] != owners[s["post_root_id"]] for s in sites.values())
    return np.stack([voltage[r] for r in CELLS]), branches[0], sorted(events), sites, sorted(stimulated)


def check(args, model, field):
    spec = dict(dataset="minnie", model=model, simulate=CELLS, stimulate=[] if field else [CELLS[9]],
                amplitude=0 if field else 1.5, branches=[CELLS[1]], duration=18, onset=5, pulse=8,
                weight=0.001)
    if field:
        spec["field_v_m"] = [60, -80, 0]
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
                                str(output)], cwd=ROOT, env=dict(os.environ, STUDIO_PYTHON=sys.executable),
                               stdout=subprocess.PIPE, text=True, timeout=120)
            if p.returncode:
                print(p.stdout)
                p.check_returncode()
            result = collect(output, ranks, threads)
            if ranks == 1:
                reference = result
                assert reference[4] == (sorted(CELLS) if field else [CELLS[9]])
                if model == "published" and field:
                    assert any(root == CELLS[9] for _, root in reference[2])
                continue
            assert reference[2:] == result[2:], "Spikes, synapse placement or stimuli differ"
            np.testing.assert_allclose(result[0], reference[0], atol=1e-7, rtol=0)
            np.testing.assert_allclose(result[1], reference[1], atol=1e-5, rtol=0)
            print(model, "field" if field else "current", f"{ranks}x{threads}",
                  len(result[2]), "spikes, max soma error (mV)", np.max(abs(result[0]-reference[0])),
                  flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", type=Path)
    parser.add_argument("data", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--launcher", default=ROOT / "target/release/neuronsim-worker")
    options = parser.parse_args()
    for runtime in ("published", "downloaded", "hh-multicompartment"):
        for use_field in (False, True):
            check(options, runtime, use_field)
