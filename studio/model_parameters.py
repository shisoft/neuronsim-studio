"""Model revision parameters understood by both NeuronSim entry points."""
import math

LIF_DEFAULTS = {"rest_mv": -65.0, "reset_mv": -65.0, "threshold_mv": -50.0,
                "capacitance_nf": 0.2, "leak_us": 0.01, "refractory_ms": 2.0}

PARAMETERS = {
    "potassium_reversal_mv": {
        "name": "Potassium reversal (mV)", "min": -130, "max": -20, "step": 0.1,
        "description": "Sets Eₖ in compartments with a potassium ion mechanism.",
    },
    "sodium_reversal_mv": {
        "name": "Sodium reversal (mV)", "min": 0, "max": 120, "step": 0.1,
        "description": "Sets Eₙₐ in compartments with a sodium ion mechanism.",
    },
    "dendritic_ih_scale": {
        "name": "Dendritic Ih multiplier", "min": 0, "max": 5, "step": 0.01,
        "description": "Scales existing Ih conductance in basal and apical dendrites.",
    },
    "passive_leak_scale": {
        "name": "Passive leak multiplier", "min": 0, "max": 5, "step": 0.01,
        "description": "Scales existing passive leak across the cell.",
    },
}
MORPHOLOGY_PARAMETERS = frozenset(PARAMETERS)
PARAMETERS.update({
    key: {"name": name, "min": low, "max": high, "description": description}
    for key, name, low, high, description in (
        ("rest_mv", "Resting voltage (mV)", -120, 0, "Leak reversal and initial voltage."),
        ("reset_mv", "Reset voltage (mV)", -120, 0, "Voltage immediately after a spike."),
        ("threshold_mv", "Spike threshold (mV)", -100, 0, "Voltage that triggers a spike."),
        ("capacitance_nf", "Membrane capacitance (nF)", 0.001, 5, "Capacitance of the single compartment."),
        ("leak_us", "Leak conductance (µS)", 0.0001, 1, "Linear membrane leak conductance."),
        ("refractory_ms", "Refractory period (ms)", 0, 50, "Time held at reset voltage after each spike."),
    )
})


def runtime_parameters(runtime):
    if runtime in {"hh", "hh-multicompartment"}:
        return MORPHOLOGY_PARAMETERS - {"dendritic_ih_scale"}
    if runtime == "lif":
        return LIF_DEFAULTS.keys()
    return MORPHOLOGY_PARAMETERS


def validate_overrides(overrides, runtime=None):
    if not isinstance(overrides, dict) or overrides.keys() - runtime_parameters(runtime):
        raise ValueError("Choose supported model parameters")
    result = {}
    for key, value in overrides.items():
        param = PARAMETERS[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{param['name']} must be a number")
        if not param["min"] <= value <= param["max"] or not math.isfinite(value):
            raise ValueError(f"{param['name']} must be from {param['min']} to {param['max']}")
        result[key] = value
    if runtime == "lif":
        values = {**LIF_DEFAULTS, **result}
        if max(values["reset_mv"], values["rest_mv"]) >= values["threshold_mv"]:
            raise ValueError("Resting and reset voltages must be below the spike threshold")
    return result


def apply_overrides(h, cell, overrides):
    """Apply requested changes after the runtime assigns its native profile."""
    for key, ion, attr in (
        ("potassium_reversal_mv", "k_ion", "ek"),
        ("sodium_reversal_mv", "na_ion", "ena"),
    ):
        if key in overrides:
            for section in cell.sections:
                if h.ismembrane(ion, sec=section):
                    setattr(section, attr, overrides[key])

    if "dendritic_ih_scale" in overrides:
        for region in ("dend", "apic"):
            for section in getattr(cell, region, ()):
                if h.ismembrane("Ih", sec=section):
                    for segment in section:
                        segment.Ih.gIhbar *= overrides["dendritic_ih_scale"]

    if "passive_leak_scale" in overrides:
        for section in cell.sections:
            if h.ismembrane("pas", sec=section):
                for segment in section:
                    segment.pas.g *= overrides["passive_leak_scale"]
