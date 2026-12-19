"""Batch dialog: render a whole folder of images with the current Studio look (Lot P1.6A).

The dialog collects an input folder, an output folder, a recursion flag, an output
format and a worker count, then renders every image through the same studio render
path the preview uses (:func:`lattice.ui.studio_worker.render_studio_rgb8`) and writes
PNG or WebP files. The work runs on a dedicated ``QThread`` so the GUI never blocks;
inside the worker a ``ThreadPoolExecutor`` parallelises the files when jobs > 1, and a
cooperative ``threading.Event`` plus ``cancel_futures`` stops everything promptly when
the user cancels.
"""

from __future__ import annotations

import copy
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image as PILImage
from PySide6.QtCore import QObject, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from lattice import color
from lattice.i18n import tr as _i18n_tr
from lattice.pipeline import PipelineSpec
from lattice.types import Image
from lattice.ui.export_writers import write_png, write_webp
from lattice.ui.studio_worker import StudioRenderContext, render_studio_rgb8

IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {"png", "webp", "jpg", "jpeg", "bmp", "gif", "tif", "tiff"}
)
BATCH_FORMATS: tuple[str, ...] = ("png", "webp")
FORMAT_SUFFIX = {"png": ".png", "webp": ".webp"}
MIN_JOBS, MAX_JOBS = 1, 16
THREAD_STOP_MS = 5000


def default_jobs() -> int:
    """Return the default worker count: at most 4, at least 1, never above the CPU count."""
    return min(4, max(1, os.cpu_count() or 1))


def load_image(path: Path) -> Image:
    """Load path as a float32 RGB (or RGBA when transparent) image, raising on failure."""
    target = Path(path)
    if not target.is_file():
        raise ValueError(f"image not found: {target}")
    with PILImage.open(target) as handle:
        return color.to_float_auto(handle)


def collect_images(input_dir: Path, recursive: bool) -> list[Path]:
    """Return the sorted image files of input_dir, mirroring the tree when recursive."""
    found = input_dir.rglob("*") if recursive else input_dir.iterdir()
    return sorted(
        path
        for path in found
        if path.is_file() and path.suffix.lower().lstrip(".") in IMAGE_EXTENSIONS
    )


def _destination(output_dir: Path, item: Path, input_dir: Path, fmt: str, recursive: bool) -> Path:
    """Return where one input file is written, mirroring the tree when recursive."""
    relative = item.relative_to(input_dir) if recursive else Path(item.name)
    return output_dir / relative.with_name(relative.stem + FORMAT_SUFFIX[fmt])


def plan_destinations(
    files: list[Path], output_dir: Path, input_dir: Path, fmt: str, recursive: bool
) -> dict[Path, Path]:
    """Map every input file to a unique destination, disambiguating collisions.

    Files whose base destination collides (``a.png`` and ``a.jpg`` both becoming
    ``a.png``) are renamed deterministically with their source suffix
    (``a_png.png``, ``a_jpg.png``), then a numeric suffix when a collision remains,
    so no worker thread can ever overwrite another file's output.
    """
    groups: dict[Path, list[Path]] = {}
    for item in files:
        base = _destination(output_dir, item, input_dir, fmt, recursive)
        groups.setdefault(base, []).append(item)
    taken: set[Path] = set()
    assigned: dict[Path, Path] = {}
    for dest in sorted(groups):
        claimants = groups[dest]
        if len(claimants) == 1:
            taken.add(dest)
            assigned[claimants[0]] = dest
    for dest in sorted(groups):
        claimants = groups[dest]
        if len(claimants) == 1:
            continue
        for item in claimants:
            stem = f"{dest.stem}_{item.suffix.lower().lstrip('.')}"
            candidate = dest.with_name(f"{stem}{dest.suffix}")
            index = 2
            while candidate in taken:
                candidate = dest.with_name(f"{stem}_{index}{dest.suffix}")
                index += 1
            taken.add(candidate)
            assigned[item] = candidate
    return assigned


