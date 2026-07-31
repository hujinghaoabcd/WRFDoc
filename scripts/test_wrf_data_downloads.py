#!/usr/bin/env python3
"""Real download tests for meteorological datasets commonly used with WRF.

The test is successful only when a data file is written to disk and its
contents can be inspected. It downloads selected complete GFS GRIB messages,
a complete FNL GRIB2 file, and a small ERA5 numerical subset.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import requests

OUT = Path(os.environ.get("WRF_DOWNLOAD_TEST_DIR", "download-test-artifacts"))
OUT.mkdir(parents=True, exist_ok=True)
USER_AGENT = "wrf-data-download-test/1.0"


@dataclass
class Result:
    dataset: str
    success: bool
    path: str | None = None
    bytes: int | None = None
    sha256: str | None = None
    source: str | None = None
    details: str = ""


def sha256sum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def validate_grib(path: Path, minimum_size: int = 1000) -> tuple[int, str]:
    size = path.stat().st_size
    if size < minimum_size:
        raise RuntimeError(f"file is unexpectedly small: {size} bytes")
    with path.open("rb") as stream:
        magic = stream.read(4)
    if magic != b"GRIB":
        preview = path.read_bytes()[:200]
        raise RuntimeError(f"not a GRIB file; first bytes={preview!r}")
    return size, sha256sum(path)


def stream_download(url: str, destination: Path) -> str:
    temporary = destination.with_suffix(destination.suffix + ".part")
    headers = {"User-Agent": USER_AGENT}
    with requests.get(url, headers=headers, stream=True, timeout=(30, 300)) as response:
        response.raise_for_status()
        with temporary.open("wb") as output:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    output.write(chunk)
        source = response.url
    temporary.replace(destination)
    return source


def candidate_gfs_cycles() -> Iterable[tuple[str, str]]:
    # Start several hours behind real time so the analysis file is fully published.
    current = datetime.now(timezone.utc) - timedelta(hours=8)
    cycle_hour = (current.hour // 6) * 6
    cycle = current.replace(hour=cycle_hour, minute=0, second=0, microsecond=0)
    for offset in range(12):
        item = cycle - timedelta(hours=6 * offset)
        yield item.strftime("%Y%m%d"), item.strftime("%H")


def download_gfs_aws_ranges() -> Result:
    """Download complete selected GRIB messages using NOAA's public S3 index."""
    targets = [
        ("TMP", "2 m above ground"),
        ("UGRD", "10 m above ground"),
        ("VGRD", "10 m above ground"),
    ]
    errors: list[str] = []

    for date, cycle in candidate_gfs_cycles():
        base = (
            "https://noaa-gfs-bdp-pds.s3.amazonaws.com/"
            f"gfs.{date}/{cycle}/atmos/gfs.t{cycle}z.pgrb2.0p25.f000"
        )
        destination = OUT / f"gfs_{date}_{cycle}_selected_records.grib2"
        try:
            index_response = requests.get(
                base + ".idx",
                headers={"User-Agent": USER_AGENT},
                timeout=(30, 120),
            )
            index_response.raise_for_status()
            lines = [line for line in index_response.text.splitlines() if line.strip()]
            entries: list[tuple[int, str]] = []
            for line in lines:
                fields = line.split(":")
                if len(fields) >= 5 and fields[1].isdigit():
                    entries.append((int(fields[1]), line))
            if not entries:
                raise RuntimeError("GFS index contains no byte offsets")

            selected: list[tuple[int, int, str]] = []
            for short_name, level in targets:
                match_index = next(
                    (
                        index
                        for index, (_, line) in enumerate(entries)
                        if f":{short_name}:" in line and f":{level}:" in line
                    ),
                    None,
                )
                if match_index is None:
                    raise RuntimeError(f"record not found in index: {short_name} / {level}")
                start = entries[match_index][0]
                if match_index + 1 >= len(entries):
                    head = requests.head(base, headers={"User-Agent": USER_AGENT}, timeout=(30, 120))
                    head.raise_for_status()
                    end = int(head.headers["Content-Length"]) - 1
                else:
                    end = entries[match_index + 1][0] - 1
                selected.append((start, end, f"{short_name}@{level}"))

            temporary = destination.with_suffix(destination.suffix + ".part")
            with temporary.open("wb") as output:
                for start, end, label in selected:
                    response = requests.get(
                        base,
                        headers={
                            "User-Agent": USER_AGENT,
                            "Range": f"bytes={start}-{end}",
                        },
                        timeout=(30, 300),
                    )
                    if response.status_code != 206:
                        raise RuntimeError(
                            f"range request for {label} returned HTTP {response.status_code}"
                        )
                    expected = end - start + 1
                    if len(response.content) != expected:
                        raise RuntimeError(
                            f"range length mismatch for {label}: {len(response.content)} != {expected}"
                        )
                    if not response.content.startswith(b"GRIB") or not response.content.endswith(b"7777"):
                        raise RuntimeError(f"incomplete GRIB message for {label}")
                    output.write(response.content)
            temporary.replace(destination)
            size, digest = validate_grib(destination, minimum_size=100_000)
            return Result(
                dataset="GFS 0.25 degree / NOAA AWS byte ranges",
                success=True,
                path=str(destination),
                bytes=size,
                sha256=digest,
                source=base,
                details=(
                    f"cycle={date} {cycle}Z; complete messages="
                    + ", ".join(label for _, _, label in selected)
                ),
            )
        except Exception as exc:
            destination.unlink(missing_ok=True)
            destination.with_suffix(destination.suffix + ".part").unlink(missing_ok=True)
            errors.append(f"{date} {cycle}Z: {exc}")

    return Result(
        dataset="GFS 0.25 degree / NOAA AWS byte ranges",
        success=False,
        details=" | ".join(errors),
    )


