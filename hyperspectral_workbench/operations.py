"""Tiled hyperspectral processing. This module has no Qt or QGIS dependency."""
import math
import os
import tempfile
from dataclasses import replace
from pathlib import Path

import numpy as np
from osgeo import gdal, osr

from .cube import Band, Cube, NODATA, PolygonMask, full_window, window_transform, windows

INDEX_PRESETS = {
    "NDVI": ((800, 670), "(R800 − R670) / (R800 + R670)", "normalized"),
    "NDRE": ((790, 720), "(R790 − R720) / (R790 + R720)", "normalized"),
    "GNDVI": ((800, 550), "(R800 − R550) / (R800 + R550)", "normalized"),
    "NDMI": ((860, 1640), "(R860 − R1640) / (R860 + R1640)", "normalized"),
    "PRI": ((531, 570), "(R531 − R570) / (R531 + R570)", "normalized"),
    "PSRI": ((680, 500, 750), "(R680 − R500) / R750", "psri"),
}
OPERATIONS = (
    ("subset", "Subset, calibrate or convert"),
    ("smooth", "Spectral smoothing"),
    ("derivative", "First spectral derivative"),
    ("resample", "Linear wavelength resampling"),
    ("continuum", "Continuum removal"),
    ("index", "Spectral index"),
    ("pca", "Principal component analysis"),
    ("sam", "Spectral Angle Mapper"),
    ("unmix", "Constrained linear unmixing"),
    ("clip", "Clip to selected polygons"),
)


def _check(code, message):
    if code not in (None, 0):
        raise RuntimeError(message)


