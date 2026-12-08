"""Build a read-only query index alongside an existing Studio dataset."""
import argparse
import csv
import gzip
import json
import math
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter


SCHEMA = """
CREATE TABLE cells (
    cell_key INTEGER PRIMARY KEY,
    root_id TEXT NOT NULL UNIQUE,
    cell_type TEXT NOT NULL,
    ei_class TEXT NOT NULL,
    x_um REAL NOT NULL, y_um REAL NOT NULL, z_um REAL NOT NULL,
    eligible INTEGER NOT NULL,
    swc_path TEXT NOT NULL
);
CREATE VIRTUAL TABLE soma_bounds USING rtree(
    cell_key, min_x, max_x, min_y, max_y, min_z, max_z
);
CREATE TABLE edges (
    pre_key INTEGER NOT NULL, post_key INTEGER NOT NULL, n_syn INTEGER NOT NULL,
    PRIMARY KEY (pre_key, post_key)
) WITHOUT ROWID;
CREATE TABLE contacts (
    pre_key INTEGER NOT NULL, post_key INTEGER NOT NULL,
    pre_x_nm REAL NOT NULL, pre_y_nm REAL NOT NULL, pre_z_nm REAL NOT NULL,
    post_x_nm REAL NOT NULL, post_y_nm REAL NOT NULL, post_z_nm REAL NOT NULL
);
"""


def archive_soma(path):
    """Read the original soma and the same positive-radius flag used by Studio."""
    soma = None
    eligible = True
    with path.open() as stream:
        for line in stream:
            fields = line.partition("#")[0].split()
            if not fields:
                continue
            if soma is None and float(fields[1]) == 1:
                soma = tuple(map(float, fields[2:5]))
            eligible &= float(fields[5]) > 0
    if soma is None or not all(map(math.isfinite, soma)):
        raise ValueError(f"{path} needs a finite soma position")
    return (*soma, int(eligible))


def cells(source, kind):
    minnie = kind.startswith("minnie")
    data, folder = {
        "minnie": ("column/nodes.csv", "reconstructions/swc"),
        "minnie-volume": ("data/nodes.csv", "morphologies/swc"),
        "cortical-archive": ("cells.csv", "swc"),
    }[kind]
    metadata = source / data
    with metadata.open(newline="") as stream:
        for row in csv.DictReader(stream):
            root = row["root_id"]
            if not root.isascii() or not root.isdecimal():
                raise ValueError(f"Invalid root ID {root!r}")
            swc = f"{folder}/{root}.swc"
            if not (source / swc).is_file():
                raise ValueError(f"Missing morphology {swc}")
            if minnie:
                soma = tuple(float(row[f"{axis}_um"]) for axis in "xyz")
                if not all(map(math.isfinite, soma)):
                    raise ValueError(f"Invalid soma position for {root}")
                yield (root, row["manual_cell_type"], row["ei_class"], *soma, 1, swc)
            else:
                yield (root, row["cell_type"], row["ei_class"], *archive_soma(source / swc), swc)


def source_sizes(source):
    result = {"cell_metadata_and_manifests": 0, "morphologies": 0,
              "aggregate_edges": 0, "synapse_contacts": 0}
    for path in source.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix == ".swc":
            category = "morphologies"
        elif path.name == "edges.csv":
            category = "aggregate_edges"
        elif path.name in {"contacts.csv", "synapses.csv.gz"}:
            category = "synapse_contacts"
        else:
            category = "cell_metadata_and_manifests"
        result[category] += path.stat().st_size
    return result


