"""Installation smoke test of Lattice: console script, window, and image loading.

Everything runs under Qt's ``offscreen`` platform, so no screen is needed. The window counts as
open when its "window shown" log line appears; image loading is checked by building each mode's
window and handing it a deterministic PNG. One line per check, JSON on demand, and exit code 1
with one named line per failure.

Nothing about the layout is restated here: the tool asks ``pyproject.toml`` how Lattice is
entered (the manifest is the single place that declares it) and ``lattice.window`` which window
a mode owns. The copy it used to keep went stale for three releases -- it still launched
``lattice_dither`` / ``lattice_glyph`` / ``lattice_glitch`` long after the unification deleted
those packages -- and a smoke test that names module paths itself can only fail that way.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

APPS: tuple[str, ...] = ("dither", "glyph", "glitch")
GUI_TIMEOUT = 10.0

# Log fragment the window writes once it is up. Not the whole line: the application prefixes it
# with its version, and the tool wants the event, not the wording of one release.
SHOWN = "window shown"

# The two tables of pyproject.toml that declare the entry points, and one display-free verb per
# mode: Dither's command line has no `presets` verb, the other two do.
CONSOLE_TABLE = "scripts"
GUI_TABLE = "gui-scripts"
CLI_VERBS: dict[str, tuple[str, ...]] = {
    "dither": ("--help",),
    "glyph": ("presets", "list"),
    "glitch": ("presets", "list"),
}


def _python() -> str:
    """Return the interpreter running this tool."""
    return sys.executable


def _run(argv: list[str], timeout: float = 20.0) -> tuple[int, str]:
    """Run argv and return (exit code, combined output)."""
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (124, str(exc))
    return (done.returncode, (done.stdout or "") + (done.stderr or ""))


def _declared(group: str) -> dict[str, str]:
    """Return one entry-point table of ``pyproject.toml``, as script name -> module.

    ``"lattice": "lattice.cli:main"`` becomes ``{"lattice": "lattice.cli"}``: the module is what
    ``python -m`` runs, which works whether the distribution is installed or run from the tree.
    """
    manifest = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    targets: dict[str, str] = manifest["project"][group]
    return {name: target.split(":", 1)[0].strip() for name, target in targets.items()}


def _entry_point(group: str) -> str:
    """Return the module of the single entry point `group` declares.

    Lattice ships one console script and one window script, so "the" entry point is exact. A
    manifest that declares several is a failure the report names, not a choice the tool makes.
    """
    modules = _declared(group)
    if len(modules) != 1:
        raise LookupError(f"pyproject.toml declares {len(modules)} {group}: {sorted(modules)}")
    return next(iter(modules.values()))


def _all_failed(detail: str) -> dict[str, Any]:
    """Report every app as failed with one detail, for a check that could not even start."""
    return {app: {"ok": False, "detail": detail} for app in APPS}


def check_cli(python: str) -> dict[str, Any]:
    """Run the declared console script once per mode, with a display-free verb."""
    try:
        module = _entry_point(CONSOLE_TABLE)
    except (OSError, KeyError, LookupError, ValueError) as exc:
        return _all_failed(f"{type(exc).__name__}: {exc}")
    results: dict[str, Any] = {}
    for app in APPS:
        argv = [python, "-m", module, app, *CLI_VERBS[app]]
        code, output = _run(argv)
        results[app] = {
            "ok": code == 0,
            "command": " ".join(argv[1:]),
            "exit": code,
            "detail": output.strip().splitlines()[:1],
        }
    return results


def _await_marker(proc: subprocess.Popen[str], marker: str, timeout: float) -> list[str]:
    """Collect the output of proc until `marker` appears, it stops, or timeout; then stop it.

    The process is always terminated, and killed if it lingers: a smoke test must not leave a
    window running behind it.
    """
    lines: list[str] = []
    pipe = proc.stdout
    if pipe is not None:
        def read() -> None:
            for line in pipe:
                lines.append(line.rstrip())

        threading.Thread(target=read, daemon=True).start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and proc.poll() is None:
        if any(marker in line for line in lines):
            break
        time.sleep(0.05)
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    return lines


def check_gui(python: str) -> dict[str, Any]:
    """Open Lattice offscreen and report, per mode, that its window came up.

    Since the unification the three modes are three tabs of one application, whose window builds
    every mode window before it shows itself: one launch is what proves each mode's GUI, and it
    starts the very window a user starts. A mode that cannot build takes the application down,
    so every row here fails and the image check below names the mode at fault.
    """
    try:
        module = _entry_point(GUI_TABLE)
    except (OSError, KeyError, LookupError, ValueError) as exc:
        return _all_failed(f"{type(exc).__name__}: {exc}")
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONUNBUFFERED="1")
    try:
        proc = subprocess.Popen(
            [python, "-m", module],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, env=env,
        )
    except OSError as exc:
        return _all_failed(str(exc))
    lines = _await_marker(proc, SHOWN, GUI_TIMEOUT)
    shown = any(SHOWN in line for line in lines)
    crashed = any("Traceback" in line for line in lines)
    detail = lines[-1] if lines else "no output"
    return {
        app: {"ok": shown and not crashed, "marker": SHOWN, "detail": detail} for app in APPS
    }


def _image_check_one(app: str, path: Path) -> dict[str, Any]:
    """Build one mode's window, hand it path, and report whether the window adopted it.

    ``lattice.window.build_mode_window`` is what the application itself uses to open a mode, so
    the tool never needs to know where a mode keeps its window class.
    """
    try:
        from lattice.window import build_mode_window

        window = build_mode_window(app)
        opener = getattr(window, "open_path", None)
        if opener is None:
            # Dither's window routes file loading through its command controller.
            window.commands.open_path(str(path))
            adopted = getattr(window, "source", None) is not None
        else:
            adopted = bool(opener(path)) and getattr(window, "source", None) is not None
        window.close()
        return {"ok": adopted, "detail": "image adopted as window source"}
    except Exception as exc:  # noqa: BLE001 - verification tool reports, never crashes
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def image_check() -> dict[str, Any]:
    """Load a deterministic PNG into all three mode windows inside one offscreen Qt app."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PIL import Image
    from PySide6.QtWidgets import QApplication

    app_qt = QApplication.instance() or QApplication([])
    assert app_qt is not None
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "smoke.png"
        Image.new("RGB", (24, 16), (120, 60, 30)).save(path)
        for app in APPS:
            results[app] = _image_check_one(app, path)
    return results