class RasterOutput:
    """Stage all GDAL files in the output directory and publish without replacing existing files."""

    def __init__(self, path):
        self.path = Path(path).absolute()
        if self.path.suffix.lower() not in (".tif", ".tiff", ".dat"):
            raise ValueError("Use .tif for GeoTIFF or .dat for ENVI.")
        if not self.path.parent.is_dir():
            raise ValueError("The output folder does not exist.")
        if os.path.lexists(self.path):
            raise ValueError(f"The output already exists: {self.path.name}")
        self.envi = self.path.suffix.lower() == ".dat"
        self.stage = None
        self.dataset = None

    def __enter__(self):
        self.stage = tempfile.TemporaryDirectory(prefix=".hyperwork-", dir=self.path.parent)
        return self

    def __exit__(self, *_):
        self.dataset = None
        self.stage.cleanup()

    def create(self, width, height, bands, cube=None, window=None, details=None,
               preserve_sensor_georeferencing=True):
        driver = gdal.GetDriverByName("ENVI" if self.envi else "GTiff")
        options = (["INTERLEAVE=BSQ", "SUFFIX=ADD"] if self.envi else
                   ["TILED=YES", "COMPRESS=DEFLATE", "PREDICTOR=3", "BIGTIFF=IF_SAFER"])
        self.dataset = driver.Create(str(Path(self.stage.name) / self.path.name),
                                     width, height, len(bands), gdal.GDT_Float32, options)
        ds = self.dataset
        if ds is None:
            raise RuntimeError("GDAL could not create the output raster.")
        if cube is not None:
            transform = window_transform(cube.transform, window[0], window[1])
            if transform:
                _check(ds.SetGeoTransform(transform), "Could not write the output grid.")
            if cube.projection:
                _check(ds.SetProjection(cube.projection), "Could not write the output CRS.")
            if preserve_sensor_georeferencing and window == full_window(cube):
                if cube.ds.GetGCPCount():
                    _check(ds.SetGCPs(cube.ds.GetGCPs(), cube.ds.GetGCPProjection()),
                           "Could not preserve ground control points.")
                if cube.ds.GetMetadata("RPC"):
                    _check(ds.SetMetadata(cube.ds.GetMetadata("RPC"), "RPC"),
                           "Could not preserve RPC georeferencing.")
                if cube.ds.GetMetadata("GEOLOCATION"):
                    location = cube.ds.GetMetadata("GEOLOCATION")
                    # Materialize implicit self-references as references to the source raster.
                    location["X_DATASET"] = location.get("X_DATASET") or cube.source
                    location["Y_DATASET"] = location.get("Y_DATASET") or cube.source
                    _check(ds.SetMetadata(location, "GEOLOCATION"), "Could not preserve geolocation arrays.")
        if details:
            _check(ds.SetMetadata(details), "Could not write processing metadata.")
        if self.envi:
            if all(math.isfinite(b.wavelength) for b in bands):
                ds.SetMetadataItem("wavelength_units", "Nanometers", "ENVI")
                ds.SetMetadataItem("wavelength", "{" + ", ".join(f"{b.wavelength:.12g}" for b in bands) + "}", "ENVI")
                if all(math.isfinite(b.fwhm) for b in bands):
                    ds.SetMetadataItem("fwhm", "{" + ", ".join(f"{b.fwhm:.12g}" for b in bands) + "}", "ENVI")
            ds.SetMetadataItem("bbl", "{" + ", ".join(str(int(b.good)) for b in bands) + "}", "ENVI")
        for index, band in enumerate(bands, 1):
            rb = ds.GetRasterBand(index)
            _check(rb.SetNoDataValue(NODATA), "Could not write the NoData value.")
            rb.SetDescription(band.name)
            rb.SetMetadataItem("bbl", str(int(band.good)))
            if math.isfinite(band.wavelength):
                rb.SetMetadataItem("wavelength", f"{band.wavelength:.12g}")
                rb.SetMetadataItem("wavelength_units", "Nanometers")
                rb.SetMetadataItem("CENTRAL_WAVELENGTH_UM", f"{band.wavelength / 1000:.12g}", "IMAGERY")
            if math.isfinite(band.fwhm):
                rb.SetMetadataItem("fwhm", f"{band.fwhm:.12g}")
                rb.SetMetadataItem("FWHM_UM", f"{band.fwhm / 1000:.12g}", "IMAGERY")
            if band.scale != 1.0:
                _check(rb.SetScale(band.scale), "Could not write the band scale.")
            if band.offset != 0.0:
                _check(rb.SetOffset(band.offset), "Could not write the band offset.")

    def write(self, data, x, y):
        if self.dataset.RasterCount != len(data):
            raise RuntimeError("The operation returned an unexpected number of bands.")
        with np.errstate(over="ignore", invalid="ignore"):
            values = np.asarray(data, dtype=np.float32)
        if not np.isfinite(values).all():
            values = values.copy()
            values[~np.isfinite(values)] = NODATA
        for band, array in enumerate(values, 1):
            _check(self.dataset.GetRasterBand(band).WriteArray(array, x, y),
                   f"Could not write output band {band}.")

    def publish(self, check_cancel):
        expected_grid = self.dataset.GetGeoTransform(can_return_null=True)
        expected_crs = self.dataset.GetProjectionRef()
        _check(self.dataset.FlushCache(), "Could not flush the output raster.")
        if hasattr(self.dataset, "Close"):
            _check(self.dataset.Close(), "Could not close the output raster.")
        self.dataset = None
        staged = gdal.Open(str(Path(self.stage.name) / self.path.name))
        if staged is None:
            raise RuntimeError("GDAL could not reopen the output raster.")
        if expected_grid is not None:
            grid = staged.GetGeoTransform(can_return_null=True)
            if grid is None or not np.allclose(grid, expected_grid, rtol=1e-12, atol=1e-8):
                raise ValueError("The output format could not preserve the affine grid. Choose GeoTIFF.")
        if expected_crs:
            actual_crs = staged.GetSpatialRef()
            source_crs = osr.SpatialReference()
            source_crs.ImportFromWkt(expected_crs)
            if actual_crs is None or not source_crs.IsSame(actual_crs, ["IGNORE_DATA_AXIS_TO_SRS_AXIS_MAPPING=YES"]):
                raise ValueError("The output format could not preserve the CRS. Choose GeoTIFF.")
        staged = None
        files = sorted(Path(self.stage.name).iterdir(), key=lambda path: path.name == self.path.name)
        targets = [self.path.parent / file.name for file in files]
        reserved = []
        try:
            for target in targets:
                check_cancel()
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
                reserved.append(target)
                os.close(fd)
            for file, target in zip(files, targets):
                check_cancel()
                os.replace(file, target)
        except BaseException:
            for target in reserved:
                target.unlink(missing_ok=True)
            raise
        return str(self.path)


