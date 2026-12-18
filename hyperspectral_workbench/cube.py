"""GDAL raster access and wavelength, mask, calibration and profile handling."""
import csv
import math
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

import numpy as np
from osgeo import gdal, ogr, osr

NODATA = float("nan")


@dataclass(frozen=True)
class Band:
    number: int
    name: str
    wavelength: float = NODATA
    fwhm: float = NODATA
    good: bool = True
    scale: float = 1.0
    offset: float = 0.0
    nodata: Optional[float] = None


@dataclass(frozen=True)
class Spectrum:
    name: str
    values: tuple
    wavelengths: tuple = ()
    counts: tuple = ()
    source: str = ""


def number(value, default=NODATA):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def unit_factor(unit):
    unit = str(unit or "").strip().lower().replace("μ", "µ")
    if unit in ("nm", "nanometer", "nanometers", "nanometre", "nanometres"):
        return 1
    if unit in ("um", "µm", "micron", "microns", "micrometer", "micrometers",
                "micrometre", "micrometres"):
        return 1000
    return None


def normalized(metadata):
    return {key.lower().strip().replace(" ", "_"): value for key, value in metadata.items()}


def band_list(value):
    return [part.strip() for part in str(value or "").strip().strip("{}").split(",")]


def open_raster(source):
    dataset = None
    local = Path(source)
    if local.suffix.lower() == ".hdr" and local.is_file():
        # GDAL opens the binary member of an ENVI pair.
        candidates = [local.with_suffix("")]
        candidates.extend(
            entry for entry in sorted(local.parent.iterdir())
            if entry.is_file() and entry.stem == local.stem and entry.suffix.lower() != ".hdr"
        )
        for candidate in candidates:
            if candidate.is_file():
                dataset = gdal.OpenEx(str(candidate), gdal.OF_RASTER, allowed_drivers=["ENVI"])
                if dataset is not None:
                    break
    if dataset is None:
        dataset = gdal.OpenEx(source, gdal.OF_RASTER)
    if dataset is None:
        raise ValueError(f"GDAL could not open {source}. For ENVI, keep the header beside the binary.")
    return dataset


def subdatasets(source):
    return [(name, label) for name, label in open_raster(source).GetSubDatasets()]


