#!/usr/bin/env python3
"""Real download tests for meteorological datasets commonly used with WRF.

The test is successful only when a data file is written to disk and its
contents can be inspected.  It intentionally downloads a small GFS subset,
a complete FNL GRIB2 file, and a small ERA5 subset from the public ARCO store.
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


def stream_download(url: str, destination: Path, *, params: dict[str, str] | None = None) -> str:
    temporary = destination.with_suffix(destination.suffix + ".part")
    headers = {"User-Agent": "wrf-data-download-test/1.0"}
    with requests.get(url, params=params, headers=headers, stream=True, timeout=(30, 300)) as response:
        response.raise_for_status()
        with temporary.open("wb") as output:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    output.write(chunk)
        source = response.url
    temporary.replace(destination)
    return source


def candidate_gfs_cycles() -> Iterable[tuple[str, str]]:
    # Start several hours behind real time so the f000 product has finished publishing.
    current = datetime.now(timezone.utc) - timedelta(hours=8)
    cycle_hour = (current.hour // 6) * 6
    cycle = current.replace(hour=cycle_hour, minute=0, second=0, microsecond=0)
    for offset in range(12):
        item = cycle - timedelta(hours=6 * offset)
        yield item.strftime("%Y%m%d"), item.strftime("%H")


def download_gfs_nomads() -> Result:
    endpoint = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl"
    errors: list[str] = []
    for date, cycle in candidate_gfs_cycles():
        destination = OUT / f"gfs_{date}_{cycle}_nanjing_subset.grib2"
        params = {
            "file": f"gfs.t{cycle}z.pgrb2.0p25.f000",
            "lev_2_m_above_ground": "on",
            "lev_10_m_above_ground": "on",
            "var_TMP": "on",
            "var_UGRD": "on",
            "var_VGRD": "on",
            "subregion": "",
            "leftlon": "118",
            "rightlon": "119",
            "toplat": "33",
            "bottomlat": "32",
            "dir": f"/gfs.{date}/{cycle}/atmos",
        }
        try:
            source = stream_download(endpoint, destination, params=params)
            size, digest = validate_grib(destination)
            return Result(
                dataset="GFS 0.25 degree / NOMADS subset",
                success=True,
                path=str(destination),
                bytes=size,
                sha256=digest,
                source=source,
                details=f"cycle={date} {cycle}Z; variables=TMP,UGRD,VGRD; bbox=118-119E,32-33N",
            )
        except Exception as exc:  # try an earlier published cycle
            destination.unlink(missing_ok=True)
            destination.with_suffix(destination.suffix + ".part").unlink(missing_ok=True)
            errors.append(f"{date} {cycle}Z: {exc}")
    return Result(
        dataset="GFS 0.25 degree / NOMADS subset",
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
    results = [download_gfs_nomads(), download_fnl(), download_era5_arco()]
    report_path = OUT / "download-test-report.json"
    report_path.write_text(json.dumps([asdict(item) for item in results], indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n=== WRF meteorological data download results ===")
    for item in results:
        print(json.dumps(asdict(item), ensure_ascii=False, indent=2))
    print(f"\nReport: {report_path}")
    return 0 if all(item.success for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