def download_fnl() -> Result:
    filename = "fnl_20250707_00_00.grib2"
    candidates = [
        f"https://data.rda.ucar.edu/d083002/grib2/2025/2025.07/{filename}",
        f"https://data.gdex.ucar.edu/d083002/grib2/2025/2025.07/{filename}",
        f"https://thredds.rda.ucar.edu/thredds/fileServer/files/g/d083002/grib2/2025/2025.07/{filename}",
        f"https://tds.gdex.ucar.edu/thredds/fileServer/files/g/d083002/grib2/2025/2025.07/{filename}",
    ]
    destination = OUT / filename
    errors: list[str] = []
    for url in candidates:
        try:
            source = stream_download(url, destination)
            size, digest = validate_grib(destination, minimum_size=1_000_000)
            return Result(
                dataset="NCEP FNL 1 degree / NCAR RDA",
                success=True,
                path=str(destination),
                bytes=size,
                sha256=digest,
                source=source,
                details="complete global six-hourly analysis file",
            )
        except Exception as exc:
            destination.unlink(missing_ok=True)
            destination.with_suffix(destination.suffix + ".part").unlink(missing_ok=True)
            errors.append(f"{url}: {exc}")
    return Result(dataset="NCEP FNL 1 degree / NCAR RDA", success=False, details=" | ".join(errors))


def download_era5_arco() -> Result:
    destination = OUT / "era5_arco_nanjing_20210607_00.nc"
    store = "gs://gcp-public-data-arco-era5/ar/full_37-1h-0p25deg-chunk-1.zarr-v3"
    try:
        import numpy as np
        import xarray as xr

        dataset = xr.open_zarr(store, chunks=None, storage_options={"token": "anon"})
        variable = dataset["2m_temperature"]
        subset = variable.sel(
            time=np.datetime64("2021-06-07T00:00:00"),
            latitude=slice(33.0, 32.0),
            longitude=slice(118.0, 119.0),
        ).load()
        subset.to_dataset(name="2m_temperature").to_netcdf(destination)
        size = destination.stat().st_size
        if size < 100:
            raise RuntimeError(f"NetCDF output is unexpectedly small: {size} bytes")
        values = np.asarray(subset.values)
        if values.size == 0 or not np.isfinite(values).any():
            raise RuntimeError("ERA5 subset has no finite numerical values")
        return Result(
            dataset="ERA5 / Google ARCO public Zarr",
            success=True,
            path=str(destination),
            bytes=size,
            sha256=sha256sum(destination),
            source=store,
            details=(
                f"2m_temperature; time=2021-06-07 00Z; bbox=118-119E,32-33N; "
                f"shape={values.shape}; min={float(np.nanmin(values)):.3f} K; "
                f"max={float(np.nanmax(values)):.3f} K"
            ),
        )
    except Exception as exc:
        destination.unlink(missing_ok=True)
        return Result(dataset="ERA5 / Google ARCO public Zarr", success=False, source=store, details=str(exc))


def main() -> int:
    results = [download_gfs_aws_ranges(), download_fnl(), download_era5_arco()]
    report_path = OUT / "download-test-report.json"
    report_path.write_text(
        json.dumps([asdict(item) for item in results], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print("\n=== WRF meteorological data download results ===")
    for item in results:
        print(json.dumps(asdict(item), ensure_ascii=False, indent=2))
    print(f"\nReport: {report_path}")
    return 0 if all(item.success for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