def build(source, kind, output):
    started = perf_counter()
    minnie = kind.startswith("minnie")
    edges_path = {
        "minnie": source / "column/edges.csv",
        "minnie-volume": source / "data/edges.csv",
    }.get(kind)
    contacts_file = {
        "minnie": "column/synapses.csv.gz",
        "cortical-archive": "contacts.csv",
    }.get(kind)
    input_contacts = 0
    indexed_contacts = 0
    with sqlite3.connect(output / "dataset.sqlite3") as db:
        db.executescript(SCHEMA)
        db.execute("PRAGMA user_version = 1")
        db.executemany(
            "INSERT INTO cells(root_id, cell_type, ei_class, x_um, y_um, z_um, eligible, swc_path) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", cells(source, kind))
        db.execute("INSERT INTO soma_bounds SELECT cell_key, x_um, x_um, y_um, y_um, z_um, z_um FROM cells")
        keys = dict(db.execute("SELECT root_id, cell_key FROM cells"))
        if not keys:
            raise ValueError("Dataset has no cells")

        def contacts(reader):
            nonlocal input_contacts, indexed_contacts
            for row in reader:
                input_contacts += 1
                pre = keys.get(row["pre_pt_root_id"])
                post = keys.get(row["post_pt_root_id"])
                if pre is None or post is None:
                    continue
                point = tuple(float(row[f"{side}_pt_position_{axis}"])
                              for side in ("pre", "post") for axis in "xyz")
                if not all(map(math.isfinite, point)):
                    raise ValueError(f"{contact_path}: non-finite coordinates at row {reader.line_num}")
                indexed_contacts += 1
                yield (pre, post, *point)

        if contacts_file:
            contact_path = source / contacts_file
            open_csv = (gzip.open(contact_path, "rt", newline="") if minnie else contact_path.open(newline=""))
            with open_csv as stream:
                db.executemany("INSERT INTO contacts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                               contacts(csv.DictReader(stream)))
        if edges_path:
            with edges_path.open(newline="") as stream:
                pairs = ((keys[row["pre_pt_root_id"]], keys[row["post_pt_root_id"]], int(row["n_syn"]))
                         for row in csv.DictReader(stream)
                         if row["pre_pt_root_id"] in keys and row["post_pt_root_id"] in keys)
                db.executemany("INSERT INTO edges VALUES (?, ?, ?) "
                               "ON CONFLICT DO UPDATE SET n_syn = n_syn + excluded.n_syn", pairs)
        else:
            db.execute("INSERT INTO edges SELECT pre_key, post_key, count(*) FROM contacts GROUP BY pre_key, post_key")
        db.execute("CREATE INDEX edges_by_post ON edges(post_key)")
        db.execute(
            "CREATE TABLE degrees AS "
            "WITH incoming AS (SELECT post_key AS cell_key, sum(n_syn) AS total FROM edges GROUP BY post_key), "
            "outgoing AS (SELECT pre_key AS cell_key, sum(n_syn) AS total FROM edges GROUP BY pre_key) "
            "SELECT c.cell_key, coalesce(incoming.total, 0) AS incoming, coalesce(outgoing.total, 0) AS outgoing "
            "FROM cells c LEFT JOIN incoming USING (cell_key) LEFT JOIN outgoing USING (cell_key)")
        db.execute("CREATE INDEX contacts_by_pre ON contacts(pre_key)")
        db.execute("CREATE INDEX contacts_by_post ON contacts(post_key)")
        db.execute("ANALYZE")
        edges, edge_synapses = db.execute("SELECT count(*), sum(n_syn) FROM edges").fetchone()
        eligible, = db.execute("SELECT sum(eligible) FROM cells").fetchone()
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("Integrity check failed")
        db.commit()
    breakdown = source_sizes(source)
    return {
        "format_version": 1, "dataset_kind": kind,
        "cells": len(keys), "eligible_cells": eligible, "directed_edges": edges,
        "graph_synapse_count": edge_synapses or 0,
        "input_contact_rows": input_contacts if contacts_file else None,
        "indexed_contacts": indexed_contacts if contacts_file else None,
        "source_bytes_by_category": breakdown, "source_bytes": sum(breakdown.values()),
        "index_bytes": (output / "dataset.sqlite3").stat().st_size,
        "preparation_seconds": round(perf_counter() - started, 3),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("minnie", "minnie-volume", "cortical-archive"))
    parser.add_argument("source", type=Path, help="Existing Studio dataset directory")
    parser.add_argument("output", type=Path, help="New output directory outside the source")
    args = parser.parse_args()
    source, output = args.source.resolve(strict=True), args.output.resolve()
    if output.exists() or output.is_relative_to(source):
        parser.error("Output must be a new directory outside the source dataset")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        index = Path(temp) / "index"
        index.mkdir()
        details = build(source, args.kind, index)
        report = json.dumps(details, indent=2) + "\n"
        (index / "size-report.json").write_text(report)
        index.rename(output)
    print(report, end="")


if __name__ == "__main__":
    main()
