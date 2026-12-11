"""Compare serial and parallel NEURON Import3D for an asymmetric branching cell."""
from pathlib import Path
import os
import sys
import tempfile
import unittest

os.environ.setdefault("NEURON_MODULE_OPTIONS", "-nogui")
studio = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(studio), str(studio.parent / "NeuronSim")]
from studio.cell_import import parallel_import


def shape(cell):
    from neuron import h

    index = {section: i for i, section in enumerate(cell.sections)}
    sections = []
    for section in cell.sections:
        parent = section.parentseg()
        style = None
        if h.pt3dstyle(sec=section):
            anchor = [h.ref(0.) for _ in range(3)]
            h.pt3dstyle(1, *anchor, sec=section)
            style = tuple(value[0] for value in anchor)
        points = [(section.x3d(i), section.y3d(i), section.z3d(i), section.diam3d(i))
                  for i in range(section.n3d())]
        sections.append((section.name().split(".")[-1], section.nseg, style, points,
                         (index[parent.sec], parent.x) if parent else None,
                         [index[child] for child in section.children()]))
    return cell.swc_nodes, sections


class ImportContract(unittest.TestCase):
    def test_tree_parity(self):
        import neuron
        from neuron import h
        from neuronsim.cell import PublishedSWCCell
        from neuronsim.network import load_published_model

        _, profile = load_published_model(h, neuron)
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / f"{i}.swc" for i in range(3)]
            for i, path in enumerate(paths):
                path.write_text(f"1 1 0 0 0 4 -1\n2 3 {8+i} 0 0 1 1\n"
                                "3 3 15 3 0 1 2\n4 3 15 -5 0 1 2\n5 2 -10 0 0 1 1\n")
            def build(threads):
                with parallel_import(paths, threads):
                    return [shape(PublishedSWCCell(path, profile, original_discretization=True))
                            for path in paths]
            self.assertEqual(build(1), build(3))


if __name__ == "__main__":
    unittest.main()