def main(argv: list[str] | None = None) -> int:
    """Run the smoke checks, print the report, and exit 1 naming every failing item."""
    parser = argparse.ArgumentParser(prog="smoke_install.py")
    parser.add_argument("--image-check", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help="print only JSON")
    parser.add_argument("--python", default=None, help="interpreter to test (default: this one)")
    args = parser.parse_args(argv)

    if args.image_check:
        print(json.dumps(image_check(), ensure_ascii=False))
        return 0

    python = args.python or _python()
    report = {
        "python": python,
        "cli": check_cli(python),
        "gui": check_gui(python),
        "image": {},
    }
    code, output = _run([python, str(Path(__file__).resolve()), "--image-check"], timeout=60)
    lines = output.strip().splitlines()
    if code == 0 and lines:
        try:
            report["image"] = json.loads(lines[-1])
        except ValueError:
            report["image"] = _all_failed("image check produced no JSON")
    else:
        # One child check feeds three rows: if it never got as far as its JSON, every row says
        # why, instead of three bare FAILs.
        report["image"] = _all_failed(lines[-1] if lines else f"image check exited {code}")

    failures = [
        f"{section}:{app}"
        for section in ("cli", "gui", "image")
        for app in APPS
        if not report[section].get(app, {}).get("ok", False)
    ]
    report["ok"] = not failures
    report["failures"] = failures
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for section in ("cli", "gui", "image"):
            for app in APPS:
                item = report[section].get(app, {})
                status = "OK" if item.get("ok") else "FAIL"
                print(f"{section:6} {app:7} {status}  {item.get('detail', '')}")
        for failure in failures:
            print(f"SMOKE FAILED: {failure}", file=sys.stderr)
        print("SMOKE OK" if report["ok"] else f"SMOKE FAILED ({len(failures)})")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
