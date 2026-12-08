"""Prepare the supplied mouse cortex ZIP for the Studio catalog."""
import argparse
from collections import Counter
import csv
import io
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from zipfile import ZipFile


GROUPS = {
    "SWC_Excitatory_L23": ("Layer 2/3 excitatory", "E"),
    "SWC_Excitatory_L4": ("Layer 4 excitatory", "E"),
    "SWC_Excitatory_L5": ("Layer 5 excitatory", "E"),
    "SWC_Excitatory_L6": ("Layer 6 excitatory", "E"),
    "SWC_Inhibitory_Basket": ("Basket inhibitory", "I"),
    "SWC_Inhibitory_Bipolar": ("Bipolar inhibitory", "I"),
    "SWC_Inhibitory_Martinotti": ("Martinotti inhibitory", "I"),
    "SWC_Inhibitory_Unsure": ("Unclassified inhibitory", "I"),
}
TABLES = {"L23_all.csv", "L4_all.csv", "L5_all.csv", "L6_all.csv"}


def prepare(archive, output):
    output.mkdir()
    morphologies = output / "swc"
    morphologies.mkdir()
    cells, tables = {}, {}
    with ZipFile(archive) as source:
        for name in source.namelist():
            parts = Path(name).parts
            path = Path(name)
            if len(parts) == 2 and path.name in TABLES:
                if path.name in tables:
                    raise ValueError(f"Duplicate contact table {path.name}")
                tables[path.name] = name
            if len(parts) != 3 or parts[1] not in GROUPS or path.suffix != ".swc":
                continue
            root = path.stem
            if not re.fullmatch(r"[0-9]{1,20}", root) or root in cells:
                raise ValueError(f"Invalid or duplicate root ID {root}")
            cells[root] = GROUPS[parts[1]]
            with source.open(name) as swc, (morphologies / path.name).open("wb") as target:
                shutil.copyfileobj(swc, target)
        if set(tables) != TABLES or set(cells.values()) != set(GROUPS.values()):
            raise ValueError("The complete archive needs all four contact tables and eight cell groups")
        with (output / "cells.csv").open("w", newline="") as target:
            writer = csv.writer(target)
            writer.writerow(("root_id", "cell_type", "ei_class"))
            writer.writerows((root, *cells[root]) for root in sorted(cells))
        fields = None
        seen = set()
        totals = {}
        internal = 0
        with (output / "contacts.csv").open("w", newline="") as target:
            writer = csv.writer(target)
            for table, member in sorted(tables.items()):
                with io.TextIOWrapper(source.open(member), encoding="utf-8-sig", newline="") as stream:
                    reader = csv.DictReader(stream)
                    if fields is None:
                        fields = reader.fieldnames
                        required = {"pre_pt_root_id", "post_pt_root_id"} | {
                            f"{side}_pt_position_{axis}" for side in ("pre", "post") for axis in "xyz"
                        }
                        if not required.issubset(fields or ()):
                            raise ValueError("Missing synapse endpoint fields")
                        writer.writerow(fields)
                    elif set(reader.fieldnames or ()) != set(fields):
                        raise ValueError(f"Inconsistent contact fields in {table}")
                    totals[table] = 0
                    for row in reader:
                        totals[table] += 1
                        contact = tuple(row[field] for field in fields)
                        if contact in seen:
                            continue
                        writer.writerow(contact)
                        seen.add(contact)
                        internal += row["pre_pt_root_id"] in cells and row["post_pt_root_id"] in cells
    return {
        "source": archive.name,
        "morphologies": len(cells),
        "cell_groups": dict(Counter(label for label, _ in cells.values())),
        "table_rows": totals,
        "unique_contacts": len(seen),
        "contacts_with_both_morphologies": internal,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"Output exists: {args.output}")
    with TemporaryDirectory(dir=args.output.parent) as stage:
        prepared = Path(stage) / "archive"
        summary = prepare(args.archive, prepared)
        (prepared / "source.json").write_text(json.dumps(summary, indent=2) + "\n")
        prepared.rename(args.output)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
