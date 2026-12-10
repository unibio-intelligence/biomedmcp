"""Exact identifier lookup in a verified, optional CC0 ORCID snapshot index."""

import asyncio
import hashlib
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from ..errors import ResearchError

SNAPSHOT_DATE = "2026-10-13"
DATASET = "https://doi.org/10.5281/zenodo.24499341"
ORCID_RELEASE = "https://doi.org/10.23640/07243.34697766.v1"
TERMS = "https://info.orcid.org/public-data-file-use-policy/"
LICENSE = "https://creativecommons.org/publicdomain/zero/1.0/"
PROFILE_COUNT = 31_152_265
APPLICATION_ID = 0x4F524349
IDENTIFIER = re.compile(r"[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]")


def numeric_id(value: str) -> int:
    if not IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid ORCID iD.")
    digits = value.replace("-", "")
    total = 0
    for digit in digits[:-1]:
        total = (total + int(digit)) * 2
    check = (12 - total % 11) % 11
    if digits[-1] != ("X" if check == 10 else str(check)):
        raise ValueError("Invalid ORCID checksum.")
    return int(digits[:-1])


def configured():
    filename = os.getenv("UBI_ORCID_PUBLIC_INDEX", "")
    checksum = os.getenv("UBI_ORCID_PUBLIC_INDEX_SHA256", "")
    path = Path(filename)
    if filename and path.is_absolute() and path.is_file() and re.fullmatch(r"[0-9a-f]{64}", checksum):
        return path, checksum
    return None


def fingerprint(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def unavailable():
    return ResearchError("source_unavailable", "The verified ORCID public snapshot is unavailable.",
                         correction="Use the original ORCID registry for the current public record.")


class OrcidSnapshot:
    """Verify the installed immutable artifact before reading records from it."""

    def __init__(self):
        self.checked = None
        self.lock = asyncio.Lock()

    @staticmethod
    def query(path, checksum, stamp, verify, identifier):
        try:
            if verify:
                with path.open("rb") as file:
                    if hashlib.file_digest(file, "sha256").hexdigest() != checksum:
                        raise unavailable()
            if fingerprint(path) != stamp:
                raise unavailable()
            uri = path.as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                if db.execute("PRAGMA application_id").fetchone() != (APPLICATION_ID,):
                    raise unavailable()
                if db.execute("SELECT snapshot_date, profile_count FROM manifest").fetchone() != (
                    SNAPSHOT_DATE, PROFILE_COUNT,
                ):
                    raise unavailable()
                found = db.execute("SELECT 1 FROM profiles WHERE id = ?", (identifier,)).fetchone() is not None
            if fingerprint(path) != stamp:
                raise unavailable()
            return found
        except (OSError, sqlite3.Error):
            raise unavailable() from None

    async def lookup(self, orcid):
        try:
            identifier = numeric_id(orcid)
        except ValueError:
            raise ResearchError("invalid_identifier", "Use an ORCID iD with a valid checksum.") from None
        if (settings := configured()) is None:
            raise unavailable()
        path, checksum = settings
        try:
            stamp = fingerprint(path)
        except OSError:
            raise unavailable() from None
        expected = settings, stamp
        if expected != self.checked:
            async with self.lock:
                found = await asyncio.to_thread(self.query, path, checksum, stamp, expected != self.checked, identifier)
                self.checked = expected
        else:
            found = await asyncio.to_thread(self.query, path, checksum, stamp, False, identifier)
        original = "https://orcid.org/" + orcid
        result = {
            "source": "orcid", "source_release": "ORCID Public Data File 2026 (" + SNAPSHOT_DATE + ")",
            "records": [{"id": orcid, "url": original}] if found else [],
            "url": original, "snapshot_date": SNAPSHOT_DATE,
            "dataset": {"url": DATASET, "primary_source": ORCID_RELEASE, "license": LICENSE},
            "interpretation": "Exact iD membership in the dated public snapshot. Open the original profile for "
                              "current public information.",
        }
        result["snapshot_membership"] = "listed" if found else "not_listed"
        if not found:
            result["section_outcomes"] = {"current_registry_membership": "unavailable"}
            result["warnings"] = ["The iD is absent from this dated index. It may be present in the current ORCID registry."]
        return result
