"""Build an upload archive from this checkout's plugin source."""

import configparser
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "hyperspectral_workbench"
EXPECTED_FILES = {"LICENSE", "__init__.py", "metadata.txt", "USER_GUIDE.html", "icon.svg"}


def build():
    files = [path for path in sorted(PLUGIN.iterdir()) if path.is_file()]
    if not EXPECTED_FILES.issubset(path.name for path in files):
        raise ValueError("The plugin directory is missing required release files.")

    config = configparser.ConfigParser(interpolation=None)
    config.read(PLUGIN / "metadata.txt", encoding="utf-8")
    version = config["general"]["version"]
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version):
        raise ValueError("The plugin version must use dotted numbers.")

    output = ROOT / "dist" / f"Hyperspectral_Workbench_QGIS_Upload_{version}.zip"
    output.parent.mkdir(exist_ok=True)
    with ZipFile(output, "x", ZIP_DEFLATED) as archive:
        for path in files:
            if path.name in EXPECTED_FILES or path.suffix == ".py":
                archive.write(path, path.relative_to(ROOT).as_posix())
    return output


if __name__ == "__main__":
    print(build())
