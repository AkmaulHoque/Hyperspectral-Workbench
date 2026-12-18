"""QGIS dock, map interaction and background task lifecycle."""
import csv
import math
import traceback
from dataclasses import replace
from pathlib import Path

from qgis.PyQt.QtCore import QSignalBlocker, Qt, QUrl, pyqtSlot
from qgis.PyQt.QtGui import QColor, QDesktopServices, QIcon
from qgis.PyQt.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDockWidget, QDoubleSpinBox,
    QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QPushButton, QProgressBar, QScrollArea,
    QSpinBox, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)
try:
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction

from qgis.core import (
    Qgis, QgsApplication, QgsContrastEnhancement, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsMessageLog, QgsMultiBandColorRenderer, QgsPalettedRasterRenderer, QgsProject, QgsRasterLayer,
    QgsTask, QgsVectorLayer, QgsWkbTypes,
)
from qgis.gui import QgsMapToolEmitPoint

from .chart import COLORS, SpectralChart
from .cube import (
    Cube, PolygonMask, band_statistics, metadata_overrides, parse_bands,
    polygon_profile, spectra_from_csv, subdatasets,
)
from .demo import create_demo
from .operations import INDEX_PRESETS, OPERATIONS, run_operation, stack_rasters
from .processing_provider import PRESETS, SpectralProvider, polygon_wkb, raster_source

TITLE = "Hyperspectral Workbench"
ROOT = Path(__file__).resolve().parent
RASTER_FILTER = (
    "GDAL raster files (*.tif *.tiff *.hdr *.dat *.img *.bsq *.bil *.bip "
    "*.h5 *.hdf *.hdf5 *.he5 *.nc *.vrt *.jp2);;All files (*)"
)


def button(label, callback, parent):
    control = QPushButton(label, parent)
    control.clicked.connect(callback)
    return control


def row(*widgets):
    layout = QHBoxLayout()
    for widget in widgets:
        layout.addWidget(widget)
    return layout


def label(text=""):
    content = QLabel(text)
    content.setTextFormat(Qt.TextFormat.PlainText)
    content.setWordWrap(True)
    return content


def spin(minimum, maximum, value, decimal=False):
    widget = QDoubleSpinBox() if decimal else QSpinBox()
    widget.setRange(minimum, maximum)
    widget.setValue(value)
    return widget


def shown(value):
    return f"{value:.10g}" if value is not None and math.isfinite(value) else ""


def file_raster(path, parent):
    name = Path(path).stem
    choices = subdatasets(path)
    if not choices:
        return path, name
    titles = [f"{index + 1}. {title}" for index, (_, title) in enumerate(choices)]
    selected, ok = QInputDialog.getItem(parent, "Raster subdatasets", f"Choose a raster array in {name}",
                                        titles, 0, False)
    if not ok:
        return None
    index = titles.index(selected)
    return choices[index][0], f"{name} ({index + 1})"


