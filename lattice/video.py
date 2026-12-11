"""Streaming video processing through ffmpeg (frame by frame, no full-video buffering).

This module decodes an input video into raw RGB24 frames via an ``ffmpeg`` reader
subprocess, renders each frame through the Lattice pipeline (or an injected
mode-specific callback such as Glitch), and pipes the rendered RGB24 bytes into an
``ffmpeg`` writer subprocess encoding to the target container with BT.709 colorimetry.

No Qt or mode-specific modules are imported here, so headless CLI runs stay light
and isolated.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO

import numpy as np

from lattice.pipeline import (
    PipelineSpec,
    prepare_image,
    render,
    render_with_palette,
    resolve_palette,
)
from lattice.types import RGB8, Image

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
EVEN_PAD = "pad=ceil(iw/2)*2:ceil(ih/2)*2"
BT709_SCALE = "scale=out_color_matrix=bt709:out_range=tv"
BT709_SETPARAMS = "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"
WRITER_VF = f"{EVEN_PAD},{BT709_SCALE},{BT709_SETPARAMS}"
DEFAULT_FPS = 24.0
PROBE_TIMEOUT_SECONDS = 30
STDERR_TAIL_BYTES = 16384

_MP4_CONTAINERS = frozenset({".mp4", ".m4v", ".mov"})
_MP4_COMPAT_AUDIO = frozenset({"aac", "mp3"})
_WEBM_COMPAT_AUDIO = frozenset({"opus", "vorbis"})
SUPPORTED_CONTAINERS = frozenset({".mp4", ".mov", ".m4v", ".mkv", ".webm"})

_STREAM_HEADER_RE = re.compile(r"Stream\s+#\d+:\d+")
_VIDEO_STREAM_RE = re.compile(r"Stream\s+#\d+:\d+[^:]*:\s*Video:\s*(.+)")
_AUDIO_STREAM_RE = re.compile(r"Stream\s+#\d+:\d+[^:]*:\s*Audio:\s*([A-Za-z0-9_+-]+)")
_SIZE_RE = re.compile(r",\s*([1-9]\d*)x([1-9]\d*)(?=[\s,\[]|$)")
_FPS_RE = re.compile(r",\s*(\d+(?:\.\d+)?)\s*fps\b")
_TBR_RE = re.compile(r",\s*(\d+(?:\.\d+)?)\s*tbr\b")
_ROTATION_MATRIX_RE = re.compile(r"displaymatrix:\s*rotation of\s*(-?\d+(?:\.\d+)?)\s*degrees")
_ROTATION_TAG_RE = re.compile(r"\brotate\s*:\s*(-?\d+(?:\.\d+)?)\b")


class VideoError(Exception):
    """A failure in video probing, decoding, rendering or encoding."""


class VideoInputError(VideoError):
    """A missing or unreadable input video file."""


class FfmpegNotFoundError(VideoError):
    """No ffmpeg executable could be found via imageio-ffmpeg or PATH."""


@dataclass(frozen=True)
class VideoInfo:
    """Probed properties of the input video stream."""

    width: int
    height: int
    fps: float
    has_audio: bool
    audio_codec: str | None = None
    fps_expr: str | None = None


@dataclass(frozen=True)
class VideoResult:
    """Summary of one completed streaming video render."""

    output: Path
    frames: int
    width: int
    height: int
    fps: float
    audio_copied: bool
    stable_palette: bool
    size: int


def resolve_ffmpeg() -> str | None:
    """Return the ffmpeg binary path via imageio-ffmpeg or PATH, or None."""
    try:
        import imageio_ffmpeg
    except ImportError:
        return shutil.which(FFMPEG)
    try:
        return str(imageio_ffmpeg.get_ffmpeg_exe())
    except (OSError, RuntimeError):
        return shutil.which(FFMPEG)


def resolve_ffprobe(ffmpeg_bin: str | None = None) -> str | None:
    """Return an ffprobe binary path if available, checking beside ffmpeg first."""
    if ffmpeg_bin:
        ffmpeg_path = Path(ffmpeg_bin)
        names = ("ffprobe.exe", "ffprobe") if os.name == "nt" else ("ffprobe",)
        for name in names:
            candidate = ffmpeg_path.with_name(name)
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return shutil.which(FFPROBE)


def _ffmpeg_file_arg(path: Path) -> str:
    """Format an absolute filesystem path with ``file:`` so ffmpeg never misparses it."""
    return f"file:{os.path.abspath(path)}"


def _parse_frame_rate(raw: str | None) -> float | None:
    """Parse an ffprobe rational or decimal frame rate string into a positive float."""
    if not raw or raw in ("0/0", "N/A"):
        return None
    if "/" in raw:
        num_s, den_s = raw.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
        except ValueError:
            return None
        if not (math.isfinite(num) and math.isfinite(den)) or den <= 0.0 or num <= 0.0:
            return None
        return num / den
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0.0 else None


def _stream_rotation(stream: dict) -> int:
    """Return display rotation in degrees from ffprobe stream metadata, or 0."""
    side_data = stream.get("side_data_list")
    if isinstance(side_data, list):
        for entry in side_data:
            if isinstance(entry, dict) and "rotation" in entry:
                try:
                    return int(round(float(entry["rotation"])))
                except (TypeError, ValueError):
                    pass
    tags = stream.get("tags")
    if isinstance(tags, dict) and "rotate" in tags:
        try:
            return int(round(float(tags["rotate"])))
        except (TypeError, ValueError):
            pass
    return 0


def _probe_with_ffprobe(source: Path, ffprobe_bin: str) -> VideoInfo | None:
    """Probe source using ffprobe JSON output, returning None on failure."""
    command = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-i",
        _ffmpeg_file_arg(source),
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return None
    streams = payload.get("streams")
    if not isinstance(streams, list):
        return None

    width = height = 0
    fps: float | None = None
    fps_expr: str | None = None
    has_audio = False
    audio_codec: str | None = None
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        kind = stream.get("codec_type")
        if kind == "video" and width == 0:
            try:
                width = int(stream.get("width") or 0)
                height = int(stream.get("height") or 0)
            except (TypeError, ValueError):
                width = height = 0
            if width > 0 and height > 0 and abs(_stream_rotation(stream)) % 180 == 90:
                width, height = height, width
            for key in ("avg_frame_rate", "r_frame_rate"):
                raw_rate = stream.get(key)
                parsed = _parse_frame_rate(raw_rate)
                if parsed is not None:
                    fps = parsed
                    fps_expr = str(raw_rate).strip()
                    break
        elif kind == "audio" and not has_audio:
            has_audio = True
            codec = stream.get("codec_name")
            audio_codec = str(codec).lower() if codec else None

    if width <= 0 or height <= 0:
        return None
    return VideoInfo(
        width=width,
        height=height,
        fps=fps if fps is not None else DEFAULT_FPS,
        has_audio=has_audio,
        audio_codec=audio_codec,
        fps_expr=fps_expr,
    )


def _parse_ffmpeg_stderr(stderr: str) -> VideoInfo | None:
    """Extract resolution, frame rate, rotation and audio info from ``ffmpeg -i`` stderr."""
    width = height = 0
    fps: float | None = None
    fps_expr: str | None = None
    has_audio = False
    audio_codec: str | None = None
    in_first_video = False
    rotation = 0

    for line in stderr.splitlines():
        if _STREAM_HEADER_RE.search(line):
            in_first_video = False
        if width == 0:
            video_match = _VIDEO_STREAM_RE.search(line)
            if video_match:
                in_first_video = True
                rest = video_match.group(1)
                size_match = _SIZE_RE.search(rest)
                if size_match:
                    width = int(size_match.group(1))
                    height = int(size_match.group(2))
                fps_match = _FPS_RE.search(rest) or _TBR_RE.search(rest)
                if fps_match:
                    raw_fps = fps_match.group(1)
                    parsed = _parse_frame_rate(raw_fps)
                    if parsed is not None:
                        fps = parsed
                        fps_expr = raw_fps
                continue
        elif in_first_video and rotation == 0:
            rot_match = _ROTATION_MATRIX_RE.search(line) or _ROTATION_TAG_RE.search(line)
            if rot_match:
                try:
                    rotation = int(round(float(rot_match.group(1))))
                except ValueError:
                    rotation = 0
        if not has_audio:
            audio_match = _AUDIO_STREAM_RE.search(line)
            if audio_match:
                has_audio = True
                audio_codec = audio_match.group(1).lower()

    if width <= 0 or height <= 0:
        return None
    if abs(rotation) % 180 == 90:
        width, height = height, width
    return VideoInfo(
        width=width,
        height=height,
        fps=fps if fps is not None else DEFAULT_FPS,
        has_audio=has_audio,
        audio_codec=audio_codec,
        fps_expr=fps_expr,
    )


def _probe_with_ffmpeg(source: Path, ffmpeg_bin: str) -> VideoInfo | None:
    """Fallback probe using ``ffmpeg -nostdin -hide_banner -i`` when ffprobe is absent."""
    command = [ffmpeg_bin, "-nostdin", "-hide_banner", "-i", _ffmpeg_file_arg(source)]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return _parse_ffmpeg_stderr(result.stderr)


def probe_video(
    source: str | Path,
    *,
    ffmpeg_bin: str | None = None,
    ffprobe_bin: str | None = None,
) -> VideoInfo:
    """Return resolution, fps and audio presence of source, using ffprobe or ffmpeg fallback."""
    source_path = Path(source)
    if not source_path.is_file():
        raise VideoInputError(f"input video not found: {source_path}")
    source_abs = source_path.resolve()

    binary = ffmpeg_bin or resolve_ffmpeg()
    probe_bin = ffprobe_bin if ffprobe_bin is not None else resolve_ffprobe(binary)
    if probe_bin:
        info = _probe_with_ffprobe(source_abs, probe_bin)
        if info is not None:
            return info

    if binary:
        info = _probe_with_ffmpeg(source_abs, binary)
        if info is not None:
            return info

    if binary is None and not probe_bin:
        raise FfmpegNotFoundError("no ffmpeg binary available")
    raise VideoError(f"cannot determine video stream info for {source_path}")


def _format_fps(fps: float) -> str:
    """Format a positive finite frame rate cleanly for ffmpeg CLI arguments."""
    text = f"{float(fps):.6f}".rstrip("0").rstrip(".")
    return text or "24"


def _validate_output_container(target: Path) -> str:
    """Validate target's file extension and return it lower-cased, or raise VideoError."""
    suffix = target.suffix.lower()
    if suffix not in SUPPORTED_CONTAINERS:
        allowed = ", ".join(sorted(SUPPORTED_CONTAINERS))
        raise VideoError(
            f"unsupported output video container {suffix or '<none>'!r}; expected one of: {allowed}"
        )
    return suffix


