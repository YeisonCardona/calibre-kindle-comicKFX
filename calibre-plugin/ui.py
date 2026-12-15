import os
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Literal

from PIL.ImImagePlugin import split
from calibre.gui2 import error_dialog, info_dialog
from calibre.gui2.actions import InterfaceAction
from qt.core import (
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QIcon,
    QLabel,
    QPixmap,
    QRadioButton,
    QSpinBox,
    QThread,
    QVBoxLayout,
    pyqtSignal,
    QtWidgets,
)

from .dialog_ui import Ui_Dialog
from .devices import DEVICES

MAX_PARALLEL_WORKERS = 6

WINDOW_TITLE = "Generate Comic KFX - V{{VERSION}}"


class GenerateComicKFXDialog(QDialog):

    def __init__(self, files, parent=None):
        super().__init__(parent)

        self.ui = Ui_Dialog()
        self.ui.setupUi(self)
        self.set_files(files)
        self.set_devices(DEVICES)

        self.setWindowTitle(WINDOW_TITLE)

        self.ui.groupBox_resize.toggled.connect(self.on_groupbox_resize_toggled)

    def set_files(self, files):
        self.ui.listWidget.clear()
        self.ui.listWidget.addItems(files)

    def set_devices(self, devices):
        for i, (name, device) in enumerate(devices.items()):

            if name == "none":
                continue

            setattr(
                self.ui,
                f"radioButton_{name}",
                QtWidgets.QRadioButton(parent=self.ui.widget_devices),
            )
            getattr(self.ui, f"radioButton_{name}").setObjectName(f"radioButton_{name}")
            getattr(self.ui, f"radioButton_{name}").setText(device["name"])

            if device.get("checked", False):
                getattr(self.ui, f"radioButton_{name}").setChecked(True)

            self.ui.gridLayout_widgets.addWidget(
                getattr(self.ui, f"radioButton_{name}"), i, 0, 1, 1
            )

    def target(self):
        options = {"margin": self.ui.spinBox_option_margin.value()}

        if not self.ui.groupBox_resize.isChecked():
            return {"options": options, **DEVICES["none"]}

        if self.ui.radioButton_custom.isChecked():
            return {
                "width": self.ui.spinBox_custom_width.value(),
                "height": self.ui.spinBox_custom_height.value(),
                "dpi": self.ui.spinBox_custom_dpi.value(),
                "opt": options,
            }

        for name, target in DEVICES.items():
            if getattr(self.ui, f"radioButton_{name}").isChecked():
                return {"options": options, **target}
        return None

    def auto_crop_comic_page(self):
        if self.ui.radioButton_autocrop_original.isChecked():
            return "keep_ratio"
        elif self.ui.radioButton_autocrop_device.isChecked():
            return "full"
        else:
            return False

    def reading_order(self) -> Literal["RTL", "LTR"]:
        if self.ui.radioButton_rtl.isChecked():
            return "RTL"
        return "LTR"

    def content_type(self) -> Literal["PDOC", "EBOOK"]:
        if self.ui.radioButton_pdoc.isChecked():
            return "PDOC"
        return "EBOOK"

    def spread_options(self):
        if self.ui.radioButton_spread_normal.isChecked():
            return {
                "page_spread_previews": False,
                "split_spreads": False,
                "rotate_landscape_90": False,
            }
        elif self.ui.radioButton_spread_split.isChecked():
            return {
                "page_spread_previews": False,
                "split_spreads": True,
                "rotate_landscape_90": False,
            }
        elif self.ui.radioButton_spread_preview.isChecked():
            return {
                "page_spread_previews": True,
                "split_spreads": False,
                "rotate_landscape_90": False,
            }
        elif self.ui.radioButton_spread_rotate.isChecked():
            return {
                "page_spread_previews": False,
                "split_spreads": False,
                "rotate_landscape_90": True,
            }

    def on_groupbox_resize_toggled(self, checked: bool) -> None:
        rb = self.ui.radioButton_autocrop_device
        if not checked:

            # Experiemntal widgets
            prev_exclusive = rb.autoExclusive()
            rb.setAutoExclusive(False)
            rb.setChecked(False)
            rb.setAutoExclusive(prev_exclusive)
            rb.setEnabled(False)

            # Options
            self.ui.label_option_margin.setEnabled(False)
            self.ui.spinBox_option_margin.setEnabled(False)

        else:

            # Experiemntal widgets
            rb.setEnabled(True)

            # Options
            self.ui.label_option_margin.setEnabled(True)
            self.ui.spinBox_option_margin.setEnabled(True)