def _wavelengths(bands):
    wavelengths = np.array([band.wavelength for band in bands], dtype=float)
    if (not np.all(np.isfinite(wavelengths)) or
            len(np.unique(wavelengths)) != len(wavelengths)):
        raise ValueError("Selected bands need finite, distinct wavelengths in nanometres.")
    return wavelengths


def _derived(names):
    return [Band(index, name) for index, name in enumerate(names, 1)]


def _divide(numerator, denominator):
    return np.divide(numerator, denominator, out=np.full_like(numerator, NODATA, dtype=np.float64),
                     where=np.isfinite(denominator) & (denominator != 0))


def _polynomial(bands, width, order, derivative):
    if width < 3 or width % 2 != 1 or width > len(bands) or not 0 <= order < width:
        raise ValueError("Use an odd window of at least 3 bands and a polynomial order smaller than it.")
    if derivative and order < 1:
        raise ValueError("The derivative requires polynomial order 1 or higher.")
    x = _wavelengths(bands)
    half = width // 2
    filters = []
    for target in range(len(bands)):
        start = min(max(0, target - half), len(bands) - width)
        part = slice(start, start + width)
        delta = x[part] - x[target]
        scale = np.max(np.abs(delta))
        design = np.polynomial.polynomial.polyvander(delta / scale, order)
        weights = np.linalg.pinv(design)[int(derivative)]
        filters.append((part, weights / scale if derivative else weights))

    def evaluate(data):
        return np.array([np.einsum("i,ijk->jk", weights, data[part])
                         for part, weights in filters], dtype=np.float32)

    return evaluate


def _resampler(wavelengths, targets):
    if not targets or not np.all(np.isfinite(targets)) or np.any(np.diff(targets) <= 0):
        raise ValueError("Enter finite target wavelengths in strictly increasing order.")
    if targets[0] < wavelengths[0] or targets[-1] > wavelengths[-1]:
        raise ValueError("All target wavelengths must be within the selected spectral range.")
    positions = np.searchsorted(wavelengths, targets)
    exact = wavelengths[positions] == targets
    left = np.where(exact, positions, positions - 1)
    right = positions
    fraction = np.divide(np.asarray(targets) - wavelengths[left], wavelengths[right] - wavelengths[left],
                         out=np.zeros(len(targets)), where=left != right)

    def evaluate(data):
        return data[left] + fraction[:, None, None] * (data[right] - data[left])

    return evaluate


def _continuum(wavelengths):
    if len(wavelengths) < 3:
        raise ValueError("Continuum removal needs at least three bands.")

    def evaluate(data):
        shape = data.shape
        spectra = data.reshape(shape[0], -1)
        result = np.full_like(spectra, NODATA)
        valid_pixels = np.flatnonzero(np.isfinite(spectra).all(axis=0))
        for pixel in valid_pixels:
            spectrum = spectra[:, pixel].astype(float)
            hull = []
            for index in range(len(wavelengths)):
                while len(hull) > 1:
                    first, second = hull[-2:]
                    rise_left = (spectrum[second] - spectrum[first]) / (wavelengths[second] - wavelengths[first])
                    rise_right = (spectrum[index] - spectrum[second]) / (wavelengths[index] - wavelengths[second])
                    if rise_left > rise_right:
                        break
                    hull.pop()
                hull.append(index)
            baseline = np.interp(wavelengths, wavelengths[hull], spectrum[hull])
            np.divide(spectrum, baseline, out=result[:, pixel], where=baseline > 0)
        return result.reshape(shape)

    return evaluate


