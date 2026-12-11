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
from studio import worker_io
from studio.model_api import ModelRun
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

    def test_parallel_preparation_parity(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            column = root / "column"
            column.mkdir()
            ids = ["1", "2"]
            (column / "nodes.csv").write_text("root_id,ei_class\n1,E\n2,I\n3,E\n")
            (column / "summary.json").write_text("{}")
            edges = column / "edges.csv"
            edges.write_text("pre_pt_root_id,post_pt_root_id,n_syn,label\n" +
                             ('2,1,3,"two\nlines"\n3,1,6,outside\n1,2,5,kept\n' * 3500))
            hashes = {"column/" + p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in column.iterdir()}
            for model in ("published", "hh"):
                manifest = {"data": str(root), "model_runtime": model, "input_sha256": hashes,
                            "experiment": {"dataset":"minnie", "model":model, "simulate":ids,
                                           "stimulate":ids[:1], "branches":[]}}
                def build(threads):
                    dst = root / f"{model}-{threads}"
                    dst.mkdir()
                    native.prepare_inputs(json.dumps(manifest), dst, None, threads)
                    return {p.name: p.read_bytes() for p in (dst / "_inputs").iterdir()}
                expected = build(1)
                self.assertEqual(expected, build(4))
                if model == "hh":
                    self.assertEqual(json.loads(expected["wiring.json"])["pairs"],
                                     [[1, 0, 10500], [0, 1, 17500]])
                else:
                    self.assertEqual(expected["edges.csv"].count(b'"two\nlines"'), 3500)
            edges.write_text("changed")
            with self.assertRaisesRegex(RuntimeError, "changed after submission"):
                native.prepare_inputs(json.dumps(manifest),root,None,4)
            self.assertFalse((root / "_inputs").exists())

    def test_parallel_recording_batches(self):
        rows = np.arange(9 * 250001, dtype=float).reshape(9, -1)
        expected = rows[:, ::2]
        output = np.empty_like(expected)
        native.sample_rows(list(rows), 2, output, 4)
        np.testing.assert_array_equal(output, expected)
        with self.assertRaisesRegex(RuntimeError, "overlaps"):
            native.sample_rows(list(rows), 1, rows, 4)
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "branches.npz"
            times = np.arange(expected.shape[1], dtype=float)
            native.save_branches(path, times, list(rows), 2, 4)
            with np.load(path) as saved:
                np.testing.assert_array_equal(saved["segment_mv"], expected.astype("float32"))
                np.testing.assert_array_equal(saved["time_ms"], times)
            rows[-1, -1] = np.inf
            with self.assertRaisesRegex(RuntimeError, "Nonfinite"):
                native.save_branches(path, times, list(rows), 2, 4)
            with np.load(path) as saved:
                self.assertTrue(np.isfinite(saved["segment_mv"]).all())

    def test_model_population_contract(self):
        with tempfile.TemporaryDirectory() as scratch:
            ids = ["12345678901234567890", "1"]
            manifest = {"experiment": {"simulate": ids}}
            run = ModelRun(manifest, Path(scratch), 1, {}, worker_io)
            voltage = np.array([[-60., -59.], [-64., -63.]])
            run.save_population(ids[::-1], [0., .1], voltage, [.083], ids[:1])
            with np.load(run.results / "recordings.npz") as saved:
                np.testing.assert_array_equal(saved["soma_mv"], voltage)
                self.assertEqual(saved["root_ids"].tolist(), ids[::-1])
                self.assertEqual(saved["spike_root_ids"].tolist(), ids[:1])
            with self.assertRaisesRegex(ValueError, "cover the selected cells"):
                run.save_population(ids[:1], [0., .1], voltage, [], [])
            with self.assertRaisesRegex(ValueError, "Each spike"):
                run.save_population(ids, [0., .1], voltage, [.1], ["unknown"])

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