class ComicKfxWorker(QThread):
    progress_updated = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    def __init__(
        self,
        db,
        comic_items,
        options,
        runtime_lib_path,
        max_workers: int = MAX_PARALLEL_WORKERS,
    ):
        super().__init__()
        self.db = db
        self.comic_items = comic_items  # List of tuples: (book_id, cbz_path)
        self.options = options
        self.runtime_lib_path = runtime_lib_path
        self.max_workers = max_workers
        self._db_lock = threading.Lock()
        self._signal_lock = threading.Lock()

    def _prepare_runtime_libraries(self):
        if self.runtime_lib_path not in sys.path:
            sys.path.insert(0, self.runtime_lib_path)

    def _emit_progress(self, message: str):
        with self._signal_lock:
            self.progress_updated.emit(message)

    def _convert_single_item(
        self, convert_to_kfx, idx: int, total: int, book_id: int, comic_file: str
    ):
        with self._db_lock:
            mi = self.db.get_metadata(book_id)
            book_title = mi.title
            book_author = ", ".join(mi.authors)
            book_publisher = mi.publisher

        self._emit_progress(f"Converting ({idx}/{total}): {book_title}")

        with tempfile.TemporaryDirectory(prefix="comic_kfx_") as tmp:
            tmp_path = Path(tmp)

            color_options = {}
            if self.options["target"].get("color", False):
                color_options = {
                    "erase_colorsoft_rainbow": True,
                    "colorsoft_page_workers": 3,
                    "rainbow_use_gpu": True,
                }

            convert_to_kfx(
                Path(comic_file),
                kfx_output_dir=tmp_path,
                #
                # Kindle
                target=self.options["target"],
                cde_content_type=self.options["content_type"],
                layout_view="virtual",
                #
                # Cropping
                auto_crop_comic_page=self.options["auto_crop_comic_page"],
                #
                # Read direction
                split_page_order=self.options["split_page_order"],
                page_progression=self.options["page_progression"],
                #
                # Book metadata
                book_title=book_title,
                book_author=book_author,
                book_publisher=book_publisher,
                #
                # Double pages
                **self.options["spread_options"],
                #
                # Colorsoft
                **color_options,
            )

            kfx_file = next(tmp_path.rglob("*.kfx"), None)
            if not kfx_file:
                raise FileNotFoundError(f"No KFX file generated for '{book_title}'.")

            with self._db_lock:
                self.db.add_format(book_id, "KFX", kfx_file, replace=True)

        return book_title

    def run(self):
        try:
            self._prepare_runtime_libraries()
            from kckfxgen.pipeline import convert_to_kfx

            total = len(self.comic_items)
            if total == 0:
                self.finished.emit(True, "No CBZ or CBR files to convert.")
                return

            errors = []
            with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
                futures = {
                    executor.submit(
                        self._convert_single_item,
                        convert_to_kfx,
                        idx,
                        total,
                        book_id,
                        comic_file,
                    ): (book_id, comic_file)
                    for idx, (book_id, comic_file) in enumerate(self.comic_items, 1)
                }

                for future in as_completed(futures):
                    _, comic_file = futures[future]
                    try:
                        future.result()
                    except Exception as exc:
                        errors.append(f"{Path(comic_file).name}: {exc}")

            if errors:
                self.finished.emit(
                    False,
                    "Some conversions failed:\n" + "\n".join(errors),
                )
            else:
                self.finished.emit(
                    True, "All KFX files have been generated successfully."
                )
        except Exception as e:
            self.finished.emit(False, str(e))


