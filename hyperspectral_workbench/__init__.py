"""QGIS entry point for Hyperspectral Workbench."""


def classFactory(iface):
    from .plugin import HyperspectralWorkbench

    return HyperspectralWorkbench(iface)
