"""Run a resolved Studio experiment using the installed NeuronSim engine."""
import argparse
from dataclasses import replace
import csv
import importlib.util
import json
import os
import shutil
from pathlib import Path
import sys

if __package__:
    from .model_parameters import apply_overrides, validate_overrides
    from .provenance import runtime_versions, sha256
else:
    from model_parameters import apply_overrides, validate_overrides
    from provenance import runtime_versions, sha256


def subset_csv(source, target, include):
    with source.open(newline="") as stream, target.open("w", newline="") as out:
        reader = csv.DictReader(stream)
        writer = csv.DictWriter(out, fieldnames=reader.fieldnames)
        writer.writeheader()
        writer.writerows(row for row in reader if include(row))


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


def write_model_summary(output, manifest, overrides, compartments=None):
    summary_path = output / "long_protocol/summary.json"
    summary = json.loads(summary_path.read_text())
    summary["studio_model"] = {"name": manifest.get("model_name"), "revision": manifest.get("model_revision"),
                               "runtime": manifest.get("model_runtime"), "overrides": overrides}
    if compartments is not None:
        target = manifest["experiment"]["compartments_per_cell"]
        counts = list(compartments.values())
        if len(counts) != len(manifest["experiment"]["simulate"]) or sum(counts) != summary["segments"]:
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


def run(manifest, output, threads):
    print("Studio stage: preparing", flush=True)
    output.mkdir(parents=True, exist_ok=True)
    os.environ.update(NEURON_MODULE_OPTIONS="-nogui", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
    if __package__:
        from . import hh_morphology
        from .point_models import POINT_MODELS, run as run_point_model
    else:
        import hh_morphology
        from point_models import POINT_MODELS, run as run_point_model
    engine = Path(manifest["engine"])
    sys.path[:0] = [str(engine), str(engine / "tools")]
    spec = manifest["experiment"]
    roots = set(spec["simulate"])
    source = Path(manifest["data"])
    inputs = ((source, manifest["input_sha256"]), (Path("/"), manifest.get("model_sha256", {})),
              (Path("/"), manifest.get("code_sha256", {})))
    versions = output / ".runtime.json.tmp"
    versions.write_text(json.dumps(runtime_versions(), indent=2) + "\n")
    versions.rename(output / "runtime.json")
    for folder, hashes in inputs:
        for name, expected in hashes.items():
            if sha256(folder / name) != expected:
                raise RuntimeError(f"Experiment input changed after submission ({name})")
    runtime = manifest.get("model_runtime", spec["model"])
    overrides = validate_overrides(manifest.get("model_overrides", {}), runtime)
    compartment_target = spec.get("compartments_per_cell")
    if runtime in POINT_MODELS:
        run_point_model(runtime, manifest, output, threads, overrides)
        write_model_summary(output, manifest, overrides)
        return

    from neuronsim import config, network, simulation

    preset = config.PARAMETERS
    custom = None
    load_model = network.load_published_model
    is_hh_morphology = runtime == hh_morphology.RUNTIME
    if is_hh_morphology:
        def load_model(h, neuron):
            return hh_morphology.load_profile(h, neuron, overrides)

        preset = replace(preset, temperature_c=hh_morphology.PARAMETERS["temperature_c"])
        simulation.PROFILE = hh_morphology.SOURCE
    elif runtime != "published":
        custom_dir = Path(manifest["custom_launcher"]).parent
        sys.path.insert(0, str(custom_dir))
        original = custom_dir / "original_mods"
        if original.is_dir():
            os.environ["NEURONSIM_ORIGINAL_MODS"] = str(original)
        loader = importlib.util.spec_from_file_location("studio_custom_model", manifest["custom_launcher"])
        custom = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(custom)
        load_model = custom.load_custom_model
        simulation.PROFILE = Path(manifest["custom_launcher"]).with_name("cell_no_field.py")

    compartments = {}
    if overrides or compartment_target is not None:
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

            return source_manifest, Profile()

        network.load_published_model = simulation.load_published_model = load_with_options
    elif custom or is_hh_morphology:
        network.load_published_model = simulation.load_published_model = load_model

    kind = manifest.get("dataset_kind", spec["dataset"])
    if kind in {"l23", "cortical-archive"}:
        import run_l23

        run_l23.ROOT = engine
        inputs = output / "_inputs"
        morphology = inputs / "SWC_L23"
        morphology.mkdir(parents=True)
        swc, contacts = ("swc", "contacts.csv") if kind == "cortical-archive" else ("SWC_L23", "L23_all.csv")
        (inputs / "L23_all.csv").symlink_to(source / contacts)
        for root in roots:
            (morphology / f"{root}.swc").symlink_to(source / swc / f"{root}.swc")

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
        if kind == "cortical-archive":
            sys.argv.extend(("--cell-classes", str(source / "cells.csv")))
        run_l23.main()
    else:
        from neuronsim.cli import parse_args

        inputs = output / "_inputs"
        inputs.mkdir()
        data = source / "column"
        subset_csv(data / "nodes.csv", inputs / "nodes.csv", lambda r: r["root_id"] in roots)
        subset_csv(data / "edges.csv", inputs / "edges.csv",
                   lambda r: r["pre_pt_root_id"] in roots and r["post_pt_root_id"] in roots)
        shutil.copyfile(data / "summary.json", inputs / "summary.json")
        stimulus = inputs / "stimulus.json"
        stimulus.write_text(json.dumps({"stimulus": {"cells": spec["stimulate"]}}))
        branch = inputs / "branch_roots.json"
        branch.write_text(json.dumps(spec["branches"]))
        settings = replace(preset, contact_conductance_us=spec["weight"])
        network.PARAMETERS = simulation.PARAMETERS = settings
        if spec.get("propagation_video"):
            if __package__:
                from .propagation_video import install as install_video
            else:
                from propagation_video import install as install_video
            install_video(simulation, output, settings)
        simulation.make_protocols = lambda _args, cells: [
            config.Protocol("long_protocol", cells, spec["amplitude"], spec["onset"],
                            spec["pulse"], spec["duration"])
        ]
        args = parse_args(["--data", str(inputs), "--morphologies", str(source / "reconstructions"),
                           "--output", str(output), "--duration-ms", str(spec["duration"]),
                           "--threads", str(threads), "--stimulus-reference", str(stimulus),
                           "--branch-roots", str(branch), "--inhibition"])
        build = simulation.build_cells

        def build_cells(*args, **kwargs):
            print("Studio stage: building", flush=True)
            return build(*args, **kwargs)

        simulation.build_cells = build_cells
        simulation.run(args)
    print("Studio stage: saving", flush=True)
    if custom:
        custom.annotate(output)
    if is_hh_morphology:
        hh_morphology.annotate(output, overrides)
    write_model_summary(output, manifest, overrides,
                        compartments if compartment_target is not None else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--threads", type=int, required=True)
    options = parser.parse_args()
    run(json.loads(options.manifest.read_text()), options.output.resolve(), options.threads)
