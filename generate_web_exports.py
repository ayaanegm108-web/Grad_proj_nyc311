#!/usr/bin/env python3
import io
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

DATA_DIR = Path(os.environ.get("DATA_DIR", "data/raw"))
OUT_DIR = Path(os.environ.get("WEB_OUT_DIR", str(DATA_DIR / "web")))
SLA_HOURS = float(os.environ.get("SLA_HOURS", "24"))
SLA_TARGET_PCT = float(os.environ.get("SLA_TARGET_PCT", "85.0"))
SAMPLE_SIZE = int(os.environ.get("SAMPLE_SIZE", "300"))
LIVE_SHEET_ID = os.environ.get("LIVE_SHEET_ID", "1nXHKkIhFyp4a3JlIIOUhPUsqRNXywXumq_HfNrE2jRg")
LIVE_SHEET_CSV_URL = os.environ.get(
    "LIVE_SHEET_CSV_URL",
    f"https://docs.google.com/spreadsheets/d/{LIVE_SHEET_ID}/export?format=csv",
)

LIMITS_BYTES = {
    "summary-kpis.json": 20 * 1024,
    "sample-311-requests.json": 150 * 1024,
    "schema-metadata.json": 15 * 1024,
}

SOURCE_COLUMNS = [
    "unique_key", "created_date", "closed_date", "status", "open_data_channel_type",
    "agency", "agency_name", "complaint_type", "borough", "incident_zip",
    "latitude", "longitude",
]

SECTORS = ["Roads & Traffic", "Housing & Buildings", "Public Health & Environment", "Water & Sewer"]
BOROUGHS = {
    "BROOKLYN": "Brooklyn",
    "QUEENS": "Queens",
    "BRONX": "Bronx",
    "MANHATTAN": "Manhattan",
    "STATEN ISLAND": "Staten Island",
}
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
METRICS = ["n", "closed", "open", "valid", "hrs", "within"]

ROADS_KEYWORDS = ("traffic", "street", "parking", "driveway", "pothole", "highway", "taxi", "signal")
WATER_KEYWORDS = ("water", "sewer", "plumbing", "leak")
HOUSING_KEYWORDS = ("building", "elevator", "electric", "housing", "paint", "door")


def log(message):
    print(f"[web-exports] {message}", flush=True)


def sector_of(complaint_type):
    text = (complaint_type or "").lower()
    if "heat" in text or "hot water" in text:
        return "Housing & Buildings"
    if any(k in text for k in ROADS_KEYWORDS):
        return "Roads & Traffic"
    if any(k in text for k in WATER_KEYWORDS):
        return "Water & Sewer"
    if any(k in text for k in HOUSING_KEYWORDS):
        return "Housing & Buildings"
    return "Public Health & Environment"


def pct(numerator, denominator):
    return round(100.0 * float(numerator) / float(denominator), 2) if denominator else None


def mean(total, count):
    return round(float(total) / float(count), 2) if count else None