class Cube:
    def __init__(self, source, overrides=None):
        self.ds = open_raster(source)
        self.source = self.ds.GetDescription() or source
        self.width, self.height = self.ds.RasterXSize, self.ds.RasterYSize
        self.transform = self.ds.GetGeoTransform(can_return_null=True)
        self.projection = self.ds.GetProjectionRef()
        if not self.ds.RasterCount:
            raise ValueError("This file is a container. Choose a raster subdataset first.")
        self.bands = self._bands(overrides or {})

    def _bands(self, overrides):
        metadata = normalized(self.ds.GetMetadata())
        metadata.update(normalized(self.ds.GetMetadata("ENVI")))
        count = self.ds.RasterCount

        def entries(name):
            items = band_list(metadata.get(name))
            return items if len(items) == count else [None] * count

        wavelengths = entries("wavelength")
        widths = entries("fwhm")
        good_bands = entries("bbl")
        names = entries("band_names")
        factor = unit_factor(metadata.get("wavelength_units") or metadata.get("wavelength_unit") or
                             metadata.get("wavelength#units"))
        reflectance_factor = number(metadata.get("reflectance_scale_factor"))
        ignore_value = number(metadata.get("data_ignore_value"), None)
        result = []
        for index in range(count):
            rb = self.ds.GetRasterBand(index + 1)
            imagery = normalized(rb.GetMetadata("IMAGERY"))
            attrs = normalized(rb.GetMetadata())
            individual_factor = unit_factor(attrs.get("wavelength_units") or attrs.get("wavelength_unit"))
            wl = number(imagery.get("central_wavelength_um")) * 1000
            if not math.isfinite(wl):
                local_wl = number(attrs.get("wavelength") or attrs.get("netcdf_dim_wavelength"))
                if math.isfinite(local_wl) and (individual_factor or factor):
                    wl = local_wl * (individual_factor or factor)
                elif factor:
                    wl = number(wavelengths[index]) * factor
            fwhm = number(imagery.get("fwhm_um")) * 1000
            if not math.isfinite(fwhm):
                local_width = number(attrs.get("fwhm"))
                if math.isfinite(local_width) and (individual_factor or factor):
                    fwhm = local_width * (individual_factor or factor)
                elif factor:
                    fwhm = number(widths[index]) * factor
            scale, offset = rb.GetScale(), rb.GetOffset()
            if scale is None:
                scale = 1.0 / reflectance_factor if reflectance_factor > 0 else 1.0
            nodata = rb.GetNoDataValue()
            band = Band(
                index + 1, rb.GetDescription() or names[index] or f"Band {index + 1}",
                wl if wl > 0 else NODATA, fwhm if fwhm > 0 else NODATA,
                number(attrs.get("bbl", good_bands[index]), 1) != 0,
                scale, 0.0 if offset is None else offset,
                ignore_value if nodata is None else nodata,
            )
            result.append(replace(band, **overrides.get(band.number, {})))
        return result

    def band(self, index):
        if not 1 <= index <= len(self.bands):
            raise ValueError(f"Band {index} is outside 1–{len(self.bands)}.")
        return self.bands[index - 1]

    def nearest(self, target, tolerance, good_only=True):
        available = [band for band in self.bands
                     if math.isfinite(band.wavelength) and (band.good or not good_only)]
        if not available:
            raise ValueError("No usable wavelengths. Import a band metadata CSV or select bands manually.")
        best = min(available, key=lambda band: abs(band.wavelength - target))
        if abs(best.wavelength - target) > tolerance:
            raise ValueError(f"No usable band within {tolerance:g} nm of {target:g} nm "
                             f"(nearest {best.wavelength:g} nm).")
        return best.number

    def read(self, indices, window, calibrated=True):
        x, y, width, height = window
        data = np.empty((len(indices), height, width), dtype=np.float32)
        for position, index in enumerate(indices):
            item = self.band(index)
            rb = self.ds.GetRasterBand(index)
            if gdal.DataTypeIsComplex(rb.DataType):
                raise ValueError("Complex-valued raster bands require conversion before spectral analysis.")
            values = rb.ReadAsArray(x, y, width, height)
            if values is None:
                raise RuntimeError(f"GDAL could not read band {index}.")
            invalid = ~np.isfinite(values)
            if item.nodata is not None and math.isfinite(item.nodata):
                invalid |= values == item.nodata
            # The GDAL nodata bit alone duplicates the check above. Keep explicit masks and alpha.
            flags = rb.GetMaskFlags()
            if not (flags & gdal.GMF_ALL_VALID or flags == gdal.GMF_NODATA):
                mask = rb.GetMaskBand().ReadAsArray(x, y, width, height)
                if mask is None:
                    raise RuntimeError(f"GDAL could not read the mask for band {index}.")
                invalid |= mask == 0
            values = values.astype(np.float64)
            if calibrated:
                values *= item.scale
                values += item.offset
            values[invalid] = NODATA
            with np.errstate(over="ignore", invalid="ignore"):
                data[position] = values
        data[~np.isfinite(data)] = NODATA
        return data

    def pixel_at(self, x, y):
        inverse = gdal.InvGeoTransform(self.transform) if self.transform else None
        if inverse is None:
            raise ValueError("Map sampling needs an invertible affine geotransform. Use column and row.")
        col, row = (math.floor(value) for value in gdal.ApplyGeoTransform(inverse, x, y))
        if not (0 <= col < self.width and 0 <= row < self.height):
            raise ValueError("The selected point is outside the cube.")
        return col, row

    def pixel(self, col, row, calibrated):
        if not (0 <= col < self.width and 0 <= row < self.height):
            raise ValueError("The selected pixel is outside the cube.")
        values = self.read([band.number for band in self.bands], (col, row, 1, 1), calibrated).ravel()
        return Spectrum(f"C{col + 1} R{row + 1}", tuple(values),
                        tuple(b.wavelength for b in self.bands), tuple(np.isfinite(values).astype(int)),
                        f"{self.source} | {'calibrated' if calibrated else 'stored values'}")


