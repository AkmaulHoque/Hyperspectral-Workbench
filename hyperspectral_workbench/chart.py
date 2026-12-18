"""Lightweight Qt spectrum plot."""
import numpy as np
from qgis.PyQt.QtCore import QPointF, QRectF, Qt
from qgis.PyQt.QtGui import QColor, QPainter, QPen
from qgis.PyQt.QtWidgets import QWidget

COLORS = ("#168477", "#c45829", "#3b73bd", "#a04ab5", "#8a7117", "#bd4c73", "#157a99")


class SpectralChart(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.spectra = []
        self.setMinimumHeight(220)
        self.setAccessibleName("Plot of selected spectral profiles")

    def set_spectra(self, spectra):
        self.spectra = spectra
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        palette = self.palette()
        painter.fillRect(self.rect(), palette.base())
        painter.setPen(palette.text().color())
        use_wavelength = bool(self.spectra) and all(
            len(item.wavelengths) == len(item.values) and np.isfinite(item.wavelengths).any()
            for item, _ in self.spectra)
        series = []
        for item, color in self.spectra:
            y = np.asarray(item.values)
            if use_wavelength:
                x = np.asarray(item.wavelengths)
                order = np.argsort(x)
                x, y = x[order], y[order]
            else:
                x = np.arange(1, len(y) + 1)
            if np.any(np.isfinite(x) & np.isfinite(y)):
                series.append((x, y, color))
        if not series:
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Sample a pixel or import a spectrum.")
            return
        limits = [(x[valid], y[valid]) for x, y, _ in series
                  if (valid := np.isfinite(x) & np.isfinite(y)).any()]
        xmin = min(x.min() for x, _ in limits)
        xmax = max(x.max() for x, _ in limits)
        ymin = min(y.min() for _, y in limits)
        ymax = max(y.max() for _, y in limits)
        if xmin == xmax:
            xmin, xmax = xmin - 0.5, xmax + 0.5
        pad = (ymax - ymin) * 0.06 or max(abs(ymax) * 0.06, 0.01)
        ymin, ymax = ymin - pad, ymax + pad
        ticks = np.linspace(0, 1, 5)
        y_labels = [f"{ymin + fraction * (ymax - ymin):.4g}" for fraction in ticks]
        x_labels = [f"{xmin + fraction * (xmax - xmin):.5g}" for fraction in ticks]
        metrics = painter.fontMetrics()
        left = max(metrics.horizontalAdvance(tick) for tick in y_labels) + 12
        right = max(20, metrics.horizontalAdvance(x_labels[-1]) / 2 + 5)
        plot = QRectF(left, 12, max(1, self.width() - left - right), max(1, self.height() - 52))
        for fraction, y_label, x_label in zip(ticks, y_labels, x_labels):
            y_pos = plot.bottom() - plot.height() * fraction
            x_pos = plot.left() + plot.width() * fraction
            painter.setPen(palette.mid().color())
            painter.drawLine(QPointF(plot.left(), y_pos), QPointF(plot.right(), y_pos))
            painter.setPen(palette.text().color())
            painter.drawText(QRectF(3, y_pos - 8, left - 10, 16),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, y_label)
            tick_width = metrics.horizontalAdvance(x_label) + 6
            painter.drawText(QRectF(x_pos - tick_width / 2, plot.bottom() + 3, tick_width, 15),
                             Qt.AlignmentFlag.AlignCenter, x_label)
        painter.drawText(QRectF(plot.left(), plot.bottom() + 19, plot.width(), 17),
                         Qt.AlignmentFlag.AlignCenter, "Wavelength (nm)" if use_wavelength else "Band position")
        for x, y, color in series:
            pen = QPen(QColor(color), 1.7)
            pen.setStyle(Qt.PenStyle.DashLine if color in COLORS[4:] else Qt.PenStyle.SolidLine)
            painter.setPen(pen)
            previous = None
            for wavelength, value in zip(x, y):
                if not (np.isfinite(wavelength) and np.isfinite(value)):
                    previous = None
                    continue
                current = QPointF(plot.left() + (wavelength - xmin) / (xmax - xmin) * plot.width(),
                                  plot.bottom() - (value - ymin) / (ymax - ymin) * plot.height())
                painter.drawPoint(current)
                if previous is not None:
                    painter.drawLine(previous, current)
                previous = current