def _fit_pca(cube, indices, calibrated, window, n_components, report):
    count = 0
    center = np.zeros(len(indices))
    scatter = np.zeros((len(indices), len(indices)))
    done = 0
    total = window[2] * window[3]
    for tile in windows(window, len(indices)):
        values = cube.read(indices, tile, calibrated).reshape(len(indices), -1).T
        values = values[np.isfinite(values).all(axis=1)].astype(np.float64)
        size = len(values)
        if size:
            tile_center = values.mean(axis=0)
            centered = values - tile_center
            delta = tile_center - center
            scatter += centered.T @ centered + np.outer(delta, delta) * (count * size / (count + size))
            center += delta * size / (count + size)
            count += size
        done += tile[2] * tile[3]
        report(45 * done / total)
    if count < 2:
        raise ValueError("PCA requires at least two pixels valid in every selected band.")
    eig, loadings = np.linalg.eigh(scatter / (count - 1))
    groups = np.argsort(eig)[::-1][:n_components]
    matrix = loadings[:, groups].T
    # Choose a stable sign convention for the leading coefficient.
    sign = np.sign(matrix[np.arange(n_components), np.argmax(np.abs(matrix), axis=1)])
    matrix *= sign[:, None]
    denominator = np.clip(eig, 0, None).sum()
    variance = (np.clip(eig[groups], 0, None) / denominator if denominator > 0 else
                np.zeros(n_components))

    def evaluate(data):
        return np.einsum("cb,bhw->chw", matrix, data - center[:, None, None])

    details = {"PCA_VALID_PIXELS": str(count),
               "PCA_VARIANCE_FRACTION": ",".join(f"{fraction:.12g}" for fraction in variance),
               "PCA_BAND_MEANS": ",".join(f"{mean:.12g}" for mean in center),
               "PCA_LOADINGS": ";".join(",".join(f"{coefficient:.12g}" for coefficient in row)
                                        for row in matrix)}
    return evaluate, details


def _references(bands, spectra):
    if not spectra:
        raise ValueError("Add one or more reference spectra in the Profiles tab.")
    wavelengths = _wavelengths(bands)
    mapped = []
    for spectrum in spectra:
        x = np.asarray(spectrum.wavelengths, dtype=float)
        y = np.asarray(spectrum.values, dtype=float)
        if x.shape != y.shape:
            raise ValueError(f"Reference '{spectrum.name}' has no wavelength axis.")
        valid = np.isfinite(x)
        x, y = x[valid], y[valid]
        order = np.argsort(x)
        x, y = x[order], y[order]
        if len(x) < 2 or np.any(np.diff(x) <= 0):
            raise ValueError(f"Reference '{spectrum.name}' needs distinct, finite wavelengths.")
        values = np.interp(wavelengths, x, y, left=NODATA, right=NODATA)
        if not np.isfinite(values).all() or np.linalg.norm(values) == 0:
            raise ValueError(f"Reference '{spectrum.name}' has gaps or does not cover all selected bands.")
        mapped.append(values)
    return np.array(mapped)


def _sam(references, maximum_angle, all_angles):
    unit = references / np.linalg.norm(references, axis=1, keepdims=True)

    def evaluate(data):
        shape = data.shape[1:]
        vectors = data.reshape(data.shape[0], -1).astype(float)
        norms = np.linalg.norm(vectors, axis=0)
        valid = np.isfinite(norms) & (norms > 0)
        angles = np.full((len(unit), vectors.shape[1]), NODATA)
        angles[:, valid] = np.degrees(np.arccos(np.clip((unit @ vectors[:, valid]) / norms[valid], -1, 1)))
        best = np.argmin(np.where(np.isfinite(angles), angles, np.inf), axis=0)
        minimum = angles[best, np.arange(len(best))]
        classes = np.where(valid, np.where(minimum <= maximum_angle, best + 1, 0), NODATA)
        layers = np.vstack((classes, minimum, angles)) if all_angles else np.vstack((classes, minimum))
        return layers.reshape(-1, *shape)

    return evaluate


