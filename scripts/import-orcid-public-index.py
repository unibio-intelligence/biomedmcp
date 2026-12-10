#!/usr/bin/env python3
"""Compile the pinned CC0 DOI–ORCID Index into a read-only iD membership index."""

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

from biomedmcp.native.orcid_snapshot import APPLICATION_ID, DATASET, PROFILE_COUNT, SNAPSHOT_DATE, numeric_id

PUBLISHER_BYTES = 1_487_476_593
PUBLISHER_MD5 = "4f73b5412d5ec405d349bd4727934f8a"
MEMBER = re.compile(r"doi_orcid_index_2026/[0-9]+-[0-9]+\.csv")
VALUE = re.compile(r"\[([0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X])\]$")


def parse_shard(stream):
    seen = set()
    rows = csv.reader(stream, strict=True)
    if next(rows, None) != ["id", "value"]:
        raise ValueError("Unexpected DOI–ORCID Index CSV header.")
    for row in rows:
        match = VALUE.search(row[1]) if len(row) == 2 else None
        if match is None:
            raise ValueError("Unexpected DOI–ORCID Index record shape.")
        seen.add(match[1])
        if len(seen) > 60_000:
            raise ValueError("Too many iDs in an ORCID snapshot shard.")
    if not seen:
        raise ValueError("Unexpected empty ORCID snapshot shard.")
    return sorted(numeric_id(identifier) for identifier in seen)


def compile_index(input_file, output):
    with closing(sqlite3.connect(output)) as db:
        db.execute("PRAGMA journal_mode=OFF")
        db.execute(f"PRAGMA application_id={APPLICATION_ID}")
        db.execute("CREATE TABLE profiles (id INTEGER PRIMARY KEY)")
        db.execute("CREATE TABLE manifest (snapshot_date TEXT NOT NULL, profile_count INTEGER NOT NULL)")
        with tarfile.open(fileobj=input_file, mode="r|gz") as archive:
            names = set()
            for member in archive:
                if member.isdir() and member.name == "doi_orcid_index_2026":
                    continue
                if (not member.isfile() or not MEMBER.fullmatch(member.name) or member.name in names
                        or len(names) >= 1_000 or not 0 < member.size < 256_000_000):
                    raise ValueError("Unexpected member in the ORCID snapshot archive.")
                names.add(member.name)
                with archive.extractfile(member) as stream:
                    batch = parse_shard(line.decode("utf-8") for line in stream)
                db.executemany("INSERT INTO profiles (id) VALUES (?) ON CONFLICT(id) DO NOTHING",
                               ((number,) for number in batch))
        actual = db.execute("SELECT count(*) FROM profiles").fetchone()[0]
        if actual != PROFILE_COUNT:
            raise ValueError(f"Expected {PROFILE_COUNT} ORCID iDs, found {actual}.")
        db.execute("INSERT INTO manifest VALUES (?, ?)", (SNAPSHOT_DATE, actual))
        db.commit()
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("ORCID snapshot index failed SQLite integrity verification.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with args.archive.open("rb") as source:
        if (os.fstat(source.fileno()).st_size != PUBLISHER_BYTES
                or hashlib.file_digest(source, lambda: hashlib.md5(usedforsecurity=False)).hexdigest() != PUBLISHER_MD5):
            raise SystemExit("The input does not match the publisher's ORCID-derived archive.")
        source.seek(0)
        with tempfile.TemporaryDirectory(dir=args.output.parent) as directory:
            staged = Path(directory) / "public-orcid.sqlite"
            compile_index(source, staged)
            with staged.open("rb") as artifact:
                checksum = hashlib.file_digest(artifact, "sha256").hexdigest()
            os.link(staged, args.output)
    print(json.dumps({"snapshot_date": SNAPSHOT_DATE, "profile_count": PROFILE_COUNT, "dataset": DATASET,
                      "sha256": checksum}))


if __name__ == "__main__":
    main()