class GenerateComicKFX(InterfaceAction):

    name = "Generate Comic KFX"

    action_spec = (
        "Generate Comic KFX",
        None,
        "Generate optimized KFX for comics",
        None,
    )

    def __init__(self, gui, site_customization):
        super().__init__(gui, site_customization)
        self._active_workers = set()

    def _get_lib_path(self):
        plugin_dir = os.path.dirname(os.path.abspath(__file__))
        target_lib_dir = os.path.join(plugin_dir, "_comic_kfx_libs")
        real_lib_path = os.path.join(target_lib_dir, "lib")

        if not os.path.exists(real_lib_path):
            if ".zip" in plugin_dir:
                zip_path = plugin_dir.split(".zip")[0] + ".zip"
                plugins_dir = os.path.dirname(zip_path)
                target_lib_dir = os.path.join(plugins_dir, "_comic_kfx_libs")
                real_lib_path = os.path.join(target_lib_dir, "lib")
                if not os.path.exists(real_lib_path):
                    os.makedirs(target_lib_dir, exist_ok=True)
                    import zipfile

                    with zipfile.ZipFile(zip_path, "r") as z:
                        for filename in z.namelist():
                            if filename.startswith("lib/"):
                                z.extract(filename, target_lib_dir)
        return real_lib_path

    def genesis(self):
        resources = self.load_resources(["images/icon.png"])
        pixmap = QPixmap()
        loaded = pixmap.loadFromData(resources["images/icon.png"])

        if loaded:
            icon = QIcon(pixmap)
            self.qaction.setIcon(icon)

        self.qaction.triggered.connect(self.run)

    def run(self):
        rows = self.gui.library_view.selectionModel().selectedRows()

        if not rows:
            info_dialog(
                self.gui,
                WINDOW_TITLE,
                "Select a book first.",
                show=True,
            )
            return

        model = self.gui.library_view.model()
        book_ids = list(map(model.id, rows))
        db = self.gui.current_db.new_api

        comic_items = []
        missing = []

        for book_id in book_ids:
            mi = db.get_metadata(book_id)
            formats = db.formats(book_id)
            format_paths = {fmt: db.format_abspath(book_id, fmt) for fmt in formats}

            if "CBZ" in format_paths:
                comic_items.append((book_id, format_paths["CBZ"]))
            elif "ZIP" in format_paths:
                comic_items.append((book_id, format_paths["ZIP"]))
            elif "CBR" in format_paths:
                comic_items.append((book_id, format_paths["CBR"]))
            elif "RAR" in format_paths:
                comic_items.append((book_id, format_paths["RAR"]))
            else:
                missing.append(mi.title)

        if missing:
            info_dialog(
                self.gui,
                WINDOW_TITLE,
                f"Missing CBZ or CBR for:\n{'\n'.join(missing)}",
                show=True,
            )
            if not comic_items:
                return

        comic_filenames = [Path(path).name for _, path in comic_items]
        dialog = GenerateComicKFXDialog(
            files=comic_filenames,
            parent=self.gui,
        )

        if dialog.exec() == QDialog.DialogCode.Accepted:
            options = {
                "page_progression": "rtl" if dialog.reading_order() == "RTL" else "ltr",
                "split_page_order": (
                    "right-left" if dialog.reading_order() == "RTL" else "left-right"
                ),
                "content_type": dialog.content_type(),
                "target": dialog.target(),
                "auto_crop_comic_page": dialog.auto_crop_comic_page(),
                "spread_options": dialog.spread_options(),
            }

            runtime_lib_path = self._get_lib_path()

            self.qaction.setEnabled(False)
            self.gui.status_bar.showMessage("Preparing KFX conversion worker...")

            worker = ComicKfxWorker(
                db=db,
                comic_items=comic_items,
                options=options,
                runtime_lib_path=runtime_lib_path,
                max_workers=MAX_PARALLEL_WORKERS,
            )
            self._active_workers.add(worker)
            worker.progress_updated.connect(self.on_progress_updated)
            worker.finished.connect(
                lambda success, message, w=worker: self.on_finished(success, message, w)
            )
            worker.start()

    def on_progress_updated(self, message):
        self.gui.status_bar.showMessage(message)

    def on_finished(self, success, message, worker=None):
        self.gui.status_bar.clearMessage()
        self.qaction.setEnabled(True)

        if worker is not None:
            self._active_workers.discard(worker)
            worker.deleteLater()

        if success:
            info_dialog(
                self.gui,
                WINDOW_TITLE,
                message,
                show=True,
            )
            self.gui.library_view.model().reset()
        else:
            error_dialog(
                self.gui,
                WINDOW_TITLE,
                f"Conversion failed:\n{message}",
                show=True,
            )
