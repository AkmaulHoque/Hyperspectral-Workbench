"""Processing Toolbox, batch and Model Designer entry points."""
from qgis.core import (
    Qgis, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsGeometry, QgsProcessing,
    QgsProcessingAlgorithm, QgsProcessingException, QgsProcessingParameterBoolean,
    QgsProcessingParameterEnum, QgsProcessingParameterFeatureSource, QgsProcessingParameterFile,
    QgsProcessingParameterNumber, QgsProcessingParameterRasterDestination,
    QgsProcessingParameterRasterLayer, QgsProcessingParameterString, QgsProcessingProvider,
)

from .cube import Cube, metadata_overrides, parse_bands, spectra_from_csv
from .operations import INDEX_PRESETS, OPERATIONS, run_operation

PRESETS = tuple(INDEX_PRESETS) + ("Normalized difference", "Ratio")
LABELS = dict(OPERATIONS)
NUMBER_TYPE = (Qgis.ProcessingNumberParameterType if hasattr(Qgis, "ProcessingNumberParameterType")
               else QgsProcessingParameterNumber.Type)


def raster_source(layer):
    # Keep quoted GDAL subdataset identifiers. The QGIS source may also include
    # provider-only open options following a vertical bar.
    return layer.source().split("|", 1)[0]


def polygon_wkb(features, source_crs, target_crs, context):
    if not source_crs.isValid() or not target_crs.isValid():
        raise ValueError("The raster and polygons need valid coordinate reference systems.")
    transform = QgsCoordinateTransform(source_crs, target_crs, context)
    polygons = []
    for feature in features:
        if not feature.hasGeometry():
            continue
        geometry = QgsGeometry(feature.geometry())
        if geometry.isEmpty():
            continue
        if source_crs != target_crs:
            if geometry.transform(transform) != Qgis.GeometryOperationResult.Success:
                raise ValueError("Could not reproject a polygon to the raster CRS.")
        if not geometry.isGeosValid():
            raise ValueError(f"Feature {feature.id()} has an invalid polygon. Run Fix geometries first.")
        polygons.append(bytes(geometry.asWkb()))
    if not polygons:
        raise ValueError("Select one or more polygon features.")
    return polygons