def _project_simplex(values):
    ordered = np.sort(values, axis=0)[::-1]
    count = np.arange(1, len(ordered) + 1)[:, None]
    thresholds = (np.cumsum(ordered, axis=0) - 1) / count
    active = np.count_nonzero(ordered > thresholds, axis=0) - 1
    return np.maximum(0, values - thresholds[active, np.arange(values.shape[1])])


def _unmix(references, iterations, checkpoint):
    # Fully constrained least squares via projected gradient and Nesterov acceleration.
    gram = references @ references.T
    lipschitz = np.linalg.eigvalsh(gram)[-1]
    if not np.isfinite(lipschitz) or lipschitz <= 0:
        raise ValueError("The endmember matrix is invalid.")
    if len(references) > 1:
        affine_rank = np.linalg.matrix_rank(references[1:] - references[0])
        if affine_rank < len(references) - 1:
            raise ValueError("Unmixing requires affinely independent endmembers.")

    def evaluate(data):
        shape = data.shape[1:]
        values = data.reshape(data.shape[0], -1)
        valid = np.isfinite(values).all(axis=0)
        observed = values[:, valid].astype(np.float64)
        output = np.full((len(references) + 1, values.shape[1]), NODATA)
        if not observed.shape[1]:
            return output.reshape(-1, *shape)
        cross = references @ observed
        fractions = np.full(cross.shape, 1.0 / len(references))
        accelerated = fractions
        momentum = 1.0
        for iteration in range(iterations):
            if iteration % 10 == 0:
                checkpoint()
            updated = _project_simplex(accelerated - (gram @ accelerated - cross) / lipschitz)
            change = np.max(np.abs(updated - fractions))
            projected = _project_simplex(updated - (gram @ updated - cross) / lipschitz)
            if change <= 1e-7 and np.max(np.abs(projected - updated)) <= 1e-7:
                fractions = updated
                break
            next_momentum = (1 + math.sqrt(1 + 4 * momentum ** 2)) / 2
            accelerated = updated + (momentum - 1) / next_momentum * (updated - fractions)
            fractions, momentum = updated, next_momentum
        residual = np.sqrt(np.mean((references.T @ fractions - observed) ** 2, axis=0))
        output[:, valid] = np.vstack((fractions, residual))
        return output.reshape(-1, *shape)

    return evaluate


def run_operation(source, output, operation, options, report=lambda value: None,
                  checkpoint=lambda: None):
    with RasterOutput(output) as writer:
        return _run(writer, source, operation, options, report, checkpoint)


def _check_stack_grid(reference, cube, name):
    prefix = f"'{name}' cannot be stacked with the first raster"
    if full_window(cube) != full_window(reference):
        raise ValueError(f"{prefix}. Raster dimensions differ. Align the input grids in QGIS first.")
    if (not cube.transform and
            (cube.ds.GetGCPCount() or cube.ds.GetMetadata("RPC") or cube.ds.GetMetadata("GEOLOCATION"))):
        raise ValueError(f"'{name}' uses sensor georeferencing. Warp it to a common affine grid before stacking.")
    first_crs, crs = reference.ds.GetSpatialRef(), cube.ds.GetSpatialRef()
    if (first_crs is None) != (crs is None) or (first_crs is not None and not first_crs.IsSame(crs)):
        raise ValueError(f"{prefix}. Coordinate systems differ. Align the input grids in QGIS first.")
    if reference.transform is None and cube.transform is None:
        return
    inverse = gdal.InvGeoTransform(reference.transform) if reference.transform is not None else None
    if inverse is None or cube.transform is None:
        raise ValueError(f"{prefix}. An invertible common affine grid is required.")
    # Test in pixels rather than map units so the same tolerance applies to
    # projected, geographic, and rotated grids without accepting cell shifts.
    for col, row in ((0, 0), (cube.width, 0), (0, cube.height), (cube.width, cube.height)):
        x, y = gdal.ApplyGeoTransform(cube.transform, col, row)
        ref_col, ref_row = gdal.ApplyGeoTransform(inverse, x, y)
        if abs(ref_col - col) > 1e-6 or abs(ref_row - row) > 1e-6:
            raise ValueError(f"{prefix}. The pixel grids differ. Align the input grids in QGIS first.")