class LayerStackDialog(QDialog):
    def __init__(self, dock):
        super().__init__(dock)
        self.dock = dock
        self.output = ""
        self.setWindowTitle("Layer Stack")
        self.resize(520, 360)

        layout = QVBoxLayout(self)
        layout.addWidget(label("Add at least two rasters on the same grid. Bands follow the order below."))
        layout.addLayout(row(button("Add project layers…", self.add_project_layers, self),
                             button("Add raster files…", self.add_files, self)))
        self.layers = QListWidget()
        self.layers.setAccessibleName("Raster stack order, top to bottom")
        layout.addWidget(self.layers, 1)
        self.up = button("Move up", lambda: self.move(-1), self)
        self.down = button("Move down", lambda: self.move(1), self)
        self.remove = button("Remove", self.remove_current, self)
        layout.addLayout(row(self.up, self.down, self.remove))

        self.add_to_map = QCheckBox("Add stack to the map and open it in Workbench")
        self.add_to_map.setChecked(True)
        layout.addWidget(self.add_to_map)
        self.status = label()
        layout.addWidget(self.status)
        standard = QDialogButtonBox.StandardButton
        buttons = QDialogButtonBox(standard.Save | standard.Cancel)
        self.save = buttons.button(standard.Save)
        self.save.setText("Save stack…")
        buttons.accepted.connect(self.choose_output)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.layers.currentRowChanged.connect(self.update_controls)
        self.update_controls()

    def update_controls(self):
        index, count = self.layers.currentRow(), self.layers.count()
        self.up.setEnabled(index > 0)
        self.down.setEnabled(0 <= index < count - 1)
        self.remove.setEnabled(index >= 0)
        self.save.setEnabled(count >= 2)

    def items(self):
        return [self.layers.item(index).data(Qt.ItemDataRole.UserRole) for index in range(self.layers.count())]

    def add_input(self, source, name, layer_id=""):
        if any(existing[0] == source for existing in self.items()):
            return
        item = QListWidgetItem(name)
        item.setData(Qt.ItemDataRole.UserRole, (source, name, layer_id))
        item.setToolTip(source)
        self.layers.addItem(item)
        self.layers.setCurrentItem(item)
        self.update_controls()

    def add_project_layers(self):
        project_layers = [layer for layer in QgsProject.instance().layerTreeRoot().layerOrder()
                          if isinstance(layer, QgsRasterLayer) and layer.isValid() and layer.providerType() == "gdal"]
        already_added = {item[0] for item in self.items()}
        available = [layer for layer in project_layers if raster_source(layer) not in already_added]
        if not available:
            self.status.setText("No additional GDAL raster layers are available in the current project.")
            return
        self.status.clear()
        picker = QDialog(self)
        picker.setWindowTitle("Add project raster layers")
        picker.resize(460, 320)
        layout = QVBoxLayout(picker)
        choices = QListWidget()
        choices.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        for layer in available:
            item = QListWidgetItem(f"{layer.name()} ({layer.bandCount()} bands)")
            item.setToolTip(raster_source(layer))
            choices.addItem(item)
        layout.addWidget(choices)
        standard = QDialogButtonBox.StandardButton
        buttons = QDialogButtonBox(standard.Ok | standard.Cancel)
        add = buttons.button(standard.Ok)
        add.setText("Add selected")
        add.setEnabled(False)
        choices.itemSelectionChanged.connect(lambda: add.setEnabled(bool(choices.selectedItems())))
        buttons.accepted.connect(picker.accept)
        buttons.rejected.connect(picker.reject)
        layout.addWidget(buttons)
        if picker.exec() == QDialog.DialogCode.Accepted:
            for index, layer in enumerate(available):
                if choices.item(index).isSelected():
                    self.add_input(raster_source(layer), layer.name(), layer.id())
        picker.deleteLater()

    def add_files(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Add raster files to the stack", "", RASTER_FILTER)
        self.status.clear()
        errors = []
        for path in files:
            try:
                selection = file_raster(path, self)
                if selection:
                    self.add_input(*selection)
            except Exception as error:
                errors.append(f"{Path(path).name}: {error}")
        self.status.setText("\n".join(errors))

    def move(self, delta):
        index = self.layers.currentRow()
        target = index + delta
        if 0 <= index < self.layers.count() and 0 <= target < self.layers.count():
            item = self.layers.takeItem(index)
            self.layers.insertItem(target, item)
            self.layers.setCurrentItem(item)

    def remove_current(self):
        if self.layers.currentRow() >= 0:
            self.layers.takeItem(self.layers.currentRow())
            self.update_controls()

    def choose_output(self):
        path = self.dock.output_path("Save layer stack", "layer_stack.tif", parent=self)
        if path:
            self.output = path
            self.accept()


class WorkTask(QgsTask):
    def __init__(self, description, work, complete):
        super().__init__(description, QgsTask.Flag.CanCancel)
        self.work = work
        self.complete = complete
        self.result = None
        self.error = None
        self.error_details = None

    def checkpoint(self):
        if self.isCanceled():
            raise InterruptedError("Processing cancelled.")

    def report(self, progress):
        self.checkpoint()
        self.setProgress(progress)

    def run(self):
        try:
            self.checkpoint()
            self.result = self.work(self.report, self.checkpoint)
            return True
        except InterruptedError:
            return False
        except Exception as error:
            self.error = str(error) or type(error).__name__
            self.error_details = traceback.format_exc()
            return False

    def finished(self, ok):
        if self.complete:
            if self.error_details:
                QgsMessageLog.logMessage(self.error_details, TITLE, Qgis.MessageLevel.Warning)
            self.complete(self.result if ok else None, self.error)


class HyperspectralWorkbench:
    def __init__(self, iface):
        self.iface = iface
        self.dock = None
        self.provider = None
        self.action = None

    def initGui(self):
        self.provider = SpectralProvider()
        QgsApplication.processingRegistry().addProvider(self.provider)
        self.action = QAction(QIcon(str(ROOT / "icon.svg")), TITLE, self.iface.mainWindow())
        self.action.triggered.connect(self.open_dock)
        self.iface.addPluginToMenu(TITLE, self.action)
        self.iface.addToolBarIcon(self.action)

    def open_dock(self):
        try:
            if self.dock is None:
                dock = WorkbenchDock(self.iface)
                self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
                self.dock = dock
            self.dock.show()
            self.dock.raise_()
        except Exception as error:
            QgsMessageLog.logMessage(traceback.format_exc(), TITLE, Qgis.MessageLevel.Critical)
            self.iface.messageBar().pushCritical(TITLE, f"Could not open the Workbench: {error}")

    def unload(self):
        if self.dock is not None:
            self.dock.shutdown()
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        if self.action is not None:
            self.iface.removePluginMenu(TITLE, self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action.deleteLater()
        if self.provider is not None:
            QgsApplication.processingRegistry().removeProvider(self.provider)


class WorkbenchDock(QDockWidget):
    def __init__(self, iface):
        super().__init__(TITLE, iface.mainWindow())
        self.setObjectName("HyperspectralWorkbenchDock")
        self.iface = iface
        self.source = ""
        self.layer_id = ""
        self.cube = None
        self.overrides = {}
        self.spectra = []
        self.task = None
        self.previous_tool = None
        self.point_tool = None
        self.setMinimumWidth(370)
        content = QWidget()
        layout = QVBoxLayout(content)
        self.stack_button = button("Layer Stack…", self.start_layer_stack, self)
        self.stack_button.setObjectName("layerStackButton")
        layout.addLayout(row(button("Active raster", self.use_active, self),
                             button("Open raster…", self.open_raster, self), self.stack_button))
        self.summary = label("Open a hyperspectral raster or create the synthetic demo.")
        layout.addWidget(self.summary)
        self.apply_scale = QCheckBox("Apply band scale and offset")
        self.apply_scale.setChecked(True)
        self.apply_scale.setToolTip("Use physical values for profiles and processing when calibration is supplied.")
        layout.addLayout(row(self.apply_scale, button("Create demo…", self.start_demo, self),
                             button("Help", self.open_help, self)))
        self.tabs = QTabWidget()
        self.tabs.addTab(self.cube_tab(), "Cube")
        self.tabs.addTab(self.profiles_tab(), "Profiles")
        self.tabs.addTab(self.processing_tab(), "Process")
        layout.addWidget(self.tabs, 1)
        self.status = label()
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.progress = QProgressBar()
        self.cancel = button("Cancel", self.cancel_task, self)
        self.cancel.setEnabled(False)
        layout.addLayout(row(self.progress, self.cancel))
        layout.addWidget(self.status)
        self.setWidget(content)
        self.visibilityChanged.connect(self.on_visibility)

    def open_help(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(ROOT / "USER_GUIDE.html")))

    def on_visibility(self, visible):
        if not visible:
            self.stop_picking()

    def shutdown(self):
        self.stop_picking()
        if self.point_tool is not None:
            try:
                self.point_tool.canvasClicked.disconnect(self.map_clicked)
            except TypeError:
                pass
            self.point_tool.deleteLater()
            self.point_tool = None
        if self.task is not None:
            self.task.complete = None
            self.task.cancel()
            self.task = None
        self.cube = None

    def cube_tab(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        group = QGroupBox("Map display")
        form = QFormLayout(group)
        presets = QComboBox()
        presets.addItems(["Band selection", "Natural colour (665 / 560 / 490 nm)",
                          "Vegetation false colour (842 / 665 / 560 nm)",
                          "SWIR false colour (2200 / 1610 / 665 nm)"])
        presets.activated.connect(self.set_rgb_preset)
        form.addRow("Composite", presets)
        self.rgb = [QComboBox() for _ in range(3)]
        for name, combo in zip(("Red", "Green", "Blue"), self.rgb):
            form.addRow(name, combo)
        form.addRow(button("Apply RGB stretch", self.apply_rgb, self))
        layout.addWidget(group)
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(["Band", "Name", "λ (nm)", "FWHM (nm)",
                                              "Use", "Scale", "Offset", "NoData"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, 1)
        layout.addLayout(row(button("Import band CSV…", self.import_metadata, self),
                             button("Export band CSV…", self.export_metadata, self)))
        layout.addLayout(row(button("Toggle selected good / bad", self.toggle_bands, self),
                             button("Export statistics…", self.export_statistics, self)))
        return widget

    def profiles_tab(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        self.chart = SpectralChart()
        layout.addWidget(self.chart, 1)
        self.profile_list = QListWidget()
        self.profile_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.profile_list.setMaximumHeight(112)
        self.profile_list.itemSelectionChanged.connect(self.update_plot)
        layout.addWidget(self.profile_list)
        layout.addLayout(row(button("Pick pixels on map", self.start_picking, self),
                             button("Mean of selected polygons", self.start_polygon_profile, self)))
        self.col, self.pixel_row = spin(1, 1, 1), spin(1, 1, 1)
        self.col.setAccessibleName("Pixel column, 1-based")
        self.pixel_row.setAccessibleName("Pixel row, 1-based")
        layout.addLayout(row(QLabel("Column"), self.col, QLabel("Row"), self.pixel_row,
                             button("Sample pixel", self.sample_coordinates, self)))
        layout.addLayout(row(button("Import spectra…", self.import_profiles, self),
                             button("Export spectra…", self.export_profiles, self),
                             button("Remove selected", self.remove_selected, self)))
        return widget

    def processing_tab(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        holder = QWidget()
        layout = QVBoxLayout(holder)
        self.operation = QComboBox()
        for key, title in OPERATIONS:
            self.operation.addItem(title, key)
        layout.addWidget(self.operation)
        self.process_form = QFormLayout()
        layout.addLayout(self.process_form)
        self.bands_entry = QLineEdit()
        self.bands_entry.setPlaceholderText("All good bands")
        self.bands_entry.setToolTip("Enter 1-based band numbers or ranges, such as 1,3-8,12.")
        self.width = spin(3, 999, 5)
        self.width.setSingleStep(2)
        self.order = spin(0, 6, 2)
        self.targets = QLineEdit()
        self.targets.setPlaceholderText("550, 665, 705, 842")
        self.index = QComboBox()
        self.index.addItems(PRESETS)
        self.manual_index = QLineEdit()
        self.manual_index.setPlaceholderText("Automatic for presets")
        self.tolerance = spin(0, 500, 25, True)
        self.components = spin(1, 9999, 3)
        self.angle = spin(0.01, 180, 12, True)
        self.all_angles = QCheckBox("Include angle to each reference")
        self.iterations = spin(1, 5000, 250)
        self.reference_info = label("Uses selected profiles, or all profiles when none are selected.")
        self.clip_info = label("Select polygon features in the active vector layer. The cube stays as the input.")
        self.formula = label()
        self.fields = (
            ("Bands", self.bands_entry, {"subset", "clip", "smooth", "derivative", "resample",
                                         "continuum", "pca", "sam", "unmix"}),
            ("Window (bands)", self.width, {"smooth", "derivative"}),
            ("Polynomial order", self.order, {"smooth", "derivative"}),
            ("Target wavelengths (nm)", self.targets, {"resample"}),
            ("Index", self.index, {"index"}),
            ("", self.formula, {"index"}),
            ("Band override", self.manual_index, {"index"}),
            ("Tolerance (nm)", self.tolerance, {"index"}),
            ("Components", self.components, {"pca"}),
            ("", self.reference_info, {"sam", "unmix"}),
            ("Maximum angle (°)", self.angle, {"sam"}),
            ("", self.all_angles, {"sam"}),
            ("Solver iterations", self.iterations, {"unmix"}),
            ("", self.clip_info, {"clip"}),
        )
        for title, field, _ in self.fields:
            if title:
                self.process_form.addRow(title, field)
            else:
                self.process_form.addRow(field)
        self.output_name = QLineEdit()
        self.output_name.setPlaceholderText("Choose a new .tif or .dat file")
        output_widget = QWidget()
        output_row = row(self.output_name, button("Browse…", self.browse_output, self))
        output_row.setContentsMargins(0, 0, 0, 0)
        output_widget.setLayout(output_row)
        self.process_form.addRow("Output", output_widget)
        self.add_output = QCheckBox("Add result to the map")
        self.add_output.setChecked(True)
        layout.addWidget(self.add_output)
        self.run_button = button("Run operation", self.run_processing, self)
        self.run_button.setDefault(True)
        layout.addWidget(self.run_button)
        layout.addStretch(1)
        self.operation.currentIndexChanged.connect(self.refresh_operation)
        self.index.currentIndexChanged.connect(self.refresh_operation)
        scroll.setWidget(holder)
        self.refresh_operation()
        return scroll

    def refresh_operation(self):
        operation = self.operation.currentData()
        for _, field, applicable in self.fields:
            field.setVisible(operation in applicable)
            field_label = self.process_form.labelForField(field)
            if field_label:
                field_label.setVisible(operation in applicable)
        preset = self.index.currentText()
        spec = INDEX_PRESETS.get(preset)
        self.formula.setText(spec[1] if spec else "(A − B) / (A + B)" if preset == PRESETS[-2] else "A / B")
        self.manual_index.setPlaceholderText("Automatic for presets" if spec else "Required, e.g. 12,6")
        self.tolerance.setEnabled(spec is not None)

    def notify(self, message, error=False):
        self.status.setText(message)
        if error:
            self.iface.messageBar().pushWarning(TITLE, message)

    def ensure_cube(self):
        if self.cube is None:
            raise ValueError("Open a raster or choose the active raster first.")
        return self.cube

    def raster_layer(self):
        layer = QgsProject.instance().mapLayer(self.layer_id)
        if not isinstance(layer, QgsRasterLayer) or not layer.isValid():
            raise ValueError("The source raster is missing from the QGIS project. Reopen it to use map tools.")
        return layer

    def set_cube(self, cube, layer, overrides=None):
        self.stop_picking()
        self.cube, self.source, self.layer_id = cube, cube.source, layer.id()
        self.overrides = overrides or {}
        self.summary.setText(f"{layer.name()}  •  {cube.width:,} × {cube.height:,}  •  "
                             f"{len(cube.bands)} bands ({sum(b.good for b in cube.bands)} good)  •  "
                             f"{cube.ds.GetDriver().ShortName}")
        self.summary.setToolTip(cube.source)
        self.col.setRange(1, cube.width)
        self.pixel_row.setRange(1, cube.height)
        self.components.setMaximum(len(cube.bands))
        self.table.setRowCount(len(cube.bands))
        for combo in self.rgb:
            combo.clear()
        for position, band in enumerate(cube.bands):
            values = (str(band.number), band.name, shown(band.wavelength), shown(band.fwhm),
                      "Good" if band.good else "Bad", shown(band.scale), shown(band.offset),
                      "NaN" if band.nodata is not None and math.isnan(band.nodata) else shown(band.nodata))
            for column, value in enumerate(values):
                self.table.setItem(position, column, QTableWidgetItem(value))
            for combo in self.rgb:
                suffix = f" · {shown(band.wavelength)} nm" if shown(band.wavelength) else ""
                combo.addItem(f"{band.number}{suffix}", band.number)
        self.set_rgb_preset(1, silent=True)
        self.notify("Raster ready.")

    def use_active(self):
        try:
            layer = self.iface.activeLayer()
            if not isinstance(layer, QgsRasterLayer) or not layer.isValid():
                raise ValueError("Select a valid GDAL raster in the QGIS Layers panel.")
            source = raster_source(layer)
            overrides = self.overrides if self.layer_id == layer.id() and self.cube else {}
            self.set_cube(Cube(source, overrides), layer, overrides)
        except Exception as error:
            self.notify(str(error), True)

    def open_raster(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open hyperspectral raster", "", RASTER_FILTER)
        if not path:
            return
        try:
            selection = file_raster(path, self)
            if not selection:
                return
            source, name = selection
            cube = Cube(source)
            layer = self.add_raster(cube.source, name)
            self.set_cube(cube, layer)
            self.zoom_to_layer(layer)
        except Exception as error:
            self.notify(str(error), True)

    def add_raster(self, source, name):
        layer = QgsRasterLayer(source, name, "gdal")
        if not layer.isValid():
            raise ValueError("QGIS could not display the raster.")
        QgsProject.instance().addMapLayer(layer)
        return layer

    def zoom_to_layer(self, layer):
        if layer.crs().isValid():
            canvas = self.iface.mapCanvas()
            canvas.setExtent(canvas.mapSettings().layerExtentToOutputExtent(layer, layer.extent()))
            canvas.refresh()

    def set_rgb_preset(self, index, silent=False):
        if index == 0 or self.cube is None:
            return
        targets = ((665, 560, 490), (842, 665, 560), (2200, 1610, 665))[index - 1]
        try:
            bands = [self.cube.nearest(value, 50 if index < 3 else 100) for value in targets]
        except ValueError as error:
            if not silent:
                self.notify(str(error), True)
                return
            bands = [min(index, len(self.cube.bands)) for index in (1, 2, 3)]
        for combo, band in zip(self.rgb, bands):
            combo.setCurrentIndex(combo.findData(band))

    def apply_rgb(self):
        try:
            self.ensure_cube()
            layer = self.raster_layer()
            provider = layer.dataProvider()
            bands = [combo.currentData() for combo in self.rgb]
            renderer = QgsMultiBandColorRenderer(provider, *bands)
            enhancements = (renderer.setRedContrastEnhancement, renderer.setGreenContrastEnhancement,
                            renderer.setBlueContrastEnhancement)
            for band, assign in zip(bands, enhancements):
                low, high = provider.cumulativeCut(band, 0.02, 0.98, sampleSize=50000)
                if math.isfinite(low) and math.isfinite(high) and low < high:
                    ce = QgsContrastEnhancement(provider.dataType(band))
                    ce.setMinimumValue(low, False)
                    ce.setMaximumValue(high, False)
                    ce.setContrastEnhancementAlgorithm(
                        QgsContrastEnhancement.ContrastEnhancementAlgorithm.StretchToMinimumMaximum)
                    assign(ce)
            layer.setRenderer(renderer)
            layer.triggerRepaint()
            QgsProject.instance().layerTreeRoot().findLayer(layer.id()).setItemVisibilityChecked(True)
            self.iface.layerTreeView().refreshLayerSymbology(layer.id())
            self.notify(f"RGB applied to {layer.name()}.")
        except Exception as error:
            self.notify(str(error), True)

    def import_metadata(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import band metadata", "", "CSV (*.csv)")
        if not path:
            return
        try:
            cube = self.ensure_cube()
            patches = metadata_overrides(path, len(cube.bands))
            self.set_cube(Cube(self.source, patches), self.raster_layer(), patches)
            self.notify("Band metadata applied to this session.")
        except Exception as error:
            self.notify(str(error), True)

    def toggle_bands(self):
        try:
            cube = self.ensure_cube()
            selection = self.table.selectionModel().selectedRows()
            if not selection:
                raise ValueError("Select one or more rows in the band table.")
            selected = [cube.band(item.row() + 1) for item in selection]
            overrides = {band: dict(fields) for band, fields in self.overrides.items()}
            for band in selected:
                overrides.setdefault(band.number, {})["good"] = not band.good
            self.set_cube(Cube(self.source, overrides), self.raster_layer(), overrides)
            self.notify(f"Updated quality flags for {len(selected)} bands in this session.")
        except Exception as error:
            self.notify(str(error), True)

    def export_statistics(self):
        try:
            cube = self.ensure_cube()
            rows = self.table.selectionModel().selectedRows()
            indices = sorted(item.row() + 1 for item in rows) or [band.number for band in cube.bands]
            source, overrides = self.source, dict(self.overrides)
            calibrated = self.apply_scale.isChecked()

            def work(report, checkpoint):
                return band_statistics(Cube(source, overrides), indices, calibrated, report)

            def complete(result):
                self.write_csv("Export band statistics", "band_statistics.csv",
                               ("band", "valid_pixels", "valid_pct", "minimum", "maximum", "mean", "population_sd"),
                               ((band, count, shown(pct), shown(low), shown(high), shown(mean), shown(sd))
                                for band, count, pct, low, high, mean, sd in result))

            self.start_task("Calculate band statistics", work, complete)
        except Exception as error:
            self.notify(str(error), True)

    def write_csv(self, title, suggested, headings, rows):
        path, _ = QFileDialog.getSaveFileName(self, title, suggested, "CSV (*.csv)",
                                              options=QFileDialog.Option.DontConfirmOverwrite)
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"
        with open(path, "x", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(headings)
            writer.writerows(rows)
        self.notify(f"Saved {Path(path).name}.")

    def export_metadata(self):
        try:
            cube = self.ensure_cube()
            self.write_csv("Export band metadata", "bands.csv",
                           ("band", "name", "wavelength_nm", "fwhm_nm", "good", "scale", "offset", "nodata"),
                           ((band.number, band.name, shown(band.wavelength), shown(band.fwhm),
                             int(band.good), band.scale, band.offset, band.nodata) for band in cube.bands))
        except Exception as error:
            self.notify(str(error), True)

    def start_picking(self):
        try:
            cube = self.ensure_cube()
            layer = self.raster_layer()
            if not cube.transform or not layer.crs().isValid():
                raise ValueError("Map picking needs a georeferenced grid. Enter a column and row instead.")
            canvas = self.iface.mapCanvas()
            if self.point_tool is None:
                self.point_tool = QgsMapToolEmitPoint(canvas)
                self.point_tool.canvasClicked.connect(self.map_clicked)
            if canvas.mapTool() != self.point_tool:
                self.previous_tool = canvas.mapTool()
                canvas.setMapTool(self.point_tool)
            self.notify("Left-click to add a spectrum. Right-click to stop.")
        except Exception as error:
            self.notify(str(error), True)

    def stop_picking(self):
        canvas = self.iface.mapCanvas()
        if self.point_tool is not None and canvas.mapTool() == self.point_tool:
            previous = self.previous_tool
            if previous is not None:
                canvas.setMapTool(previous)
            else:
                canvas.unsetMapTool(self.point_tool)
        self.previous_tool = None

    def map_clicked(self, point, mouse_button):
        if mouse_button == Qt.MouseButton.RightButton:
            self.stop_picking()
            self.notify("Map picking stopped.")
            return
        if mouse_button != Qt.MouseButton.LeftButton:
            return
        try:
            layer = self.raster_layer()
            project = QgsProject.instance()
            canvas_crs = self.iface.mapCanvas().mapSettings().destinationCrs()
            transform = QgsCoordinateTransform(canvas_crs, layer.crs(), project)
            projected = transform.transform(point)
            col, pixel_row = self.cube.pixel_at(projected.x(), projected.y())
            self.col.setValue(col + 1)
            self.pixel_row.setValue(pixel_row + 1)
            self.sample_coordinates()
        except Exception as error:
            self.notify(str(error), True)

    def sample_coordinates(self):
        try:
            spectrum = self.ensure_cube().pixel(self.col.value() - 1, self.pixel_row.value() - 1,
                                                self.apply_scale.isChecked())
            if not any(spectrum.counts):
                raise ValueError("The selected pixel is NoData in every band.")
            self.add_spectra([spectrum])
            self.notify(f"Added profile {spectrum.name}.")
        except Exception as error:
            self.notify(str(error), True)

    def selected_polygons(self):
        cube = self.ensure_cube()
        layer = self.iface.activeLayer()
        # Cube selection is independent of the current layer in QGIS.
        polygon_type = (Qgis.GeometryType.Polygon if hasattr(Qgis, "GeometryType")
                        else QgsWkbTypes.GeometryType.PolygonGeometry)
        if not isinstance(layer, QgsVectorLayer) or layer.geometryType() != polygon_type:
            raise ValueError("Activate a polygon layer and select one or more features.")
        if not layer.selectedFeatureCount():
            raise ValueError("Select one or more features in the active polygon layer.")
        target = QgsCoordinateReferenceSystem.fromWkt(cube.projection) if cube.projection else self.raster_layer().crs()
        return polygon_wkb(layer.getSelectedFeatures(), layer.crs(), target,
                           QgsProject.instance().transformContext()), layer.name()

    def start_polygon_profile(self):
        try:
            polygons, name = self.selected_polygons()
            source, overrides = self.source, dict(self.overrides)
            calibrated = self.apply_scale.isChecked()
            profile_name = f"{name} mean ({len(polygons)} polygons)"

            def work(report, checkpoint):
                cube = Cube(source, overrides)
                return polygon_profile(cube, PolygonMask(cube, polygons), calibrated, profile_name, report)

            self.start_task("Extract polygon spectrum", work, lambda result: self.add_spectra([result]))
        except Exception as error:
            self.notify(str(error), True)

    def add_spectra(self, profiles):
        blocker = QSignalBlocker(self.profile_list)
        names = {spectrum.name for spectrum in self.spectra}
        self.profile_list.clearSelection()
        for spectrum in profiles:
            name = spectrum.name
            suffix = 2
            while name in names:
                name = f"{spectrum.name} ({suffix})"
                suffix += 1
            names.add(name)
            index = len(self.spectra)
            self.spectra.append(replace(spectrum, name=name))
            item = QListWidgetItem(name)
            item.setToolTip(spectrum.source)
            item.setForeground(QColor(COLORS[index % len(COLORS)]))
            self.profile_list.addItem(item)
            item.setSelected(True)
            self.profile_list.scrollToItem(item)
        del blocker
        self.update_plot()

    def selection(self):
        return sorted(self.profile_list.row(item) for item in self.profile_list.selectedItems())

    def selected_spectra(self):
        return [self.spectra[index] for index in self.selection()] or list(self.spectra)

    def update_plot(self):
        indices = self.selection() or list(range(len(self.spectra)))
        self.chart.set_spectra([(self.spectra[index], COLORS[index % len(COLORS)]) for index in indices])

    def remove_selected(self):
        blocker = QSignalBlocker(self.profile_list)
        for index in reversed(self.selection()):
            self.profile_list.takeItem(index)
            self.spectra.pop(index)
        for index in range(self.profile_list.count()):
            self.profile_list.item(index).setForeground(QColor(COLORS[index % len(COLORS)]))
        del blocker
        self.update_plot()

    def import_profiles(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import reference spectra", "", "CSV (*.csv)")
        if path:
            try:
                profiles = spectra_from_csv(path)
                self.add_spectra(profiles)
                self.notify(f"Imported {len(profiles)} spectra.")
            except Exception as error:
                self.notify(str(error), True)

    def export_profiles(self):
        profiles = self.selected_spectra()
        if not profiles:
            self.notify("Add a spectrum before exporting.", True)
            return

        def rows():
            for spectrum in profiles:
                for index, value in enumerate(spectrum.values):
                    wavelength = spectrum.wavelengths[index] if index < len(spectrum.wavelengths) else None
                    count = spectrum.counts[index] if index < len(spectrum.counts) else None
                    yield spectrum.name, index + 1, shown(wavelength), shown(value), count, spectrum.source
        try:
            self.write_csv("Export spectral profiles", "spectra.csv",
                           ("name", "band", "wavelength_nm", "value", "valid_pixels", "source"), rows())
        except Exception as error:
            self.notify(str(error), True)

    def output_path(self, title, suggested, parent=None):
        path, selected = QFileDialog.getSaveFileName(parent or self, title, suggested,
                                                     "GeoTIFF (*.tif);;ENVI (*.dat)",
                                                     options=QFileDialog.Option.DontConfirmOverwrite)
        if path and not Path(path).suffix:
            path += ".dat" if selected.startswith("ENVI") else ".tif"
        return path

    def browse_output(self):
        path = self.output_path("Choose raster output", self.output_name.text() or f"{self.operation.currentData()}.tif")
        if path:
            self.output_name.setText(path)

    def run_processing(self):
        try:
            cube = self.ensure_cube()
            operation = self.operation.currentData()
            selection = self.bands_entry.text().strip()
            options = {"overrides": dict(self.overrides), "calibrated": self.apply_scale.isChecked()}
            if operation != "index":
                options["bands"] = (parse_bands(selection, len(cube.bands)) if selection else
                                    [band.number for band in cube.bands if band.good])
                if not options["bands"]:
                    raise ValueError("No good bands are available. Enter band numbers explicitly.")
            if operation in ("smooth", "derivative"):
                options.update(width=self.width.value(), order=self.order.value())
            if operation == "resample":
                try:
                    options["targets"] = [float(word) for word in self.targets.text().split(",")]
                except ValueError:
                    raise ValueError("Enter target wavelengths separated by commas, for example 550,665,705,842.")
            if operation == "index":
                manual = self.manual_index.text().strip()
                options.update(preset=self.index.currentText(), tolerance=self.tolerance.value(),
                               index_bands=parse_bands(manual, len(cube.bands)) if manual else [])
            if operation == "pca":
                options["components"] = self.components.value()
            if operation in ("sam", "unmix"):
                options["spectra"] = self.selected_spectra()
            if operation == "sam":
                options.update(max_angle=self.angle.value(), all_angles=self.all_angles.isChecked())
            if operation == "unmix":
                options["iterations"] = self.iterations.value()
            if operation == "clip":
                options["polygons"] = self.selected_polygons()[0]
            dest = self.output_name.text().strip()
            if not dest:
                self.browse_output()
                dest = self.output_name.text().strip()
                if not dest:
                    return
            source = self.source
            add_output = self.add_output.isChecked()

            def work(report, checkpoint):
                return run_operation(source, dest, operation, options, report, checkpoint)

            def complete(result):
                self.output_name.clear()
                self.notify(f"Saved {Path(result).name}.")
                if add_output:
                    layer = self.add_raster(result, Path(result).stem)
                    if operation == "sam":
                        classes = [QgsPalettedRasterRenderer.Class(0, QColor("#92999d"), "Unclassified")]
                        classes.extend(QgsPalettedRasterRenderer.Class(index, QColor(COLORS[(index - 1) % len(COLORS)]),
                                                                       spectrum.name)
                                       for index, spectrum in enumerate(options["spectra"], 1))
                        layer.setRenderer(QgsPalettedRasterRenderer(layer.dataProvider(), 1, classes))
                        layer.triggerRepaint()
                        self.iface.layerTreeView().refreshLayerSymbology(layer.id())

            self.start_task(self.operation.currentText(), work, complete)
        except Exception as error:
            self.notify(str(error), True)

    def start_demo(self):
        dest = self.output_path("Save the synthetic demonstration cube", "Hyperspectral_demo.tif")
        if not dest:
            return

        def complete(result):
            path, profiles = result
            layer = self.add_raster(path, "Hyperspectral demo")
            self.set_cube(Cube(path), layer)
            self.add_spectra(profiles)
            self.apply_rgb()
            self.zoom_to_layer(layer)
            self.notify("Demo ready. Sample a pixel or run NDVI from the Process tab.")

        try:
            self.start_task("Create hyperspectral demo", lambda report, checkpoint: create_demo(dest, report, checkpoint),
                            complete)
        except Exception as error:
            self.notify(str(error), True)

    def start_layer_stack(self):
        try:
            dialog = LayerStackDialog(self)
            try:
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    return
                items = []
                for source, name, layer_id in dialog.items():
                    use_overrides = source == self.source or bool(layer_id and layer_id == self.layer_id)
                    items.append((source, name, dict(self.overrides) if use_overrides else {}))
                dest = dialog.output
                add_to_map = dialog.add_to_map.isChecked()
            finally:
                dialog.deleteLater()
            calibrated = self.apply_scale.isChecked()

            def work(report, checkpoint):
                return stack_rasters(items, dest, calibrated, report, checkpoint)

            def complete(result):
                if add_to_map:
                    cube = Cube(result)
                    layer = self.add_raster(result, Path(result).stem)
                    self.set_cube(cube, layer)
                    self.tabs.setCurrentIndex(0)
                    self.zoom_to_layer(layer)
                self.notify(f"Saved {Path(result).name} ({len(items)} raster inputs).")

            self.start_task("Stack raster layers", work, complete)
        except Exception as error:
            self.notify(str(error), True)

    def start_task(self, description, work, complete):
        if self.task is not None:
            raise ValueError("Wait for the current job or cancel it.")
        project = QgsProject.instance()
        project_file = project.fileName()

        def finished(result, error):
            self.task = None
            self.cancel.setEnabled(False)
            self.run_button.setEnabled(True)
            self.stack_button.setEnabled(True)
            if result is None:
                self.notify(error or "Processing cancelled.", bool(error))
                self.progress.setValue(0)
                return
            self.progress.setValue(100)
            if project.fileName() == project_file:
                try:
                    complete(result)
                except Exception as failure:
                    saved = result if isinstance(result, str) else result[0] if isinstance(result, tuple) else None
                    self.notify(f"Saved {Path(saved).name}. {failure}" if saved else str(failure), True)
            elif isinstance(result, (str, tuple)):
                path = result if isinstance(result, str) else result[0]
                self.notify(f"Saved {Path(path).name}. Open it in the current project to view it.")
            else:
                self.notify("Profile finished after the project changed.")

        task = WorkTask(description, work, finished)
        self.task = task
        task.progressChanged.connect(self.update_task_progress)
        self.progress.setValue(0)
        self.run_button.setEnabled(False)
        self.stack_button.setEnabled(False)
        self.cancel.setEnabled(True)
        self.notify(description + "…")
        if not QgsApplication.taskManager().addTask(task):
            finished(None, "QGIS could not queue the task.")

    @pyqtSlot(float)
    def update_task_progress(self, value):
        if self.task is not None:
            self.progress.setValue(round(value))

    def cancel_task(self):
        if self.task is not None:
            self.task.cancel()
            self.cancel.setEnabled(False)
            self.notify("Cancelling…")
