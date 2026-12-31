"""Rank-local NEURON adapter launched by the Rust worker."""
import csv
import json
from pathlib import Path
import sys
import time
import traceback

from studio import engine
from studio.model_api import ParallelRun
from studio.provenance import runtime_versions


def simulate_rank(run, args):
    """Use the same model hooks, solver, protocol and recording as a serial run."""
    import neuron
    from neuron import h
    from neuronsim import simulation
    from neuronsim.data import ColumnData
    from neuronsim.recording import write_cell_assignments

    started = time.perf_counter()
    ctx = run.parallel
    pc = ctx.pc
    spec = run.experiment
    folder = ctx.inputs

    def rows(name):
        with (folder / name).open() as stream:
            return list(csv.DictReader(stream))

    shard = json.loads((folder / "summary.json").read_text())
    geometry = json.loads((folder / "manifest.json").read_text())
    column = ColumnData(rows("nodes.csv"), rows("edges.csv"), shard["lookup"],
                        {"anatomical_contacts": shard["contacts"]},
                        {r["root_id"]: r for r in geometry["records"]}, geometry)
    owned = set(run.local_ids)
    if owned != {r["root_id"] for r in column.nodes}:
        raise RuntimeError("Cell ownership differs from shard")
    source, profile = simulation.load_published_model(h, neuron)
    cells = simulation.build_cells(h, pc, column, args.morphologies, profile, started,
                                   global_gids=ctx.gids)
    contacts = simulation.connect_synapses(h, pc, column, cells, run.output, args.inhibition,
                                           args.inhibitory_reversal, global_gids=ctx.gids)
    if pc.allreduce(len(contacts.synapses), 1) != ctx.contacts:
        raise RuntimeError("Distributed synapse count mismatch")
    partition = simulation.partition_cells(h, pc, cells, run.threads)
    simulation.configure_solver(h, pc)
    field_only = spec.get("field_v_m") and not spec["stimulate"]
    stimulated = sorted(owned) if field_only else [r for r in spec["stimulate"] if r in owned]
    clamps = {} if field_only else {r: h.IClamp(cells.by_root[r].soma[0](0.5)) for r in stimulated}
    population, branch = run.io.recording_types()
    recording = population(h, pc, cells.by_root)
    probes = [r for r in spec.get("branches", []) if r in owned]
    branches = branch(cells.by_root, probes, cells.section_names,
                      run.output / "branch_geometry.json") if probes else None
    write_cell_assignments(run.output, cells.by_root, column.lookup, recording.ordered, stimulated)
    shared = simulation.make_summary(args, neuron, pc, column, cells, contacts, partition, source, started)
    shared["mpi_rank"] = ctx.rank
    protocol, = simulation.make_protocols(args, stimulated)
    simulation.run_protocol(h, pc, protocol, run.output, shared, column, cells, contacts,
                            partition, clamps, recording, branches, first=True)


def run_rank(output):
    from mpi4py import MPI
    comm = MPI.COMM_WORLD
    try:
        import neuron
        from studio import worker_io

        manifest = json.loads((output / "worker-job.json").read_text())
        partitions = output / "_partitions"
        layout = json.loads((partitions / "manifest.json").read_text())
        rank, size = comm.rank, comm.size
        if rank == 0:
            (output / "runtime.json").write_text(json.dumps(runtime_versions()))
        neuron.h.nrnmpi_init()
        pc = neuron.h.ParallelContext()
        if (size != layout["ranks"] or int(pc.id()) != rank or int(pc.nhost()) != size):
            raise RuntimeError("NEURON, MPI and prepared rank counts must agree")
        pc.nthread(1)
        name = f"rank{rank:04d}"
        ctx = ParallelRun(rank, size, pc, layout["gids"], layout["owners"],
                          partitions / name, layout["contacts"])
        dest = output / "ranks" / name
        dest.mkdir(parents=True)
        root = Path(manifest["engine"])
        sys.path[:0] = [str(root), str(root / "tools")]
        worker_io.allocated_threads = layout["threads_per_rank"]
        engine.dispatch(manifest, dest, worker_io.allocated_threads, worker_io, ctx)
        pc.barrier()
        pc.done()
    except BaseException:
        traceback.print_exc()
        comm.Abort(1)
        raise


if __name__ == "__main__":
    run_rank(Path(sys.argv[1]))
