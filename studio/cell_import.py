"""Pipeline Import3D morphology construction across isolated NEURON processes."""
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
import multiprocessing

import numpy as np


class ImportedCell:
    pass


def initialize_worker():
    from neuron import h

    h.load_file("import3d.hoc")


def prepare_tree(path):
    from neuron import h
    from neuronsim.swc import load_swc

    rows, _, _ = load_swc(path)
    if not set(rows[:, 1]).issubset({1, 2, 3, 4}):
        raise ValueError(f"Unsupported SWC section types in {path}")
    cell = ImportedCell()
    reader = h.Import3d_SWC_read()
    reader.input(str(path))
    h.Import3d_GUI(reader, False).instantiate(cell)
    indices = {sec: i for i, sec in enumerate(cell.all)}
    groups = [(name, len(getattr(cell, name))) for name in ("soma", "axon", "dend", "apic")
              if hasattr(cell, name)]
    shapes = []
    connections = []
    for index, sec in enumerate(cell.all):
        points = np.array([(sec.x3d(i), sec.y3d(i), sec.z3d(i), sec.diam3d(i))
                           for i in range(sec.n3d())], dtype=np.float64).reshape(-1, 4)
        style = None
        if h.pt3dstyle(sec=sec):
            coords = [h.ref(0.) for _ in range(3)]
            h.pt3dstyle(1, *coords, sec=sec)
            style = tuple(value[0] for value in coords)
        shapes.append((points, style))
        # NEURON prepends each connected child to its parent's child list.
        for child in reversed(sec.children()):
            connections.append((indices[child], index, child.parentseg().x, child.orientation()))
    return path.stem, len(rows), groups, shapes, connections


def restore_tree(cell, tree):
    from neuron import h

    root, cell.swc_nodes, groups, shapes, connections = tree
    if root != cell.cell_id:
        raise RuntimeError(f"Expected prepared morphology {cell.cell_id}, received {root}")
    cell.all = []
    for name, count in groups:
        sections = [h.Section(name=f"{name}[{i}]", cell=cell) for i in range(count)]
        setattr(cell, name, sections)
        cell.all.extend(sections)
    for child, parent, position, orientation in connections:
        cell.all[child].connect(cell.all[parent](position), orientation)
    for sec, (points, style) in zip(cell.all, shapes, strict=True):
        if style is not None:
            h.pt3dstyle(1, *style, sec=sec)
        if len(points):
            h.pt3dadd(*(h.Vector(axis) for axis in points.T), sec=sec)


@contextmanager
def parallel_import(paths, threads):
    """Yield trees in solver order, with bounded lookahead and one CPU for the solver."""
    from neuronsim.cell import PublishedSWCCell

    workers = min(len(paths), threads - 1)
    if len(paths) < 2 or workers < 1:
        yield
        return
    print(f"Building cell morphologies using {workers} import worker(s) and one solver process", flush=True)
    with ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"),
                             initializer=initialize_worker) as pool:
        source = iter(paths)
        pending = deque()
        def schedule():
            path = next(source, None)
            if path is not None:
                pending.append(pool.submit(prepare_tree, path))
        for _ in range(min(len(paths), workers + 1)):
            schedule()
        original = PublishedSWCCell.import_morphology
        def import_next(cell):
            tree = pending.popleft().result()
            schedule()
            restore_tree(cell, tree)
            if not pending:
                pool.shutdown()
        PublishedSWCCell.import_morphology = import_next
        try:
            yield
        finally:
            PublishedSWCCell.import_morphology = original