def stack_rasters(inputs, output, calibrated, report, checkpoint):
    """Append all bands from (source, name, overrides) inputs on a common grid."""
    if len(inputs) < 2:
        raise ValueError("Add at least two raster inputs to build a layer stack.")
    cubes = []
    bands = []
    details = {"HYPERSPECTRAL_OPERATION": "stack", "INPUT_VALUES": "calibrated" if calibrated else "stored"}
    for position, (source, name, overrides) in enumerate(inputs, 1):
        checkpoint()
        cube = Cube(source, overrides)
        _check_stack_grid(cubes[0] if cubes else cube, cube, name)
        cubes.append(cube)
        first = len(bands) + 1
        for index, band in enumerate(cube.bands, first):
            band = replace(band, scale=1.0, offset=0.0) if calibrated else band
            bands.append(replace(band, number=index))
        details[f"STACK_SOURCE_{position}"] = name
        details[f"STACK_BANDS_{position}"] = f"{first}-{len(bands)}"

    reference = cubes[0]
    window = full_window(reference)
    indices = [[band.number for band in cube.bands] for cube in cubes]
    total = reference.width * reference.height
    done = 0
    with RasterOutput(output) as writer:
        writer.create(reference.width, reference.height, bands, reference, window, details,
                      preserve_sensor_georeferencing=False)
        for tile in windows(window, len(bands)):
            x, y, width, height = tile
            values = np.empty((len(bands), height, width), dtype=np.float32)
            start = 0
            for cube, selection in zip(cubes, indices):
                checkpoint()
                stop = start + len(selection)
                values[start:stop] = cube.read(selection, tile, calibrated)
                start = stop
            writer.write(values, x, y)
            done += width * height
            report(99 * done / total)
        return writer.publish(checkpoint)