def _choose_video_codec(target: Path) -> str:
    """Choose the video encoder matching the target container."""
    suffix = _validate_output_container(target)
    if suffix == ".webm":
        return "libvpx-vp9"
    return "libx264"


def _choose_audio_codec(info: VideoInfo, target: Path) -> str:
    """Choose copy or container-compatible audio encoder depending on container and source codec."""
    suffix = _validate_output_container(target)
    if suffix == ".mkv":
        return "copy"
    if suffix == ".webm":
        if info.audio_codec in _WEBM_COMPAT_AUDIO:
            return "copy"
        return "libopus"
    if suffix in _MP4_CONTAINERS and info.audio_codec in _MP4_COMPAT_AUDIO:
        return "copy"
    return "aac"


def _build_reader_cmd(
    ffmpeg_bin: str,
    source: Path,
    *,
    fps_expr: str,
) -> list[str]:
    """Return the ffmpeg command that streams decoded raw RGB24 frames to stdout."""
    return [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        _ffmpeg_file_arg(source),
        "-map",
        "0:v:0",
        "-vf",
        f"fps={fps_expr}",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]


def _build_writer_cmd(
    ffmpeg_bin: str,
    source: Path,
    output: Path,
    width: int,
    height: int,
    fps_expr: str,
    *,
    include_audio: bool,
    truncate_audio: bool,
    video_codec: str,
    audio_codec: str,
) -> list[str]:
    """Return the ffmpeg command that encodes piped RGB24 frames with BT.709 metadata."""
    suffix = output.suffix.lower()
    command = [
        ffmpeg_bin,
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        fps_expr,
        "-i",
        "pipe:0",
    ]
    if include_audio:
        command.extend(
            [
                "-i",
                _ffmpeg_file_arg(source),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0?",
            ]
        )
    command.extend(
        [
            "-vf",
            WRITER_VF,
            "-c:v",
            video_codec,
        ]
    )
    if video_codec == "libvpx-vp9":
        command.extend(["-b:v", "0", "-crf", "30"])
    command.extend(
        [
            "-pix_fmt",
            "yuv420p",
            "-color_range",
            "tv",
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
        ]
    )
    if include_audio:
        command.extend(["-c:a", audio_codec])
        if truncate_audio:
            command.append("-shortest")
    else:
        command.append("-an")
    if suffix in _MP4_CONTAINERS:
        command.extend(["-movflags", "+faststart"])
    command.append(_ffmpeg_file_arg(output))
    return command


