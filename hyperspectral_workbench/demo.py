"""Deterministic, synthetic multispectral signatures sampled as a hyperspectral cube."""
from pathlib import Path

import numpy as np
from osgeo import osr

from .cube import Band, Spectrum
from .operations import RasterOutput


def create_demo(path, report, checkpoint):
    width, height = 240, 180
    wavelengths = np.r_[np.arange(420, 1001, 10), np.arange(1020, 2401, 20)]
    wl = wavelengths.astype(float)

    def gaussian(center, radius):
        return np.exp(-((wl - center) / radius) ** 2)

    vegetation = ((0.05 + 0.46 / (1 + np.exp(-(wl - 713) / 17)) +
                   0.055 * gaussian(550, 36) - 0.22 * gaussian(1460, 125) -
                   0.30 * gaussian(1940, 150)) * (1 - 0.36 * np.clip((wl - 900) / 1500, 0, 1)))
    soil = 0.10 + 0.24 * (wl - 400) / 2000 - 0.05 * gaussian(2200, 95)
    water = 0.018 + 0.048 * gaussian(490, 90) - 0.014 * gaussian(1000, 210)
    endmembers = np.vstack((vegetation, soil, water))
    rng = np.random.default_rng(4615)
    yy, xx = np.mgrid[:height, :width]
    river_center = 180 + 23 * np.sin(yy / 26)
    river = np.clip(1 - (np.abs(xx - river_center) - 9) / 9, 0, 1)
    field = (((xx // 33) + (yy // 27)) % 3) * 0.22 + 0.24
    field += 0.12 * np.sin(yy / 13) * np.cos(xx / 19)
    field = np.clip(field, 0, 1)
    fractions = np.array(((1 - river) * field, (1 - river) * (1 - field), river))
    bands = [Band(index, f"{target} nm", float(target), 10.0 if target <= 1000 else 20.0,
                  not (1350 <= target <= 1450 or 1810 <= target <= 1950))
             for index, target in enumerate(wavelengths, 1)]
    with RasterOutput(path) as output:
        output.create(width, height, bands, details={"DESCRIPTION": "Synthetic demonstration raster"})
        spatial = osr.SpatialReference()
        spatial.ImportFromEPSG(32646)
        output.dataset.SetProjection(spatial.ExportToWkt())
        output.dataset.SetGeoTransform((650000, 10, 0, 2850000, 0, -10))
        for y in range(0, height, 24):
            checkpoint()
            fraction = fractions[:, y:y + 24]
            data = np.einsum("nl,nyx->lyx", endmembers, fraction)
            data += rng.normal(0, 0.001, data.shape)
            data[:, :, :3] = np.nan
            output.write(data, 0, y)
            report(99 * min(y + 24, height) / height)
        result = output.publish(checkpoint)
    names = ("Demo vegetation", "Demo soil", "Demo water")
    profiles = [Spectrum(label, tuple(values), tuple(wl), source=f"{Path(result).name} | synthetic")
                for label, values in zip(names, endmembers)]
    return result, profiles