def list_source_files(data_dir):
    manifest = data_dir / "manifest.txt"
    if manifest.exists():
        names = [line.strip() for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
        names = list(dict.fromkeys(names))
        files = []
        for name in names:
            path = data_dir / name
            if path.exists():
                files.append(path)
            else:
                log(f"WARNING: listed in manifest but missing on disk: {name}")
        return files
    return sorted(data_dir.glob("*.csv.gz"))


def clean_text(series, upper=False, fallback=""):
    cleaned = series.fillna("").astype(str).str.replace(r"[\x00-\x1f]", "", regex=True).str.strip()
    if upper:
        cleaned = cleaned.str.upper()
    return cleaned.where(cleaned != "", fallback)


def load_and_clean(path):
    frame = pd.read_csv(
        path,
        dtype=str,
        compression="gzip",
        usecols=lambda column: column in SOURCE_COLUMNS,
    ).reindex(columns=SOURCE_COLUMNS)

    frame["unique_key"] = clean_text(frame["unique_key"])
    frame = frame[frame["unique_key"] != ""].copy()

    frame["created_date"] = pd.to_datetime(frame["created_date"], errors="coerce")
    frame = frame[frame["created_date"].notna()].copy()
    frame["closed_date"] = pd.to_datetime(frame["closed_date"], errors="coerce")

    frame["status"] = clean_text(frame["status"], fallback="Unspecified")
    frame["agency"] = clean_text(frame["agency"], upper=True, fallback="UNSPECIFIED")
    frame["agency_name"] = clean_text(frame["agency_name"], fallback="Unspecified")
    frame["channel"] = clean_text(frame["open_data_channel_type"], upper=True, fallback="UNKNOWN")
    frame["complaint_type"] = clean_text(frame["complaint_type"], fallback="Unspecified").str.title()

    borough_raw = clean_text(frame["borough"], upper=True, fallback="UNSPECIFIED")
    frame["borough"] = borough_raw.where(borough_raw.isin(BOROUGHS.keys()), "UNSPECIFIED")

    zip_raw = frame["incident_zip"].fillna("").astype(str).str.strip()
    frame["incident_zip"] = zip_raw.where(zip_raw.str.fullmatch(r"\d{5}"), "Not Specified")

    frame["latitude"] = pd.to_numeric(frame["latitude"], errors="coerce")
    frame["longitude"] = pd.to_numeric(frame["longitude"], errors="coerce")

    sector_map = {value: sector_of(value) for value in frame["complaint_type"].unique()}
    frame["Service_Sector"] = frame["complaint_type"].map(sector_map)

    is_closed = frame["status"] == "Closed"
    valid = is_closed & frame["closed_date"].notna() & (frame["closed_date"] >= frame["created_date"])
    hours = (frame["closed_date"] - frame["created_date"]).dt.total_seconds() / 3600.0
    frame["resolution_hours"] = hours.where(valid)

    frame["n"] = 1
    frame["closed"] = is_closed.astype(int)
    frame["open"] = (~is_closed).astype(int)
    frame["valid"] = valid.astype(int)
    frame["hrs"] = frame["resolution_hours"].fillna(0.0)
    frame["within"] = (valid & (frame["resolution_hours"] <= SLA_HOURS)).astype(int)
    frame["month"] = frame["created_date"].dt.strftime("%Y-%m")
    return frame


def add_grouped(store, name, frame, keys):
    grouped = frame.groupby(keys, dropna=False)[METRICS].sum()
    store[name] = grouped if name not in store else store[name].add(grouped, fill_value=0)


def stats_from_row(row):
    n, closed, valid = row["n"], row["closed"], row["valid"]
    return {
        "count": int(n),
        "closed": int(closed),
        "open": int(row["open"]),
        "closureRatePct": pct(closed, n),
        "avgResolutionHrs": mean(row["hrs"], valid),
        "slaCompliancePct": pct(row["within"], valid),
    }


def row_or_zero(table, key):
    if key in table.index:
        return table.loc[key]
    return pd.Series({metric: 0 for metric in METRICS})


def build_aggregates(files):
    seen = np.empty(0, dtype=np.uint64)
    totals = {}
    store = {}
    hour_grid = np.zeros((7, 24), dtype=np.int64)
    hours_chunks = []
    latest = None
    agency_names = {}
    complaint_types = set()
    zip_codes = set()
    created_min = None
    created_max = None
    sample_columns = [
        "unique_key", "created_date", "closed_date", "status", "agency", "complaint_type",
        "Service_Sector", "borough", "incident_zip", "resolution_hours", "latitude", "longitude",
    ]

    for index, path in enumerate(files, start=1):
        started = time.time()
        frame = load_and_clean(path)

        hashes = pd.util.hash_array(frame["unique_key"].to_numpy(dtype=object))
        fresh = ~pd.Series(hashes).duplicated().to_numpy() & ~np.isin(hashes, seen)
        frame = frame[fresh]
        seen = np.concatenate([seen, hashes[fresh]])
        if frame.empty:
            continue

        for metric in METRICS:
            totals[metric] = totals.get(metric, 0) + float(frame[metric].sum())

        add_grouped(store, "sector", frame, ["Service_Sector"])
        add_grouped(store, "borough", frame, ["borough"])
        add_grouped(store, "agency", frame, ["agency"])
        add_grouped(store, "channel", frame, ["channel"])
        add_grouped(store, "month", frame, ["month"])

        np.add.at(
            hour_grid,
            (frame["created_date"].dt.dayofweek.to_numpy(), frame["created_date"].dt.hour.to_numpy()),
            1,
        )
        hours_chunks.append(frame["resolution_hours"].dropna().to_numpy(dtype=np.float32))

        for agency, name in frame.drop_duplicates("agency")[["agency", "agency_name"]].itertuples(index=False):
            agency_names.setdefault(agency, name)
        complaint_types.update(frame["complaint_type"].unique())
        zip_codes.update(frame["incident_zip"].unique())
        chunk_min, chunk_max = frame["created_date"].min(), frame["created_date"].max()
        created_min = chunk_min if created_min is None else min(created_min, chunk_min)
        created_max = chunk_max if created_max is None else max(created_max, chunk_max)

        candidate = frame[sample_columns]
        latest = candidate if latest is None else pd.concat([latest, candidate], ignore_index=True)
        latest = latest.nlargest(SAMPLE_SIZE, "created_date")

        log(f"{index}/{len(files)} {path.name}: +{len(frame):,} rows ({time.time() - started:.1f}s)")

    if latest is None or totals.get("n", 0) == 0:
        raise RuntimeError("no valid rows found; refusing to publish empty exports")

    all_hours = np.concatenate(hours_chunks) if hours_chunks else np.empty(0, dtype=np.float32)
    return {
        "seen_count": int(len(seen)),
        "totals": totals,
        "store": store,
        "hour_grid": hour_grid,
        "hours": all_hours,
        "latest": latest,
        "agency_names": agency_names,
        "complaint_types": complaint_types,
        "zip_codes": zip_codes,
        "created_min": created_min,
        "created_max": created_max,
    }


def build_summary(agg, source_file_count):
    totals = agg["totals"]
    total = totals["n"]
    valid = totals["valid"]
    store = agg["store"]
    hours = agg["hours"]

    sectors = []
    for sector in SECTORS:
        entry = {"sector": sector}
        entry.update(stats_from_row(row_or_zero(store["sector"], sector)))
        sectors.append(entry)

    boroughs = []
    for key, label in BOROUGHS.items():
        row = row_or_zero(store["borough"], key)
        boroughs.append({
            "borough": label,
            "count": int(row["n"]),
            "open": int(row["open"]),
            "closureRatePct": pct(row["closed"], row["n"]),
            "avgWaitHrs": mean(row["hrs"], row["valid"]),
        })
    other_boroughs = int(total - sum(item["count"] for item in boroughs))

    agency_table = store["agency"].sort_values("n", ascending=False).head(10)
    top_agencies = []
    for agency, row in agency_table.iterrows():
        entry = {"agency": agency, "agencyName": agg["agency_names"].get(agency, agency)}
        entry.update(stats_from_row(row))
        top_agencies.append(entry)

    channel_table = store["channel"].sort_values("n", ascending=False)
    channels = [
        {"channel": channel, "count": int(row["n"]), "sharePct": pct(row["n"], total)}
        for channel, row in channel_table.iterrows()
    ]

    monthly = []
    for month, row in store["month"].sort_index().iterrows():
        entry = {"month": month}
        entry.update(stats_from_row(row))
        monthly.append(entry)

    grid = agg["hour_grid"]
    windows = grid.reshape(7, 12, 2).sum(axis=2)
    peak = windows.max() if windows.max() else 1
    window_labels = [f"{2 * i:02d}-{2 * i + 2:02d}" for i in range(12)]
    window_totals = windows.sum(axis=0)
    hourly = {
        "byHour": [int(value) for value in grid.sum(axis=0)],
        "windows": window_labels,
        "heatmapIndex": {
            DAYS[d]: [int(round(100.0 * windows[d, w] / peak)) for w in range(12)] for d in range(7)
        },
        "peakWindow": window_labels[int(window_totals.argmax())],
        "quietWindow": window_labels[int(window_totals.argmin())],
    }

    return {
        "lastUpdated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "dataThrough": agg["created_max"].strftime("%Y-%m-%dT%H:%M:%S"),
        "dataFrom": agg["created_min"].strftime("%Y-%m-%dT%H:%M:%S"),
        "sourceFiles": source_file_count,
        "totalRecords": int(total),
        "closedRequests": int(totals["closed"]),
        "openRequests": int(totals["open"]),
        "closureRatePct": pct(totals["closed"], total),
        "slaHoursThreshold": SLA_HOURS,
        "slaTargetPct": SLA_TARGET_PCT,
        "slaCompliancePct": pct(totals["within"], valid),
        "slaMeetsTarget": bool(valid and 100.0 * totals["within"] / valid >= SLA_TARGET_PCT),
        "openBacklogPct": pct(totals["open"], total),
        "avgResolutionHrs": mean(totals["hrs"], valid),
        "medianResolutionHrs": round(float(np.median(hours)), 2) if hours.size else None,
        "sectors": sectors,
        "boroughs": boroughs,
        "otherBoroughRecords": other_boroughs,
        "topAgencies": top_agencies,
        "channels": channels,
        "monthlyTrend": monthly,
        "hourlyIntensity": hourly,
    }


def build_sample(agg, max_bytes):
    latest = agg["latest"].sort_values("created_date", ascending=False)
    records = []
    for row in latest.itertuples(index=False):
        records.append({
            "unique_key": row.unique_key,
            "created_date": row.created_date.strftime("%Y-%m-%dT%H:%M:%S"),
            "closed_date": None if pd.isna(row.closed_date) else row.closed_date.strftime("%Y-%m-%dT%H:%M:%S"),
            "status": row.status,
            "agency": row.agency,
            "complaint_type": row.complaint_type,
            "Service_Sector": row.Service_Sector,
            "borough": row.borough,
            "incident_zip": row.incident_zip,
            "resolution_hours": None if pd.isna(row.resolution_hours) else round(float(row.resolution_hours), 2),
            "latitude": None if pd.isna(row.latitude) else round(float(row.latitude), 5),
            "longitude": None if pd.isna(row.longitude) else round(float(row.longitude), 5),
        })
    payload = {"count": len(records), "records": records}
    while len(encode(payload)) > max_bytes and records:
        records.pop()
        payload["count"] = len(records)
    return payload


FACT_COLUMNS = [
    ("unique_key", "text", "PK", "Official NYC Open Data identifier, deduplicated"),
    ("created_date", "datetime", "", "Request creation timestamp"),
    ("closed_date", "datetime", "", "Closure timestamp, null while open"),
    ("status", "text", "", "Closed, In Progress, Open, Assigned, Pending, Started, Unspecified"),
    ("open_data_channel_type", "text", "", "Intake channel"),
    ("agency", "text", "FK", "Agency code, joins Dim-Agency"),
    ("agency_name", "text", "", "Agency full name"),
    ("complaint_type", "text", "FK", "Joins Dim-service-Problem"),
    ("descriptor", "text", "", "Complaint detail"),
    ("resolution_description", "text", "", "Agency resolution text"),
    ("borough", "text", "", "Upper-cased borough"),
    ("incident_zip", "text", "FK", "5-digit ZIP or Not Specified, joins Dim-location"),
    ("location_type", "text", "", "Location category"),
    ("incident_address", "text", "", "Street address"),
    ("latitude", "decimal", "", "WGS84 latitude"),
    ("longitude", "decimal", "", "WGS84 longitude"),
    ("bridge_highway_name", "text", "", "Bridge or highway name"),
    ("vehicle_type", "text", "", "Vehicle type"),
    ("City Cleaned", "text", "", "Upper-cased city, falls back to borough"),
    ("resolution_hours", "decimal", "", "Closed minus created, only for Closed rows with closed >= created"),
    ("Service_Sector", "text", "", "Derived sector (4 values)"),
    ("created_date_key", "date", "FK", "Date part of created_date, joins Dim_Date"),
    ("Hour of Day", "int", "", "Hour of created_date"),
    ("SLA Status", "text", "", "Pending, Within SLA, Breached SLA, Unknown"),
    ("DayOfWeek", "text", "", "Short day name of created_date"),
]

LIVE_COLUMNS = [
    ("Unique Key", "text", "PK", "Ticket id written by the Apps Script"),
    ("Created Date", "text", "", "Submission time"),
    ("Borough", "text", "", "Borough"),
    ("Incident Title", "text", "", "Standardized title"),
    ("Complaint Type", "text", "", "Complaint category"),
    ("Status", "text", "", "Ticket status"),
    ("Descriptor", "text", "", "Description"),
    ("Severity", "text", "", "Moderate, High or Critical"),
    ("Street Address", "text", "", "Address text"),
    ("Latitude", "decimal", "", "Latitude"),
    ("Longitude", "decimal", "", "Longitude"),
    ("Photo URL", "text", "", "Google Drive link"),
    ("Evidence Photo", "text", "", "Thumbnail link"),
    ("Direct_Photo", "text", "", "Direct image link"),
]


def columns_meta(definition):
    return [{"name": n, "type": t, "key": k or None, "description": d} for n, t, k, d in definition]


def fetch_live_rows():
    try:
        request = urllib.request.Request(LIVE_SHEET_CSV_URL, headers={"User-Agent": "city-pulse-web-exports"})
        with urllib.request.urlopen(request, timeout=25) as response:
            raw = response.read()
        frame = pd.read_csv(io.BytesIO(raw), dtype=str)
        key_column = "Unique Key" if "Unique Key" in frame.columns else frame.columns[0]
        return int(frame[key_column].fillna("").astype(str).str.strip().ne("").sum()), "ok"
    except Exception as error:
        log(f"WARNING: live sheet unavailable ({error})")
        return None, "unavailable"


def previous_live_rows(path):
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
        return previous["tables"]["Live_Web_Reports"]["rows"]
    except Exception:
        return None


def build_schema(agg, summary, previous_path):
    live_rows, live_status = fetch_live_rows()
    if live_rows is None:
        live_rows = previous_live_rows(previous_path)
        live_status = "stale" if live_rows is not None else "unavailable"

    year_min, year_max = agg["created_min"].year, agg["created_max"].year
    calendar_days = (datetime(year_max, 12, 31) - datetime(year_min, 1, 1)).days + 1

    return {
        "lastUpdated": summary["lastUpdated"],
        "tables": {
            "Fact-NYC311-Rwquests": {
                "role": "fact",
                "rows": summary["totalRecords"],
                "grain": "one row per NYC 311 service request",
                "columns": columns_meta(FACT_COLUMNS),
            },
            "Dim-Agency": {
                "role": "dimension",
                "rows": len(agg["agency_names"]),
                "columns": columns_meta([
                    ("agency", "text", "PK", "Agency code"),
                    ("agency_name", "text", "", "Agency full name"),
                ]),
            },
            "Dim-service-Problem": {
                "role": "dimension",
                "rows": len(agg["complaint_types"]),
                "columns": columns_meta([
                    ("complaint_type", "text", "PK", "Normalized complaint type"),
                    ("Service_Sector", "text", "", "Derived sector"),
                ]),
            },
            "Dim-location": {
                "role": "dimension",
                "rows": len(agg["zip_codes"]),
                "columns": columns_meta([
                    ("incident_zip", "text", "PK", "ZIP code"),
                    ("borough", "text", "", "Most frequent borough for the ZIP"),
                ]),
            },
            "Dim_Date": {
                "role": "dimension",
                "rows": calendar_days,
                "columns": columns_meta([
                    ("Date", "date", "PK", "Calendar date"),
                    ("Month Name", "text", "", "Short month name"),
                    ("Month Num", "int", "", "Month number"),
                    ("Day Name", "text", "", "Short day name"),
                    ("Day Num", "int", "", "Weekday number, Monday = 1"),
                ]),
            },
            "Live_Web_Reports": {
                "role": "live-feed",
                "rows": live_rows,
                "rowsStatus": live_status,
                "columns": columns_meta(LIVE_COLUMNS),
            },
        },
        "relationships": [
            {"from": "Fact-NYC311-Rwquests.agency", "to": "Dim-Agency.agency", "cardinality": "many-to-one"},
            {"from": "Fact-NYC311-Rwquests.complaint_type", "to": "Dim-service-Problem.complaint_type", "cardinality": "many-to-one"},
            {"from": "Fact-NYC311-Rwquests.incident_zip", "to": "Dim-location.incident_zip", "cardinality": "many-to-one"},
            {"from": "Fact-NYC311-Rwquests.created_date_key", "to": "Dim_Date.Date", "cardinality": "many-to-one"},
        ],
    }


def encode(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def write_json(path, payload):
    data = encode(payload)
    limit = LIMITS_BYTES.get(path.name)
    if limit and len(data) > limit:
        raise RuntimeError(f"{path.name} is {len(data)} bytes, over the {limit} byte limit")
    temp = path.with_suffix(".tmp")
    temp.write_bytes(data)
    temp.replace(path)
    log(f"wrote {path} ({len(data):,} bytes)")


def main():
    files = list_source_files(DATA_DIR)
    if not files:
        log(f"ERROR: no .csv.gz files found in {DATA_DIR}")
        return 1
    log(f"reading {len(files)} files from {DATA_DIR}")

    agg = build_aggregates(files)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    summary = build_summary(agg, len(files))
    sample = build_sample(agg, LIMITS_BYTES["sample-311-requests.json"] - 1024)
    schema = build_schema(agg, summary, OUT_DIR / "schema-metadata.json")

    write_json(OUT_DIR / "summary-kpis.json", summary)
    write_json(OUT_DIR / "sample-311-requests.json", sample)
    write_json(OUT_DIR / "schema-metadata.json", schema)
    log(f"done: {summary['totalRecords']:,} records through {summary['dataThrough']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
