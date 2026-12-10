"""Exercise the built native worker with temporary data and simultaneous sweep variants."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studio.worker_io import native, save_npz


class WorkerContract(unittest.TestCase):
    def test_prepare_shared_sweep(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            column = root / "column"
            column.mkdir()
            a, b = "864691136580085012", "864691136580085013"
            (column / "nodes.csv").write_text(f'root_id,ei_class,label\n{b},I,"quoted, type"\n1,E,X\n{a},E,Y\n')
            edges = column / "edges.csv"
            edges.write_text(f"pre_pt_root_id,post_pt_root_id,n_syn\n{a},{b},2\n{a},1,8\n{a},{b},3\n")
            (column / "summary.json").write_text("{}")
            manifest = {"data": str(root), "dataset_kind": "minnie", "model_runtime": "published",
                        "input_sha256": {"column/edges.csv": hashlib.sha256(edges.read_bytes()).hexdigest()},
                        "sweep": {"id": "1" * 32}}
            def prepare(i):
                out = root / str(i)
                out.mkdir()
                experiment = {"dataset": "minnie", "model": "published", "simulate": [a,b],
                              "stimulate": [[a,b][i]], "branches": []}
                native.prepare_inputs(json.dumps(dict(manifest, experiment=experiment)), out, root)
                return out / "_inputs"
            with ThreadPoolExecutor(2) as pool:
                first, second = pool.map(prepare, range(2))
            self.assertTrue((first / "edges.csv").samefile(second / "edges.csv"))
            self.assertEqual((first / "edges.csv").read_text().splitlines()[1:], [f"{a},{b},2", f"{a},{b},3"])
            for path, target in [(first,a), (second,b)]:
                self.assertEqual(json.loads((path / "stimulus.json").read_text())["stimulus"]["cells"], [target])
            edges.write_text("changed")
            with self.assertRaisesRegex(RuntimeError, "changed after submission"):
                native.prepare_inputs(json.dumps(dict(manifest, experiment={"dataset":"minnie","model":"published",
                                      "simulate":[a,b]})), root, root)
            self.assertFalse((root / "_inputs").exists())

    def test_recordings_and_capture(self):
        with tempfile.TemporaryDirectory() as scratch:
            folder = Path(scratch)
            rows = np.arange(12, dtype="float64").reshape(2, 6)
            result = np.empty((2, 2))
            native.sample_rows(list(rows), 4, result)
            np.testing.assert_array_equal(result, rows[:, ::4])
            save_npz(folder / "recordings.npz", soma_mv=result, root_ids=np.array(["864691136580085012"]),
                     spike_root_ids=np.array([],dtype="U18"))
            with np.load(folder / "recordings.npz", allow_pickle=False) as saved:
                np.testing.assert_array_equal(saved["soma_mv"], result)
                self.assertEqual(saved["spike_root_ids"].dtype.str, "<U18")
            native.save_branches(folder / "branches.npz", np.array([0., .1]), list(rows), 4)
            with np.load(folder / "branches.npz") as saved:
                np.testing.assert_array_equal(saved["segment_mv"], result.astype("float32"))
            writer = native.CaptureStream(folder / "frames", 6, 2)
            writer.append(rows[0])
            with self.assertRaisesRegex(RuntimeError, "Incomplete"):
                writer.finish()
            writer.append(rows[1])
            writer.finish()
            np.testing.assert_array_equal(np.fromfile(folder / "frames", dtype="<f4"), rows.flatten())


if __name__ == "__main__":
    unittest.main()