class SpectralAlgorithm(QgsProcessingAlgorithm):
    def __init__(self, operation):
        super().__init__()
        self.operation = operation

    def name(self):
        return self.operation

    def displayName(self):
        return LABELS[self.operation]

    def group(self):
        return ("Analysis" if self.operation in ("index", "pca", "sam", "unmix")
                else "Cube preparation")

    def groupId(self):
        return "analysis" if self.group() == "Analysis" else "preparation"

    def createInstance(self):
        return SpectralAlgorithm(self.operation)

    def shortHelpString(self):
        help_text = {
            "index": "Presets find the closest usable bands within the stated tolerance. Enter ordered band numbers to override.",
            "sam": "Spectral CSV columns are name,wavelength_nm,value. The output contains class ID and minimum angle in degrees. Class 0 is unclassified.",
            "unmix": "Spectral CSV columns are name,wavelength_nm,value. Choose at least two endmembers. The final output band is reconstruction RMSE.",
            "clip": "Clips the raster to the polygon extent and masks pixels outside polygon centres.",
            "pca": "Fits a centred covariance PCA to pixels valid in every selected band and writes component scores.",
            "resample": "Uses linear interpolation between wavelengths. Enter a strictly increasing list in nanometres.",
        }
        return help_text.get(self.operation, "Choose input bands and save the result to a new raster.")

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterRasterLayer("INPUT", "Source raster"))
        if self.operation != "index":
            self.addParameter(QgsProcessingParameterString(
                "BANDS", "Band numbers or ranges (blank uses all good bands)", optional=True))
        self.addParameter(QgsProcessingParameterFile(
            "METADATA", "Band metadata CSV", extension="csv", optional=True))
        self.addParameter(QgsProcessingParameterBoolean("CALIBRATED", "Apply scale and offset", True))
        if self.operation in ("smooth", "derivative"):
            self.addParameter(QgsProcessingParameterNumber("WIDTH", "Odd window length (bands)",
                                                           defaultValue=5, minValue=3))
            self.addParameter(QgsProcessingParameterNumber("ORDER", "Polynomial order",
                                                           defaultValue=2, minValue=0, maxValue=6))
        if self.operation == "resample":
            self.addParameter(QgsProcessingParameterString("TARGETS", "Target wavelengths (nm, comma-separated)"))
        if self.operation == "index":
            self.addParameter(QgsProcessingParameterEnum("PRESET", "Index", list(PRESETS), defaultValue=0))
            self.addParameter(QgsProcessingParameterNumber(
                "TOLERANCE", "Maximum distance to target wavelength (nm)",
                NUMBER_TYPE.Double, 25.0, minValue=0))
            self.addParameter(QgsProcessingParameterString(
                "INDEX_BANDS", "Ordered source bands for manual selection", optional=True))
        if self.operation == "pca":
            self.addParameter(QgsProcessingParameterNumber("COMPONENTS", "Number of components",
                                                           defaultValue=3, minValue=1))
        if self.operation in ("sam", "unmix"):
            self.addParameter(QgsProcessingParameterFile("REFERENCES", "Reference spectra CSV", extension="csv"))
        if self.operation == "sam":
            self.addParameter(QgsProcessingParameterNumber(
                "ANGLE", "Maximum spectral angle (degrees)", NUMBER_TYPE.Double,
                12.0, minValue=0.01, maxValue=180.0))
            self.addParameter(QgsProcessingParameterBoolean("ALL_ANGLES", "Export angles to individual references", False))
        if self.operation == "unmix":
            self.addParameter(QgsProcessingParameterNumber("ITERATIONS", "Maximum solver iterations",
                                                           defaultValue=250, minValue=1, maxValue=5000))
        if self.operation == "clip":
            polygon_type = (Qgis.ProcessingSourceType.VectorPolygon if hasattr(Qgis, "ProcessingSourceType")
                            else QgsProcessing.SourceType.TypeVectorPolygon)
            self.addParameter(QgsProcessingParameterFeatureSource(
                "POLYGONS", "Clip polygons", [polygon_type]))
        self.addParameter(QgsProcessingParameterRasterDestination("OUTPUT", "Output raster"))

    def processAlgorithm(self, parameters, context, feedback):
        def checkpoint():
            if feedback.isCanceled():
                raise InterruptedError("Processing cancelled.")

        def report(value):
            checkpoint()
            feedback.setProgress(value)

        layer = self.parameterAsRasterLayer(parameters, "INPUT", context)
        if layer is None:
            raise QgsProcessingException("Choose a valid source raster.")
        source = raster_source(layer)
        output = self.parameterAsOutputLayer(parameters, "OUTPUT", context)
        try:
            cube = Cube(source)
            options = {"calibrated": self.parameterAsBool(parameters, "CALIBRATED", context)}
            metadata = self.parameterAsFile(parameters, "METADATA", context)
            if metadata:
                options["overrides"] = metadata_overrides(metadata, len(cube.bands))
                cube = Cube(source, options["overrides"])
            if self.operation != "index":
                selection = self.parameterAsString(parameters, "BANDS", context).strip()
                options["bands"] = (parse_bands(selection, len(cube.bands)) if selection else
                                    [band.number for band in cube.bands if band.good])
                if not options["bands"]:
                    raise ValueError("No good bands are available. Specify band numbers explicitly.")
            if self.operation in ("smooth", "derivative"):
                options.update(width=self.parameterAsInt(parameters, "WIDTH", context),
                               order=self.parameterAsInt(parameters, "ORDER", context))
            if self.operation == "resample":
                options["targets"] = [float(word) for word in
                                      self.parameterAsString(parameters, "TARGETS", context).split(",")]
            if self.operation == "index":
                manual = self.parameterAsString(parameters, "INDEX_BANDS", context).strip()
                options.update(preset=PRESETS[self.parameterAsEnum(parameters, "PRESET", context)],
                               tolerance=self.parameterAsDouble(parameters, "TOLERANCE", context),
                               index_bands=parse_bands(manual, len(cube.bands)) if manual else [])
            if self.operation == "pca":
                options["components"] = self.parameterAsInt(parameters, "COMPONENTS", context)
            if self.operation in ("sam", "unmix"):
                options["spectra"] = spectra_from_csv(self.parameterAsFile(parameters, "REFERENCES", context))
            if self.operation == "sam":
                options.update(max_angle=self.parameterAsDouble(parameters, "ANGLE", context),
                               all_angles=self.parameterAsBool(parameters, "ALL_ANGLES", context))
            if self.operation == "unmix":
                options["iterations"] = self.parameterAsInt(parameters, "ITERATIONS", context)
            if self.operation == "clip":
                polygons = self.parameterAsSource(parameters, "POLYGONS", context)
                if polygons is None:
                    raise ValueError("Choose a polygon input.")
                target = QgsCoordinateReferenceSystem.fromWkt(cube.projection)
                options["polygons"] = polygon_wkb(polygons.getFeatures(), polygons.sourceCrs(),
                                                   target, context.transformContext())
            cube = None
            result = run_operation(source, output, self.operation, options, report, checkpoint)
            feedback.setProgress(100)
            return {"OUTPUT": result}
        except InterruptedError:
            return {}
        except Exception as error:
            raise QgsProcessingException(str(error)) from error


class SpectralProvider(QgsProcessingProvider):
    def id(self):
        return "hyperwork"

    def name(self):
        return "Hyperspectral Workbench"

    def loadAlgorithms(self):
        for operation, _ in OPERATIONS:
            self.addAlgorithm(SpectralAlgorithm(operation))