class _BatchWorker(QObject):
    """Runs the whole batch on a QThread and reports progress and per-file results."""

    progress = Signal(int, int)  # done, total
    file_done = Signal(str, bool)  # file name, succeeded
    collect_error = Signal(str)  # OSError message from collect_images
    done = Signal(int, int)  # succeeded, failed

    def __init__(
        self,
        input_dir: Path,
        output_dir: Path,
        spec: PipelineSpec,
        *,
        recursive: bool = False,
        fmt: str = "png",
        jobs: int = 1,
        context: StudioRenderContext | None = None,
        cancel: threading.Event | None = None,
    ) -> None:
        """Store the immutable batch description and the cooperative cancel event."""
        super().__init__()
        self._input_dir = Path(input_dir)
        self._output_dir = Path(output_dir)
        self._spec = spec
        self._recursive = recursive
        self._fmt = fmt
        self._jobs = max(MIN_JOBS, int(jobs))
        self._context = context
        self._cancel = cancel if cancel is not None else threading.Event()
        self._destinations: dict[Path, Path] = {}

    def _cancelled(self) -> bool:
        """Return True when the cooperative event or the thread interruption fired."""
        if self._cancel.is_set():
            return True
        thread = QThread.currentThread()
        return thread.isInterruptionRequested()

    def _render_one(self, item: Path) -> tuple[str, bool]:
        """Render one file and write it; return (file name, succeeded)."""
        if self._cancel.is_set():
            return item.name, False
        destination = self._destinations.get(item)
        if destination is None:
            destination = _destination(
                self._output_dir, item, self._input_dir, self._fmt, self._recursive
            )
        image = load_image(item)
        # deepcopy: the pool threads must never share a mutable spec.
        rendered = render_studio_rgb8(image, copy.deepcopy(self._spec), context=self._context)
        if self._cancel.is_set():
            return item.name, False
        destination.parent.mkdir(parents=True, exist_ok=True)
        if self._fmt == "webp":
            write_webp(rendered, destination)
        else:
            write_png(rendered, destination)
        return item.name, True

    def _run_all(self, files: list[Path]) -> tuple[int, int]:
        """Render every file, sequentially or through a pool, honouring cancellation."""
        succeeded = 0
        failed = 0
        if self._jobs == 1 or len(files) <= 1:
            for item in files:
                if self._cancelled():
                    break
                try:
                    name, ok = self._render_one(item)
                except Exception:  # noqa: BLE001 - one bad file must not stop the batch
                    name, ok = item.name, False
                succeeded += int(ok)
                failed += int(not ok)
                self.file_done.emit(name, ok)
                self.progress.emit(succeeded + failed, len(files))
            return succeeded, failed
        pool = ThreadPoolExecutor(max_workers=min(self._jobs, len(files)))
        try:
            futures = [pool.submit(self._render_one, item) for item in files]
            for item, future in zip(files, futures, strict=True):
                if self._cancelled():
                    break
                try:
                    name, ok = future.result()
                except Exception:  # noqa: BLE001 - see the sequential branch
                    name, ok = item.name, False
                succeeded += int(ok)
                failed += int(not ok)
                self.file_done.emit(name, ok)
                self.progress.emit(succeeded + failed, len(files))
        finally:
            # wait=True + cancel_futures: no write can happen after done is emitted
            # or after the dialog closed; queued futures are dropped at once.
            pool.shutdown(wait=True, cancel_futures=True)
        return succeeded, failed

    @Slot()
    def run(self) -> None:
        """Collect the files, plan unique destinations, render them and emit done once."""
        try:
            files = collect_images(self._input_dir, self._recursive)
        except OSError as exc:
            # An unreadable folder is an error, unlike an empty one (zero files).
            self.collect_error.emit(str(exc))
            self.done.emit(0, 0)
            return
        self._destinations = plan_destinations(
            files, self._output_dir, self._input_dir, self._fmt, self._recursive
        )
        self.progress.emit(0, len(files))
        succeeded, failed = self._run_all(files)
        self.done.emit(succeeded, failed)