def _run(writer, source, operation, options, report, checkpoint):
    cube = Cube(source, options.get("overrides"))
    selected = options.get("bands") or [band.number for band in cube.bands]
    bands = [cube.band(index) for index in selected]
    calibrated = options.get("calibrated", True)
    window = full_window(cube)
    if operation in ("smooth", "derivative", "resample", "continuum"):
        x = _wavelengths(bands)
        bands = [bands[index] for index in np.argsort(x)]
    indices = [band.number for band in bands]
    output_bands = [replace(band, scale=1.0, offset=0.0) for band in bands] if calibrated else bands
    details = {"HYPERSPECTRAL_OPERATION": operation, "INPUT_VALUES": "calibrated" if calibrated else "stored"}
    start_progress = 0
    max_pixels = None

    def unchanged(data):
        return data

    evaluate = unchanged
    if operation == "clip":
        mask = PolygonMask(cube, options["polygons"])
        window = mask.window
    elif operation in ("smooth", "derivative"):
        derivative = operation == "derivative"
        evaluate = _polynomial(bands, options["width"], options["order"], derivative)
        output_bands = [replace(band, scale=1.0, offset=0.0, name=band.name + (" d/dλ" if derivative else ""))
                        for band in bands]
        details.update({"FILTER_WIDTH": str(options["width"]), "FILTER_ORDER": str(options["order"])})
    elif operation == "continuum":
        evaluate = _continuum(_wavelengths(bands))
        output_bands = [replace(band, scale=1.0, offset=0.0) for band in bands]
        max_pixels = 4096
    elif operation == "resample":
        targets = options["targets"]
        evaluate = _resampler(_wavelengths(bands), targets)
        output_bands = [Band(index, f"{target:g} nm", target) for index, target in enumerate(targets, 1)]
    elif operation == "index":
        preset = options["preset"]
        manual = options.get("index_bands")
        if preset in INDEX_PRESETS:
            targets, _, formula = INDEX_PRESETS[preset]
            indices = manual or [cube.nearest(value, options.get("tolerance", 25)) for value in targets]
            required = len(targets)
        else:
            formula = "ratio" if preset == "Ratio" else "normalized"
            indices = manual or []
            required = 2
        if len(indices) != required or len(set(indices)) != required:
            raise ValueError(f"{preset} needs {required} distinct input bands.")
        output_bands = _derived([preset])
        details["INDEX_NAME"] = preset

        def evaluate_index(data):
            a, b = data[:2].astype(np.float64)
            if formula == "psri":
                value = _divide(a - b, data[2])
            elif formula == "ratio":
                value = _divide(a, b)
            else:
                value = _divide(a - b, a + b)
            return value[None, :, :]

        evaluate = evaluate_index
    elif operation == "pca":
        components = options["components"]
        if not 1 <= components <= len(indices):
            raise ValueError(f"Choose 1–{len(indices)} principal components.")
        evaluate, fit_details = _fit_pca(cube, indices, calibrated, window, components, report)
        details.update(fit_details)
        output_bands = _derived([f"PC {index}" for index in range(1, components + 1)])
        start_progress = 45
    elif operation in ("sam", "unmix"):
        spectra = options.get("spectra", [])
        references = _references(bands, spectra)
        details["REFERENCE_CLASSES"] = " | ".join(f"{index}: {item.name}"
                                                 for index, item in enumerate(spectra, 1))
        if operation == "sam":
            max_angle = options["max_angle"]
            if not 0 < max_angle <= 180:
                raise ValueError("The maximum spectral angle must be above 0° and at most 180°.")
            all_angles = options.get("all_angles", False)
            evaluate = _sam(references, max_angle, all_angles)
            output_bands = _derived(["SAM class", "Minimum spectral angle (degrees)"] +
                                    ([f"Angle to {s.name} (degrees)" for s in spectra] if all_angles else []))
            details["SAM_MAX_ANGLE_DEGREES"] = str(max_angle)
        else:
            iterations = options["iterations"]
            if not 1 <= iterations <= 5000 or len(spectra) < 2:
                raise ValueError("Unmixing needs at least two endmembers and 1–5000 iterations.")
            evaluate = _unmix(references, iterations, checkpoint)
            output_bands = _derived([f"Fraction: {s.name}" for s in spectra] + ["Reconstruction RMSE"])
            details["UNMIX_MAX_ITERATIONS"] = str(iterations)
    elif operation != "subset":
        raise ValueError(f"Unknown operation '{operation}'.")

    details["INPUT_BANDS"] = ",".join(str(index) for index in indices)
    writer.create(window[2], window[3], output_bands, cube, window, details)
    done = 0
    masked_pixels = 0
    for tile in windows(window, max(len(indices), len(output_bands)), max_pixels=max_pixels):
        checkpoint()
        data = cube.read(indices, tile, calibrated)
        if operation == "clip":
            inside = mask.read(tile)
            data[:, ~inside] = NODATA
            masked_pixels += np.count_nonzero(inside)
        writer.write(evaluate(data), tile[0] - window[0], tile[1] - window[1])
        done += tile[2] * tile[3]
        report(start_progress + (99 - start_progress) * done / (window[2] * window[3]))
    if operation == "clip" and not masked_pixels:
        raise ValueError("The polygons contain no raster pixel centres.")
    result = writer.publish(checkpoint)
    return result