def windows(window, band_count, memory_mb=24, max_pixels=None):
    x_start, y_start, width, height = window
    pixels = max(1, memory_mb * 1024 ** 2 // (4 * max(1, band_count)))
    if max_pixels is not None:
        pixels = min(pixels, max_pixels)
    tile_width = min(width, 512, pixels)
    tile_height = min(height, 256, max(1, pixels // tile_width))
    for y in range(y_start, y_start + height, tile_height):
        for x in range(x_start, x_start + width, tile_width):
            yield x, y, min(tile_width, x_start + width - x), min(tile_height, y_start + height - y)


def full_window(cube):
    return 0, 0, cube.width, cube.height


def window_transform(transform, x, y):
    if transform is None:
        return None
    x_origin, y_origin = gdal.ApplyGeoTransform(transform, x, y)
    return x_origin, transform[1], transform[2], y_origin, transform[4], transform[5]


class PolygonMask:
    def __init__(self, cube, wkb):
        inverse = gdal.InvGeoTransform(cube.transform) if cube.transform else None
        if inverse is None or not cube.projection:
            raise ValueError("Polygon tools need a raster with an affine grid and a CRS.")
        self.transform = cube.transform
        self.projection = cube.projection
        self.vector = ogr.GetDriverByName("Memory").CreateDataSource("polygons")
        spatial_ref = osr.SpatialReference()
        spatial_ref.ImportFromWkt(self.projection)
        spatial_ref.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        self.layer = self.vector.CreateLayer("mask", srs=spatial_ref)
        bounds = []
        for blob in wkb:
            geom = ogr.CreateGeometryFromWkb(blob)
            if geom is None or geom.IsEmpty():
                continue
            feature = ogr.Feature(self.layer.GetLayerDefn())
            feature.SetGeometry(geom)
            if self.layer.CreateFeature(feature) != 0:
                raise ValueError("Could not prepare a selected polygon.")
            xmin, xmax, ymin, ymax = geom.GetEnvelope()
            bounds.extend(gdal.ApplyGeoTransform(inverse, x, y)
                          for x in (xmin, xmax) for y in (ymin, ymax))
        if not bounds:
            raise ValueError("The polygon selection is empty.")
        xs, ys = zip(*bounds)
        left, top = max(0, math.floor(min(xs))), max(0, math.floor(min(ys)))
        right, bottom = min(cube.width, math.ceil(max(xs))), min(cube.height, math.ceil(max(ys)))
        if right <= left or bottom <= top:
            raise ValueError("The polygon does not overlap the raster.")
        self.window = left, top, right - left, bottom - top

    def read(self, window):
        x, y, width, height = window
        raster = gdal.GetDriverByName("MEM").Create("", width, height, 1, gdal.GDT_Byte)
        raster.SetGeoTransform(window_transform(self.transform, x, y))
        raster.SetProjection(self.projection)
        self.layer.ResetReading()
        result = gdal.RasterizeLayer(raster, [1], self.layer, burn_values=[1])
        if result != 0:
            raise RuntimeError("GDAL could not rasterize the polygon.")
        return raster.ReadAsArray().astype(bool)


def polygon_profile(cube, mask, calibrated, name, report):
    indices = [band.number for band in cube.bands]
    sums = np.zeros(len(indices), dtype=np.float64)
    counts = np.zeros(len(indices), dtype=np.int64)
    done = 0
    for window in windows(mask.window, len(indices)):
        values = cube.read(indices, window, calibrated)
        values[:, ~mask.read(window)] = NODATA
        sums += np.nansum(values, axis=(1, 2), dtype=np.float64)
        counts += np.count_nonzero(np.isfinite(values), axis=(1, 2))
        done += window[2] * window[3]
        report(100 * done / (mask.window[2] * mask.window[3]))
    if not np.any(counts):
        raise ValueError("The polygons contain no valid raster pixel centres.")
    means = np.divide(sums, counts, out=np.full(len(indices), NODATA), where=counts > 0)
    return Spectrum(name, tuple(means), tuple(band.wavelength for band in cube.bands), tuple(counts),
                    f"{cube.source} | {'calibrated' if calibrated else 'stored values'}")


def band_statistics(cube, indices, calibrated, report):
    """Compute exact valid-pixel counts and population statistics in bounded tiles."""
    size = len(indices)
    totals = np.zeros(size, dtype=np.int64)
    means = np.zeros(size, dtype=np.float64)
    moments = np.zeros(size, dtype=np.float64)
    minima = np.full(size, np.inf)
    maxima = np.full(size, -np.inf)
    done = 0
    pixels = cube.width * cube.height
    for tile in windows(full_window(cube), size):
        data = cube.read(indices, tile, calibrated).reshape(size, -1)
        for idx, array in enumerate(data):
            valid = array[np.isfinite(array)].astype(np.float64)
            count = valid.size
            if count:
                tile_mean = valid.mean()
                delta = tile_mean - means[idx]
                total = totals[idx] + count
                centered = valid - tile_mean
                moments[idx] += centered @ centered + delta ** 2 * totals[idx] * count / total
                means[idx] += delta * count / total
                totals[idx] = total
                minima[idx] = min(minima[idx], valid.min())
                maxima[idx] = max(maxima[idx], valid.max())
        done += tile[2] * tile[3]
        report(100 * done / pixels)
    return [(band, int(count), 100 * count / pixels, minima[idx], maxima[idx],
             means[idx] if count else NODATA, math.sqrt(moments[idx] / count) if count else NODATA)
            for idx, (band, count) in enumerate(zip(indices, totals))]


def metadata_overrides(path, count):
    patches = {}
    with open(path, encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        if not rows.fieldnames or "band" not in rows.fieldnames:
            raise ValueError("Band metadata CSV must include a column named band.")
        for row in rows:
            try:
                index = int(row["band"])
            except (ValueError, TypeError):
                raise ValueError("Every metadata row needs an integer band number.")
            if not 1 <= index <= count or index in patches:
                raise ValueError(f"Invalid or duplicate metadata band {index}.")
            patch = {}
            for field, column in (("wavelength", "wavelength_nm"), ("fwhm", "fwhm_nm"),
                                  ("scale", "scale"), ("offset", "offset")):
                if (row.get(column) or "").strip():
                    value = number(row[column])
                    if not math.isfinite(value) or (field in ("wavelength", "fwhm") and value <= 0):
                        raise ValueError(f"Invalid {column} for band {index}.")
                    patch[field] = value
            if (row.get("good") or "").strip():
                status = row["good"].strip()
                if status not in ("0", "1"):
                    raise ValueError(f"Band {index}: good must be 0 or 1.")
                patch["good"] = status == "1"
            if (row.get("name") or "").strip():
                patch["name"] = row["name"].strip()
            patches[index] = patch
    if not patches:
        raise ValueError("The metadata CSV contains no rows.")
    return patches


def parse_bands(text, count):
    values = []
    for token in text.split(","):
        match = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?", token)
        if not match:
            raise ValueError("Use comma-separated band numbers or ranges, for example 1,3-8,12.")
        start = int(match[1])
        end = int(match[2] or match[1])
        if not 1 <= start <= end <= count:
            raise ValueError(f"Band range {token.strip()} is outside 1–{count} or inverted.")
        values.extend(range(start, end + 1))
    if len(set(values)) != len(values):
        raise ValueError("Remove duplicate bands from the selection.")
    return values


def spectra_from_csv(path):
    from collections import OrderedDict

    groups = OrderedDict()
    with open(path, encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        required = {"name", "wavelength_nm", "value"}
        if not rows.fieldnames or not required.issubset(rows.fieldnames):
            raise ValueError("Spectral CSV must include name, wavelength_nm and value.")
        for row in rows:
            name = (row["name"] or "").strip()
            if not name:
                raise ValueError("Every spectrum row must have a name.")
            values = groups.setdefault(name, [])
            wl = number(row["wavelength_nm"])
            value = number(row["value"])
            count = number(row.get("valid_pixels"), None)
            values.append((wl if wl > 0 else NODATA, value, count))
    if not groups:
        raise ValueError("The spectral CSV contains no spectra.")
    return [Spectrum(name, tuple(value for _, value, _ in rows),
                     tuple(wl for wl, _, _ in rows), tuple(count for _, _, count in rows), str(path))
            for name, rows in groups.items()]
