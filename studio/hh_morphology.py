"""Classical Hodgkin–Huxley channels distributed over a reconstructed cable tree."""
from pathlib import Path
import csv
import json

if __package__:
    from .point_models import POINT_MODELS
else:
    from point_models import POINT_MODELS

RUNTIME = "hh-multicompartment"
SOURCE = Path(__file__).resolve()
PARAMETERS = {
    key: value for key, value in POINT_MODELS["hh"]["parameters"].items()
    if key not in {"diameter_um", "length_um"}
}
PARAMETERS["axial_resistivity_ohm_cm"] = 100.0
MODEL = {
    "name": "Hodgkin–Huxley (H–H) · multicompartment",
    "solver": "NEURON built-in hh · reconstructed cables",
    "parameters": PARAMETERS,
}
PROFILE_NAME = "Classical Hodgkin–Huxley · uniform channel densities"


def effective_parameters(overrides):
    parameters = {**PARAMETERS, **overrides}
    parameters["gl_s_cm2"] *= parameters.pop("passive_leak_scale", 1)
    return parameters


def load_profile(h, neuron, overrides):
    h.load_file("stdrun.hoc")
    h.load_file("import3d.hoc")
    parameters = effective_parameters(overrides)

    class Profile:
        def biophys(self, cell):
            # The legacy L2/3 runner sets a regional temperature before cell creation.
            h.celsius = parameters["temperature_c"]
            for section in cell.sections:
                section.Ra = parameters["axial_resistivity_ohm_cm"]
                section.cm = parameters["cm_uf_cm2"]
                section.insert("hh")
                section.ena = parameters["sodium_reversal_mv"]
                section.ek = parameters["potassium_reversal_mv"]
                section.gnabar_hh = parameters["gna_s_cm2"]
                section.gkbar_hh = parameters["gk_s_cm2"]
                section.gl_hh = parameters["gl_s_cm2"]
                section.el_hh = parameters["leak_reversal_mv"]

    # The shared Minnie runner expects a source revision in its summary.
    return {"commit": neuron.__version__}, Profile()


def annotate(output, overrides):
    from neuron import h

    parameters = effective_parameters(overrides)
    if h.celsius != parameters["temperature_c"]:
        raise RuntimeError("H–H simulation temperature differed from its profile")
    path = output / "long_protocol/summary.json"
    summary = json.loads(path.read_text())
    for key in ("modeldb_id", "source_commit", "profile_sha256", "profile_source"):
        summary.pop(key, None)
    summary.update(
        scope="Classical Hodgkin–Huxley membrane on reconstructed SWC cables",
        biophysics_profile=PROFILE_NAME, solver=MODEL["solver"],
        temperature_c=parameters["temperature_c"], hh_parameters=parameters,
    )
    summary["assumptions"] = [
        item for item in summary.get("assumptions", [])
        if not item.startswith(("One published L4", "The same published", "Temperature is the published"))
    ]
    summary["assumptions"].append(
        f"The same classical H–H channel densities are applied to all sections at {parameters['temperature_c']:g} °C."
    )
    path.write_text(json.dumps(summary, indent=2) + "\n")

    assignments = output / "cell_models.csv"
    if assignments.is_file():
        with assignments.open(newline="") as stream:
            reader = csv.DictReader(stream)
            fields, cells = reader.fieldnames, list(reader)
        with assignments.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fields)
            writer.writeheader()
            writer.writerows({**cell, "electrical_profile": PROFILE_NAME} for cell in cells)
