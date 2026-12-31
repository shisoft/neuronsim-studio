"""Adapter for reconstructed-cell runs, including existing profile launchers."""
from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import sys

import numpy as np

if __package__:
    from .cell_import import parallel_import
    from . import hh_morphology
    from .model_parameters import apply_overrides
else:
    from cell_import import parallel_import
    import hh_morphology
    from model_parameters import apply_overrides


def allocate_compartments(sections, target):
    """Allocate extra pairs by cable length, keeping one odd nseg per section."""
    count = len(sections)
    pairs = max(0, (target - count) // 2)
    lengths = [section.L for section in sections]
    length = sum(lengths)
    share = [pairs * value / length for value in lengths] if length > 0 else [pairs / count] * count
    assigned = [int(value) for value in share]
    remainders = sorted(range(count), key=lambda i: share[i] - assigned[i], reverse=True)
    for index in remainders[:pairs - sum(assigned)]:
        assigned[index] += 1
    for section, extra in zip(sections, assigned, strict=True):
        section.nseg = 1 + 2 * extra
    return sum(section.nseg for section in sections)


def apply_field(h, cells, spec):
    """Apply a uniform field in dataset coordinates using the xtra mechanism."""
    field = np.asarray(spec["field_v_m"])
    for section in cells.sections:
        section.insert("extracellular")
        section.insert("xtra")
        arc = np.array([section.arc3d(i) for i in range(section.n3d())])
        if not len(arc) or arc[-1] <= 0:
            raise ValueError(f"Missing field coordinates for {section.name()}")
        xyz = np.array([[section.x3d(i), section.y3d(i), section.z3d(i)]
                        for i in range(len(arc))])
        potential = -0.001 * (xyz @ field)  # µm × V/m to mV
        for segment in section:
            h.setpointer(segment._ref_e_extracellular, "ex", segment.xtra)
            segment.xtra.es = np.interp(segment.x * arc[-1], arc, potential)
    onset = spec.get("field_onset", spec["onset"])
    width = spec.get("field_pulse", spec["pulse"])
    times = h.Vector([0, onset, onset + width])
    scale = h.Vector([0, 1, 0])
    scale.play(h._ref_stim_xtra, times)
    return times, scale


def simulate(run):
    manifest, output, threads = run.manifest, run.output, run.threads
    spec, runtime, overrides = run.experiment, run.runtime, run.overrides
    worker_io = run.io
    engine, source = Path(manifest["engine"]), Path(manifest["data"])
    roots = set(run.local_ids)
    compartment_target = spec.get("compartments_per_cell")
    full_grid = spec.get("compartment_grid") == "full_d_lambda"
    temperature = spec.get("simulation_temperature_c")
    if full_grid and compartment_target is not None:
        raise ValueError("An explicit compartment target cannot be used with full d_lambda")
    from neuronsim import config, network, simulation

    preset = config.PARAMETERS
    custom = None
    load_model = network.load_published_model
    is_hh_morphology = runtime == hh_morphology.RUNTIME
    if is_hh_morphology:
        if temperature is not None:
            overrides = {**overrides, "temperature_c": temperature}
        def load_model(h, neuron):
            if spec.get("field_v_m"):
                neuron.load_mechanisms(str(engine / "vendor/aberra2018/mechanisms"))
            return hh_morphology.load_profile(h, neuron, overrides)

        preset = replace(preset, temperature_c=hh_morphology.PARAMETERS["temperature_c"])
        simulation.PROFILE = hh_morphology.SOURCE
    elif runtime != "published":
        profile_path = Path(manifest.get("model_profile") or manifest["custom_launcher"])
        custom_dir = profile_path.parent
        sys.path.insert(0, str(custom_dir))
        original = custom_dir / "original_mods"
        if original.is_dir():
            os.environ["NEURONSIM_ORIGINAL_MODS"] = str(original)
        loader = importlib.util.spec_from_file_location("studio_custom_model", profile_path)
        custom = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(custom)
        load_model = custom.load_custom_model
        simulation.PROFILE = profile_path.with_name("cell_no_field.py")

    compartments = {}
    if overrides or compartment_target is not None or full_grid:
        def load_with_options(h, neuron):
            source_manifest, base_profile = load_model(h, neuron)

            class Profile:
                def biophys(self, cell):
                    if compartment_target is not None:
                        compartments[cell.cell_id] = allocate_compartments(cell.sections, compartment_target)
                        h.distance(0, 0.5, sec=cell.soma[0])
                    base_profile.biophys(cell)
                    if not is_hh_morphology:
                        apply_overrides(h, cell, overrides)
                    if full_grid:
                        # Finalize the grid after regional cable properties but before contact placement.
                        for section in cell.sections:
                            length = h.lambda_f(100.0, sec=section)
                            section.nseg = 2 * int((section.L / (0.01 * length) + 0.999) / 2) + 1
                        compartments[cell.cell_id] = {
                            section.name().split(".")[-1]: int(section.nseg)
                            for section in cell.sections
                        }

            return source_manifest, Profile()

        network.load_published_model = simulation.load_published_model = load_with_options
    elif custom or is_hh_morphology:
        network.load_published_model = simulation.load_published_model = load_model

    kind = manifest.get("dataset_kind", spec["dataset"])
    if kind in {"l23", "cortical-archive"}:
        # A profile may prepend a legacy checkout to sys.path.
        launcher = importlib.util.spec_from_file_location(
            "studio_pinned_run_l23", engine / "tools" / "run_l23.py"
        )
        if launcher is None or launcher.loader is None:
            raise RuntimeError("Cannot load the pinned cortical archive launcher")
        run_l23 = importlib.util.module_from_spec(launcher)
        launcher.loader.exec_module(run_l23)
        run_l23.ROOT = engine
        inputs = output / "_inputs"
        def choose(valid, _contacts, _limit):
            if valid != roots:
                raise RuntimeError("Resolved archive selection contains unusable cells")
            target, = spec["stimulate"]
            print("Studio stage: building", flush=True)
            return [target, *sorted(valid - {target})]

        run_l23.choose_cells = choose
        sys.argv = [str(engine / "tools/run_l23.py"), "--original-family", "--data", str(inputs),
                    "--output", str(output / "long_protocol"), "--threads", str(threads),
                    "--duration", str(spec["duration"]), "--amplitude", str(spec["amplitude"]),
                    "--synaptic-weight", str(spec["weight"]), "--max-cells", "0"]
        if temperature is not None:
            sys.argv.extend(("--temperature-c", str(temperature)))
        if kind == "cortical-archive":
            sys.argv.extend(("--cell-classes", str(inputs / "cells.csv")))
        prepared = json.loads((inputs / "selection.json").read_text())
        archive = kind == "cortical-archive"
        original = manifest["input_sha256"]
        hashes = {"L23_all.csv": original["contacts.csv" if archive else "L23_all.csv"]}
        if archive:
            hashes["cells.csv"] = original["cells.csv"]
        for root in roots:
            hashes[f"SWC_L23/{root}.swc"] = original[f"{'swc' if archive else 'SWC_L23'}/{root}.swc"]
        prepared["source_hashes"] = hashes
        target, = spec["stimulate"]
        paths = [inputs / "SWC_L23" / f"{root}.swc" for root in [target, *sorted(roots - {target})]]
        with parallel_import(paths, threads):
            run_l23.main(worker_io=worker_io, prepared=prepared)
    else:
        from neuronsim.cli import parse_args

        inputs = run.prepared_dataset
        stimulus = inputs / "stimulus.json"
        branch = inputs / "branch_roots.json"
        dt = manifest.get("dt_ms", preset.dt_ms)
        stride = round(manifest.get("record_interval_ms", 0.1) / dt)
        settings = replace(preset, contact_conductance_us=spec["weight"],
                           dt_ms=dt, record_stride=stride,
                           temperature_c=preset.temperature_c if temperature is None else temperature)
        network.PARAMETERS = simulation.PARAMETERS = settings
        if spec.get("propagation_video"):
            if __package__:
                from .propagation_video import install as install_video
            else:
                from propagation_video import install as install_video
            install_video(simulation, output, settings, spec)
        simulation.make_protocols = lambda _args, cells: [
            config.Protocol("long_protocol", cells, spec["amplitude"], spec["onset"],
                            spec["pulse"], spec["duration"])
        ]
        args = parse_args(["--data", str(inputs), "--morphologies", str(source / "reconstructions"),
                           "--output", str(output), "--duration-ms", str(spec["duration"]),
                           "--threads", str(threads), "--stimulus-reference", str(stimulus),
                           "--branch-roots", str(branch), "--inhibition"])
        build = simulation.build_cells
        field_vectors = []
        if spec.get("baseline"):
            simulation.select_stimulated_cells = lambda *args: []
        elif spec.get("field_v_m") and not spec["stimulate"]:
            # Record every exposed cell as stimulated, with zero injected current.
            simulation.select_stimulated_cells = lambda *args: sorted(roots)

        def build_cells(h, pc, *args, **kwargs):
            if not run.parallel or run.parallel.rank == 0:
                print("Studio stage: building", flush=True)
            paths = [source / "reconstructions/swc" / f"{root}.swc" for root in sorted(roots)]
            # Each MPI process imports its own trees. Never fork after MPI init.
            with parallel_import(paths, 1 if run.parallel else threads):
                cells = build(h, pc, *args, **kwargs)
            if spec.get("field_v_m"):
                if run.parallel or int(pc.nhost()) == 1:
                    # Large extracellular solves can spend more than 20 seconds in
                    # one step. The local MPI launcher aborts on rank failure.
                    pc.timeout(0)
                field_vectors.extend(apply_field(h, cells, spec))
            return cells

        simulation.build_cells = build_cells
        if run.parallel:
            from studio.parallel import simulate_rank
            simulate_rank(run, args)
        else:
            simulation.run(args, recorders=worker_io.recording_types())
    if not run.parallel or run.parallel.rank == 0:
        print("Studio stage: saving", flush=True)
    if custom:
        custom.annotate(output)
    if spec.get("field_v_m"):
        path = run.results / "summary.json"
        summary = json.loads(path.read_text())
        summary["stimulus"]["field_v_m"] = spec["field_v_m"]
        if spec["stimulate"]:
            summary["stimulus"].update(field_onset_ms=spec["field_onset"],
                                       field_duration_ms=spec["field_pulse"])
        summary["assumptions"] = [
            item.replace("No extracellular field is applied.", "")
            for item in summary["assumptions"]
            if "No extracellular stimulus is applied" not in item
        ]
        summary["assumptions"].append("A uniform extracellular field is applied to all cells using xtra.")
        path.write_text(json.dumps(summary, indent=2) + "\n")
    if is_hh_morphology:
        hh_morphology.annotate(output, overrides)
    if full_grid or temperature is not None:
        summary_path = run.results / "summary.json"
        summary = json.loads(summary_path.read_text())
        if temperature is not None:
            summary["temperature_c"] = temperature
            summary["assumptions"] = [item for item in summary.get("assumptions", [])
                                      if not item.startswith(("Temperature is the published", "NEURON global temperature"))]
        if full_grid:
            summary["discretization"] = "Full d_lambda: 100 Hz, d_lambda 0.01, odd nseg per section"
            summary["compartment_grid"] = "full_d_lambda"
            if "original_wrapper_discretization" in summary:
                summary["original_wrapper_discretization"] = False
            counts = {root: sum(sections.values()) for root, sections in compartments.items()}
            if set(counts) != roots or sum(counts.values()) != summary.get("segments"):
                raise RuntimeError("Full-grid section counts differ from solver counts")
            summary["per_section_nseg"] = compartments
            summary["compartments_by_cell"] = counts
        summary_path.write_text(json.dumps(summary, indent=2) + "\n")
    if compartment_target is not None:
        summary_path = run.results / "summary.json"
        summary = json.loads(summary_path.read_text())
        target = manifest["experiment"]["compartments_per_cell"]
        counts = list(compartments.values())
        if len(counts) != len(roots) or sum(counts) != summary["segments"]:
            raise RuntimeError("Reported compartment counts differ from the solver")
        summary["discretization"] = "Odd nseg per section, with additional pairs allocated in proportion to section length"
        if "original_wrapper_discretization" in summary:
            summary["original_wrapper_discretization"] = False
        summary["compartment_counts"] = {
            "target_per_cell": target, "total": sum(counts),
            "min_per_cell": min(counts), "max_per_cell": max(counts),
            "cells_above_target": sum(count > target for count in counts),
        }
        summary["compartments_by_cell"] = compartments
        summary_path.write_text(json.dumps(summary, indent=2) + "\n")
