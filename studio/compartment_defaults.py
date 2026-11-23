"""Measure NEURON's native spatial discretization using the shared SWC importer."""
from pathlib import Path
import json
import sys


def count_native(morphologies):
    from neuron import h
    from neuronsim.cell import PublishedSWCCell

    h.load_file("stdrun.hoc")
    h.load_file("import3d.hoc")

    class GeometryOnly:
        def biophys(self, cell):
            pass

    profile = GeometryOnly()
    result = {}
    for path in morphologies:
        path = Path(path)
        cell = PublishedSWCCell(path, profile, original_discretization=True, coordinate_cache=False)
        result[path.stem] = sum(section.nseg for section in cell.sections)
        for section in cell.sections:
            h.delete_section(sec=section)
    return result


if __name__ == "__main__":
    engine, output = sys.argv[1:]
    sys.path.insert(0, engine)
    Path(output).write_text(json.dumps(count_native(json.load(sys.stdin))) + "\n")