def _read_exact(stream, size: int) -> bytes:
    """Read up to size bytes from stream, looping over short reads until EOF."""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _close_stream(stream) -> None:
    """Close a file or subprocess pipe quietly, ignoring already-closed errors."""
    if stream is None:
        return
    try:
        stream.close()
    except OSError:
        pass


def _read_stderr_tail(handle: BinaryIO | None, max_bytes: int = STDERR_TAIL_BYTES) -> str:
    """Read the last max_bytes of a stderr temporary file as UTF-8 text."""
    if handle is None:
        return ""
    try:
        handle.flush()
        handle.seek(0, os.SEEK_END)
        length = handle.tell()
        handle.seek(max(0, length - max_bytes))
        raw = handle.read(max_bytes)
    except OSError:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace").strip()
    return str(raw).strip()


def _terminate_process(proc: subprocess.Popen[bytes] | None) -> None:
    """Terminate a subprocess cleanly, falling back to kill if it ignores SIGTERM."""
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass


def _finish_reader(
    proc: subprocess.Popen[bytes],
    stderr_file: BinaryIO | None,
    *,
    stopped_early: bool,
) -> str | None:
    """Finalize the reader process; return an error message on failure, else None."""
    _close_stream(proc.stdout)
    if stopped_early:
        _terminate_process(proc)
        return None
    rc = proc.wait()
    if rc != 0:
        err_text = _read_stderr_tail(stderr_file)
        return err_text or f"exit code {rc}"
    return None