class BatchDialog(QDialog):
    """Modal dialog rendering a folder of images with the current Studio spec."""

    finished_batch = Signal(int, int)  # succeeded, failed

    def __init__(
        self,
        spec: PipelineSpec,
        *,
        context: StudioRenderContext | None = None,
        parent: QWidget | None = None,
        tr=_i18n_tr,
    ) -> None:
        """Build the dialog around the immutable pipeline spec of the Studio."""
        super().__init__(parent)
        self._tr = tr
        self.spec = spec
        self._context = context
        self._cancel = threading.Event()
        self._thread: QThread | None = None
        self._worker: _BatchWorker | None = None
        self._running = False
        self._collect_error = ""
        self.setWindowTitle(self._tr("Batch render"))
        self._build()

    def _build(self) -> None:
        """Create the folder rows, the options, the progress bar and the buttons."""
        self.input_edit = QLineEdit(self)
        self.input_edit.setObjectName("batch_input_dir")
        self.input_edit.setPlaceholderText(self._tr("Input folder"))
        input_button = QPushButton(self._tr("Browse…"), self)
        input_button.setObjectName("batch_input_browse")
        input_button.setAutoDefault(False)
        input_button.clicked.connect(lambda: self._browse(self.input_edit))
        input_row = QHBoxLayout()
        input_row.setContentsMargins(0, 0, 0, 0)
        input_row.addWidget(self.input_edit)
        input_row.addWidget(input_button)

        self.output_edit = QLineEdit(self)
        self.output_edit.setObjectName("batch_output_dir")
        self.output_edit.setPlaceholderText(self._tr("Output folder"))
        output_button = QPushButton(self._tr("Browse…"), self)
        output_button.setObjectName("batch_output_browse")
        output_button.setAutoDefault(False)
        output_button.clicked.connect(lambda: self._browse(self.output_edit))
        output_row = QHBoxLayout()
        output_row.setContentsMargins(0, 0, 0, 0)
        output_row.addWidget(self.output_edit)
        output_row.addWidget(output_button)

        self.recursive_check = QCheckBox(self._tr("Recurse into subfolders"), self)
        self.recursive_check.setObjectName("batch_recursive")
        self.recursive_check.setChecked(False)

        self.format_combo = QComboBox(self)
        self.format_combo.setObjectName("batch_format")
        for fmt in BATCH_FORMATS:
            self.format_combo.addItem(fmt.upper(), fmt)

        self.jobs_spin = QSpinBox(self)
        self.jobs_spin.setObjectName("batch_jobs")
        self.jobs_spin.setRange(MIN_JOBS, MAX_JOBS)
        self.jobs_spin.setValue(default_jobs())

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setObjectName("batch_progress")
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)

        self.status_label = QLabel(self)
        self.status_label.setObjectName("batch_status")
        self.status_label.setWordWrap(True)

        self.run_button = QPushButton(self._tr("Run"), self)
        self.run_button.setObjectName("batch_run")
        self.run_button.setDefault(True)
        self.run_button.clicked.connect(self.start_batch)
        self.cancel_button = QPushButton(self._tr("Cancel"), self)
        self.cancel_button.setObjectName("batch_cancel")
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.clicked.connect(self.cancel_batch)
        self.cancel_button.setEnabled(False)
        self.close_button = QPushButton(self._tr("Close"), self)
        self.close_button.setObjectName("batch_close")
        self.close_button.setAutoDefault(False)
        self.close_button.clicked.connect(self.reject)
        button_row = QHBoxLayout()
        button_row.addWidget(self.run_button)
        button_row.addWidget(self.cancel_button)
        button_row.addStretch(1)
        button_row.addWidget(self.close_button)

        form = QFormLayout()
        form.addRow(self._tr("Input folder"), input_row)
        form.addRow(self._tr("Output folder"), output_row)
        form.addRow(self.recursive_check)
        options_row = QHBoxLayout()
        options_row.addWidget(QLabel(self._tr("Format"), self))
        options_row.addWidget(self.format_combo)
        options_row.addWidget(QLabel(self._tr("Jobs"), self))
        options_row.addWidget(self.jobs_spin)
        options_row.addStretch(1)
        form.addRow(self._tr("Options"), options_row)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.progress_bar)
        layout.addWidget(self.status_label)
        layout.addLayout(button_row)

    def _browse(self, edit: QLineEdit) -> None:
        """Ask for a directory and write it into edit."""
        current = edit.text().strip() or str(Path.home())
        path = QFileDialog.getExistingDirectory(self, self._tr("Choose a folder"), current)
        if path:
            edit.setText(path)

    def _set_status(self, message: str) -> None:
        """Show message in the status label."""
        self.status_label.setText(message)

    def _validate(self) -> tuple[Path, Path] | None:
        """Return the (input, output) folders, or None with a status message when invalid."""
        input_text = self.input_edit.text().strip()
        output_text = self.output_edit.text().strip()
        if not input_text or not output_text:
            self._set_status(self._tr("Choose an input and an output folder first."))
            return None
        input_dir = Path(input_text)
        output_dir = Path(output_text)
        if not input_dir.is_dir():
            self._set_status(self._tr("Input folder not found: {path}.", path=input_text))
            return None
        if output_dir.exists() and not output_dir.is_dir():
            self._set_status(
                self._tr("Output path exists and is not a folder: {path}.", path=output_text)
            )
            return None
        if input_dir.resolve() == output_dir.resolve():
            self._set_status(self._tr("Input and output folders must differ."))
            return None
        if self.recursive_check.isChecked() and output_dir.resolve().is_relative_to(
            input_dir.resolve()
        ):
            # Recursing would re-read the batch's own outputs on the next run.
            self._set_status(
                self._tr("Output folder must not be inside the input folder when recursing.")
            )
            return None
        return input_dir, output_dir

    def start_batch(self) -> None:
        """Validate the folders and start the worker thread; refuse invalid input."""
        if self._running:
            return
        folders = self._validate()
        if folders is None:
            return
        input_dir, output_dir = folders
        fmt = str(self.format_combo.currentData() or "png")
        jobs = int(self.jobs_spin.value())
        recursive = self.recursive_check.isChecked()
        self._cancel.clear()
        self._collect_error = ""
        self._running = True
        self.run_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self._set_status(self._tr("Rendering…"))
        thread = QThread(self)
        worker = _BatchWorker(
            input_dir,
            output_dir,
            self.spec,
            recursive=recursive,
            fmt=fmt,
            jobs=jobs,
            context=self._context,
            cancel=self._cancel,
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_progress)
        worker.file_done.connect(self._on_file_done)
        worker.collect_error.connect(self._on_collect_error)
        worker.done.connect(self._on_done)
        thread.finished.connect(worker.deleteLater)
        self._thread = thread
        self._worker = worker
        thread.start()

    def cancel_batch(self) -> None:
        """Ask the running batch to stop at the next file."""
        if not self._running:
            return
        self._cancel.set()
        thread = self._thread
        if thread is not None and thread.isRunning():
            thread.requestInterruption()
        self.cancel_button.setEnabled(False)
        self._set_status(self._tr("Cancelling…"))

    def _on_progress(self, done: int, total: int) -> None:
        """Update the progress bar from the worker signal."""
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(done)

    def _on_file_done(self, name: str, ok: bool) -> None:
        """Report one finished file in the status label."""
        if ok:
            self._set_status(self._tr("Wrote {name}", name=name))
        else:
            self._set_status(self._tr("Failed: {name}", name=name))

    def _on_collect_error(self, message: str) -> None:
        """Show a collect_images OSError (unreadable folder) in the status label."""
        self._collect_error = message
        self._set_status(message)

    def _on_done(self, succeeded: int, failed: int) -> None:
        """Report the final counts, emit finished_batch and release the thread."""
        self._release_thread()
        self._running = False
        self.run_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        if self._cancel.is_set():
            self._set_status(self._tr("Cancelled."))
        elif self._collect_error:
            # A collection OSError is an error, unlike an empty folder: keep it visible.
            self._set_status(self._collect_error)
        else:
            self._set_status(
                self._tr("Done: {ok} written, {ko} failed.", ok=succeeded, ko=failed)
            )
        self.finished_batch.emit(succeeded, failed)

    def _release_thread(self) -> None:
        """Wait for the worker thread to end and drop the dialog references to it."""
        thread = self._thread
        worker = self._worker
        self._thread = None
        self._worker = None
        if thread is not None:
            if thread.isRunning():
                thread.quit()
                thread.wait(THREAD_STOP_MS)
            thread.deleteLater()
        if worker is not None:
            try:
                worker.deleteLater()
            except RuntimeError:
                pass

    def _stop_thread(self) -> None:
        """Cancel and wait for any running batch thread before closing or rejecting."""
        thread = self._thread
        worker = self._worker
        if worker is not None:
            # Disconnect first: a dialog already closing must not receive progress
            # or a parasite finished_batch from the dying worker.
            for signal in (worker.progress, worker.file_done, worker.collect_error, worker.done):
                try:
                    signal.disconnect()
                except (TypeError, RuntimeError):
                    pass
        if thread is not None and thread.isRunning():
            self._cancel.set()
            thread.requestInterruption()
            thread.quit()
            if not thread.wait(THREAD_STOP_MS):
                thread.wait()
        self._release_thread()
        self._running = False

    def reject(self) -> None:
        """Stop the batch thread before the dialog rejects."""
        self._stop_thread()
        super().reject()

    def closeEvent(self, event: object) -> None:  # noqa: N802 (Qt signature)
        """Stop the batch thread so dialog destruction never leaves it running."""
        self._stop_thread()
        super().closeEvent(event)


__all__ = ["BatchDialog", "collect_images", "default_jobs", "load_image", "plan_destinations"]
