# Hyperspectral Workbench

Hyperspectral Workbench is a QGIS plugin for exploring, preparing, and analysing hyperspectral raster cubes. It uses the Python, GDAL, Qt, and NumPy provided with QGIS.

## Developers

- Mr. Akmaul Hoque
- Dr. Manish Kumar Naskar
- Dr. Debashis Chakraborty

## Install and try it

In QGIS Desktop, open **Plugins → Manage and Install Plugins → Install from ZIP** and select the QGIS plugin ZIP. Open **Hyperspectral Workbench** from its toolbar button, then select **Create demo** to try a synthetic vegetation, soil, and water cube.

The packaged workflows were tested with PyQGIS 3.40.6. See the [user guide](hyperspectral_workbench/USER_GUIDE.html) for supported files, spectral metadata, and operation settings.

## Tools

- Inspect wavelength and band-quality metadata, view RGB composites, and export band statistics.
- Stack GeoTIFF, ENVI, and other GDAL-readable raster sources that share a pixel grid.
- Compare spectra sampled from pixels and polygons, and import or export spectral libraries as CSV.
- Subset, smooth, resample, calibrate, clip, or apply continuum removal to raster cubes.
- Calculate spectral indices, run PCA or Spectral Angle Mapper, and estimate endmember fractions with constrained unmixing.
- Run the analysis algorithms from the QGIS Processing Toolbox or the Workbench dock.

## Build a QGIS upload ZIP

Run this command from the repository root with Python 3.

```sh
python scripts/build_plugin.py
```

The script writes the versioned plugin ZIP to `dist/`. The ZIP contains the `hyperspectral_workbench/` plugin directory. Keep generated ZIP files out of the source repository.

The plugin metadata uses the public [source repository](https://github.com/AkmaulHoque/Hyperspectral-Workbench) and [issue tracker](https://github.com/AkmaulHoque/Hyperspectral-Workbench/issues). If you publish from a different repository, update `repository`, `tracker`, and `homepage` in `hyperspectral_workbench/metadata.txt` and rebuild. Submit the versioned plugin ZIP after its metadata URLs are publicly reachable. [QGIS publishing requirements](https://plugins.qgis.org/docs/publish)

## License

GNU General Public License, version 2 or later. See [LICENSE](LICENSE).