def _partial_output_path(target: Path) -> Path:
    """Return a unique sibling path in target's directory preserving target's container suffix."""
    token = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
    return target.parent / f".{target.stem}.partial.{token}{target.suffix}"


def process_video(
    source: str | Path,
    output: str | Path,
    spec: PipelineSpec,
    *,
    fps: float | None = None,
    max_frames: int | None = None,
    reseed: int = 0,
    stable: bool = True,
    copy_audio: bool = True,
    render_frame_fn: Callable[[Image, PipelineSpec], RGB8] | None = None,
    ffmpeg_bin: str | None = None,
    ffprobe_bin: str | None = None,
) -> VideoResult:
    """Stream source frame by frame through ffmpeg and write the rendered video atomically."""
    source_path = Path(source)
    if not source_path.is_file():
        raise VideoInputError(f"input video not found: {source_path}")
    if fps is not None and (not math.isfinite(fps) or fps <= 0):
        raise ValueError(f"fps must be finite and > 0, got {fps}")
    if max_frames is not None and max_frames < 1:
        raise ValueError(f"max_frames must be >= 1, got {max_frames}")
    if reseed < 0:
        raise ValueError(f"reseed must be >= 0, got {reseed}")

    out_path = Path(output)
    source_abs = source_path.resolve()
    out_abs = out_path.resolve()
    if out_abs.is_dir():
        raise VideoError(f"output path is a directory: {out_path}")
    if source_abs == out_abs or (out_path.exists() and os.path.samefile(source_path, out_path)):
        raise VideoError(f"output path must differ from input video: {out_path}")

    video_codec = _choose_video_codec(out_abs)

    binary = ffmpeg_bin or resolve_ffmpeg()
    if binary is None:
        raise FfmpegNotFoundError(
            "no ffmpeg binary available (install imageio-ffmpeg or system ffmpeg)"
        )

    info = probe_video(source_abs, ffmpeg_bin=binary, ffprobe_bin=ffprobe_bin)
    if fps is not None:
        out_fps = float(fps)
        fps_expr = _format_fps(out_fps)
    else:
        out_fps = info.fps
        fps_expr = info.fps_expr or _format_fps(out_fps)

    include_audio = bool(copy_audio and info.has_audio)
    truncate_audio = max_frames is not None
    audio_codec = _choose_audio_codec(info, out_abs) if include_audio else ""
    can_stabilize = (
        render_frame_fn is None
        and stable
        and spec.palette is not None
        and spec.algorithm_id is not None
    )

    out_abs.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = _partial_output_path(out_abs)

    reader: subprocess.Popen[bytes] | None = None
    writer: subprocess.Popen[bytes] | None = None
    reader_stderr: BinaryIO | None = None
    writer_stderr: BinaryIO | None = None
    frames_written = 0
    out_w, out_h = info.width, info.height
    fixed_palette = None
    stopped_early = False
    writer_closed_early = False
    completed = False

    try:
        reader_stderr = tempfile.TemporaryFile()
        try:
            reader = subprocess.Popen(
                _build_reader_cmd(binary, source_abs, fps_expr=fps_expr),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=reader_stderr,
            )
        except OSError as exc:
            raise VideoError(f"cannot start ffmpeg decoder: {exc}") from None

        if reader.stdout is None:
            raise VideoError("ffmpeg decoder stdout pipe unavailable")

        frame_bytes = info.width * info.height * 3
        while max_frames is None or frames_written < max_frames:
            raw = _read_exact(reader.stdout, frame_bytes)
            if not raw:
                break
            if len(raw) < frame_bytes:
                raise VideoError(
                    f"truncated video frame at index {frames_written}: "
                    f"expected {frame_bytes} bytes, got {len(raw)}"
                )

            frame_u8 = np.frombuffer(raw, dtype=np.uint8).reshape((info.height, info.width, 3))
            frame_f32 = np.ascontiguousarray(frame_u8, dtype=np.float32) / np.float32(255.0)
            frame_spec = (
                replace(spec, seed=int(spec.seed) + reseed * frames_written)
                if reseed
                else spec
            )

            if render_frame_fn is not None:
                rgb8 = render_frame_fn(frame_f32, frame_spec)
            elif can_stabilize:
                if fixed_palette is None:
                    fixed_palette = resolve_palette(
                        frame_spec.palette,
                        prepare_image(frame_f32, frame_spec),
                    )
                rgb8 = render_with_palette(frame_f32, frame_spec, fixed_palette)
            else:
                rgb8 = render(frame_f32, frame_spec)

            out_arr = np.ascontiguousarray(rgb8, dtype=np.uint8)
            if writer is None:
                if out_arr.ndim != 3 or out_arr.shape[2] != 3:
                    raise VideoError(
                        f"expected rendered RGB frame (H, W, 3), got shape {out_arr.shape}"
                    )
                out_h, out_w = int(out_arr.shape[0]), int(out_arr.shape[1])
                if out_h <= 0 or out_w <= 0:
                    raise VideoError(f"invalid rendered frame shape {out_arr.shape}")
                writer_stderr = tempfile.TemporaryFile()
                try:
                    writer = subprocess.Popen(
                        _build_writer_cmd(
                            binary,
                            source_abs,
                            tmp_out,
                            out_w,
                            out_h,
                            fps_expr,
                            include_audio=include_audio,
                            truncate_audio=truncate_audio,
                            video_codec=video_codec,
                            audio_codec=audio_codec,
                        ),
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=writer_stderr,
                    )
                except OSError as exc:
                    raise VideoError(f"cannot start ffmpeg encoder: {exc}") from None
                if writer.stdin is None:
                    raise VideoError("ffmpeg encoder stdin pipe unavailable")
            elif out_arr.shape != (out_h, out_w, 3):
                raise VideoError(
                    f"rendered frame {frames_written} shape {out_arr.shape} "
                    f"does not match ({out_h}, {out_w}, 3)"
                )

            try:
                writer.stdin.write(out_arr.tobytes())
            except OSError as exc:
                _close_stream(writer.stdin)
                try:
                    writer_rc = writer.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    _terminate_process(writer)
                    err_msg = _read_stderr_tail(writer_stderr)
                    writer = None
                    detail = err_msg or str(exc)
                    raise VideoError(f"ffmpeg encoder failed: {detail}") from None
                if writer_rc == 0 and frames_written > 0:
                    writer = None
                    writer_closed_early = True
                    stopped_early = True
                    break
                err_msg = _read_stderr_tail(writer_stderr)
                writer = None
                detail = err_msg or str(exc)
                raise VideoError(f"ffmpeg encoder failed: {detail}") from None

            frames_written += 1

        if max_frames is not None and frames_written >= max_frames:
            stopped_early = True

        if frames_written == 0:
            reader_err = _finish_reader(reader, reader_stderr, stopped_early=False)
            reader = None
            detail = f": {reader_err}" if reader_err else ""
            raise VideoError(f"no video frames decoded from {source_path}{detail}")

        if writer_closed_early:
            writer_rc = 0
            writer_err = ""
        else:
            if writer is None:
                raise VideoError("ffmpeg encoder was never started")
            _close_stream(writer.stdin)
            writer_rc = writer.wait()
            writer_err = _read_stderr_tail(writer_stderr) if writer_rc != 0 else ""
            writer = None

        reader_err = _finish_reader(reader, reader_stderr, stopped_early=stopped_early)
        reader = None

        if writer_rc != 0:
            detail = writer_err or f"exit code {writer_rc}"
            raise VideoError(f"ffmpeg encoder failed: {detail}")
        if not stopped_early and reader_err is not None:
            raise VideoError(f"ffmpeg decoder failed: {reader_err}")

        if not tmp_out.is_file():
            raise VideoError(f"ffmpeg encoder exited 0 without creating {out_path}")
        os.replace(tmp_out, out_abs)
        completed = True
    finally:
        if reader is not None:
            _close_stream(reader.stdout)
            _terminate_process(reader)
        if writer is not None:
            _close_stream(writer.stdin)
            _terminate_process(writer)
        _close_stream(reader_stderr)
        _close_stream(writer_stderr)
        if not completed:
            tmp_out.unlink(missing_ok=True)

    size = out_abs.stat().st_size if out_abs.is_file() else 0
    return VideoResult(
        output=out_path,
        frames=frames_written,
        width=out_w,
        height=out_h,
        fps=out_fps,
        audio_copied=include_audio,
        stable_palette=can_stabilize,
        size=size,
    )


__all__ = [
    "BT709_SCALE",
    "DEFAULT_FPS",
    "EVEN_PAD",
    "FfmpegNotFoundError",
    "SUPPORTED_CONTAINERS",
    "WRITER_VF",
    "VideoError",
    "VideoInfo",
    "VideoInputError",
    "VideoResult",
    "probe_video",
    "process_video",
    "resolve_ffmpeg",
    "resolve_ffprobe",
]
