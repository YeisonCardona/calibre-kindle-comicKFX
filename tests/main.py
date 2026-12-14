import importlib.util
from itertools import chain
import sys

sys.path.append("../calibre-plugin")
from devices import DEVICES


from pathlib import Path
from typing import Tuple, Union
from PIL import Image, ImageColor
import numpy as np

Color = Union[int, Tuple[int, int, int], Tuple[int, int, int, int], str]


def replace_bg_color(
    image: Image.Image,
    new_color=(0, 0, 0),
    tolerance: int = 0,
) -> Image.Image:
    arr = np.array(image.convert("RGB"))
    old = np.array([255, 255, 255], dtype=np.int16)
    mask = np.all(np.abs(arr.astype(np.int16) - old) <= tolerance, axis=-1)
    arr[mask] = new_color
    return Image.fromarray(arr, mode="RGB")


def load_module_as(mod_name: str, module_file: Path, parent_pkg: str = "_kckfxgen_pkg"):
    module_file = (Path(__file__).resolve().parent / module_file).resolve()
    if not module_file.is_file():
        raise FileNotFoundError(f"Module file not found: {module_file}")

    parent_dir = str(module_file.parent)

    if parent_pkg not in sys.modules:
        pkg_spec = importlib.util.spec_from_loader(
            parent_pkg,
            loader=None,
            is_package=True,
        )
        pkg_spec.submodule_search_locations = [parent_dir]
        pkg_mod = importlib.util.module_from_spec(pkg_spec)
        pkg_mod.__path__ = [parent_dir]
        sys.modules[parent_pkg] = pkg_mod

    qualified_name = f"{parent_pkg}.{mod_name}"
    if qualified_name in sys.modules:
        return sys.modules[qualified_name]

    spec = importlib.util.spec_from_file_location(qualified_name, str(module_file))
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load spec for {module_file}")

    module = importlib.util.module_from_spec(spec)
    sys.modules[qualified_name] = module
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


device = DEVICES["paperwhite12"]
# device = DEVICES["none"]
options = {"margin": 0}
device["options"] = options

writer = load_module_as("kdf_writer", Path("../kckfxgen/kdf_writer.py"))


input_path = Path("input_comics")
output_path = Path("output")

if not output_path.exists():
    output_path.mkdir()

image_files = list(chain(input_path.glob("*.png"), input_path.glob("*.jpg")))

for file_path in image_files:
    raw, fmt, width, height, image = writer._load_page_raster_for_kdf(
        file_path,
        rotate_landscape_90=False,
        erase_colorsoft_rainbow=False,
        rainbow_use_gpu=False,
        target=device,
        # auto_crop_comic_page="keep_ratio",
        auto_crop_comic_page="full",
    )

    output_image = output_path / file_path.name
    # image = replace_bg_color(image, new_color=(0, 255, 0), tolerance=5)
    image.save(output_image)
