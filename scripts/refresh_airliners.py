"""Rebuild the airliner indexes shipped in airport_board/data/.

Run by hand when you want newer registrations (a few times a year is plenty):

    python3 scripts/refresh_airliners.py                       # downloads both sources
    python3 scripts/refresh_airliners.py --opensky db.csv --tar1090 aircraft.csv.gz   # local copies
    python3 scripts/refresh_airliners.py --only tar1090        # or --only opensky

Two sources, two files, each complete for airliners (the type-code filter is
_AIRLINER_RE in server.py) and with every column the source publishes:

* data/airliners.tsv          OpenSky aircraft database (~94 MB CSV)
* data/tar1090_airliners.tsv  tar1090-db / Mictronics (~9 MB gz, ';' separated)

server.py looks an aircraft up in the first, then the second. Output is
TSV with a header row, sorted by icao24, so the git diff stays small. Tabs
and newlines inside a field are flattened to spaces.
"""
import argparse
import csv
import gzip
import importlib.util
import io
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "airport_board" / "data"
OPENSKY_URL = "https://opensky-network.org/datasets/metadata/aircraftDatabase.csv"
TAR1090_URL = "https://github.com/wiedehopf/tar1090-db/raw/refs/heads/csv/aircraft.csv.gz"
# tar1090's CSV has no header row; the 8th column is always empty.
TAR1090_COLUMNS = ["icao24", "registration", "typecode", "flags", "model", "year", "owner"]

spec = importlib.util.spec_from_file_location("ab_server", ROOT / "airport_board" / "server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def clean(v: str) -> str:
    return " ".join(v.replace("\t", " ").split())


def open_url(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "tesserae/0.1 (+airport_board refresh)"})
    return urllib.request.urlopen(req, timeout=120)


def write(name: str, head: list[str], found: dict[str, list[str]]) -> None:
    out = DATA / name
    DATA.mkdir(exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as fh:
        fh.write("\t".join(head) + "\n")
        for key in sorted(found):
            fh.write("\t".join(found[key]) + "\n")
    print(f"{len(found):6d} airliners, {len(head)} columns -> {out}", file=sys.stderr)


def build_opensky(path: str | None) -> None:
    raw = open(path, "rb") if path else open_url(OPENSKY_URL)
    with io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="") as fh:
        rows = csv.reader(fh)
        head = [h.strip() for h in next(rows)]
        i_hex, i_type = (head.index(c) for c in ("icao24", "typecode"))
        found: dict[str, list[str]] = {}
        for row in rows:
            if len(row) > max(i_hex, i_type) and row[i_hex] and server._AIRLINER_RE.match(row[i_type].strip()):
                row = (row + [""] * len(head))[: len(head)]
                row[i_hex] = row[i_hex].lower()
                found[row[i_hex]] = [clean(v) for v in row]
    write("airliners.tsv", head, found)


def build_tar1090(path: str | None) -> None:
    raw = open(path, "rb") if path else open_url(TAR1090_URL)
    found: dict[str, list[str]] = {}
    with gzip.open(raw, "rt", encoding="utf-8", errors="replace", newline="") as fh:
        for line in fh:
            cols = line.rstrip("\r\n").split(";")
            if len(cols) < 3 or not cols[0] or not server._AIRLINER_RE.match(cols[2].strip()):
                continue
            cols = (cols + [""] * len(TAR1090_COLUMNS))[: len(TAR1090_COLUMNS)]
            cols[0] = cols[0].lower()
            found[cols[0]] = [clean(v) for v in cols]
    write("tar1090_airliners.tsv", TAR1090_COLUMNS, found)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--opensky", help="local OpenSky aircraftDatabase.csv instead of downloading")
    ap.add_argument("--tar1090", help="local tar1090 aircraft.csv.gz instead of downloading")
    ap.add_argument("--only", choices=("opensky", "tar1090"))
    a = ap.parse_args()
    if a.only != "tar1090":
        build_opensky(a.opensky)
    if a.only != "opensky":
        build_tar1090(a.tar1090)
