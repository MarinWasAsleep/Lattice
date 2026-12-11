"""Tests for the streaming ffmpeg `video` CLI verb across dither, glyph and glitch."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np
import pytest

import lattice.dither  # noqa: F401
import lattice.effects  # noqa: F401
from lattice import cli as root_cli
from lattice import color
from lattice import mask as lattice_mask
from lattice import video as video_mod
from lattice.modes.dither import cli as dither_cli
from lattice.modes.glitch import cli as glitch_cli
from lattice.modes.glyph import cli as glyph_cli
from lattice.pipeline import PaletteSpec, PipelineSpec, prepare_image, render, resolve_palette

ROOT = Path(__file__).resolve().parents[1]
DITHER_PRESET = ROOT / "presets" / "01_gameboy.json"
GLYPH_PRESET = ROOT / "lattice" / "modes" / "glyph" / "presets" / "01_ascii_gameboy.json"
GLITCH_PRESET = ROOT / "lattice" / "modes" / "glitch" / "presets" / "05_channel_rift.json"

needs_ffmpeg = pytest.mark.skipif(
    video_mod.resolve_ffmpeg() is None,
    reason="no ffmpeg binary is available",
)
needs_ffprobe = pytest.mark.skipif(
    video_mod.resolve_ffprobe(video_mod.resolve_ffmpeg()) is None,
    reason="no ffprobe binary is available",
)


class _ChunkedReaderStream:
    """In-memory stream that yields bytes in small chunks and tracks read offsets."""

    def __init__(self, payload: bytes, chunk_limit: int = 17) -> None:
        self._data = payload
        self._pos = 0
        self._chunk_limit = chunk_limit
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if self.closed or self._pos >= len(self._data):
            return b""
        if size < 0:
            size = len(self._data) - self._pos
        take = min(size, self._chunk_limit, len(self._data) - self._pos)
        chunk = self._data[self._pos : self._pos + take]
        self._pos += take
        return chunk

    def close(self) -> None:
        self.closed = True


class _TrackingWriterStream:
    """In-memory sink capturing every written frame and optionally injecting errors."""

    def __init__(
        self,
        *,
        on_write=None,
        fail_on_write: Exception | None = None,
        fail_after_writes: int = 0,
    ) -> None:
        self.chunks: list[bytes] = []
        self.closed = False
        self._on_write = on_write
        self._fail_on_write = fail_on_write
        self._fail_after_writes = fail_after_writes

    def write(self, data: bytes) -> int:
        if self.closed:
            raise OSError("write to closed pipe")
        if self._fail_on_write is not None and len(self.chunks) >= self._fail_after_writes:
            raise self._fail_on_write
        self.chunks.append(bytes(data))
        if self._on_write is not None:
            self._on_write(len(self.chunks))
        return len(data)

    def close(self) -> None:
        self.closed = True

    @property
    def data(self) -> bytes:
        return b"".join(self.chunks)


class _FakePopen:
    """Stand-in for subprocess.Popen supporting reader and writer pipe roles."""

    def __init__(
        self,
        cmd: list[str],
        *,
        stdout_payload: bytes = b"",
        returncode: int = 0,
        stderr_bytes: bytes = b"",
        stderr_file=None,
        stdin_arg=None,
        on_write=None,
        fail_on_write: Exception | None = None,
        fail_after_writes: int = 0,
        out_path: Path | None = None,
        create_output: bool = True,
    ) -> None:
        self.cmd = list(cmd)
        self.stdin_arg = stdin_arg
        self.returncode: int | None = None
        self._final_rc = returncode
        self.terminated = False
        self.killed = False
        self._out_path = out_path
        self._create_output = create_output
        self.stdout = _ChunkedReaderStream(stdout_payload)
        self.stdin = _TrackingWriterStream(
            on_write=on_write,
            fail_on_write=fail_on_write,
            fail_after_writes=fail_after_writes,
        )
        self.stderr = stderr_file
        if stderr_file is not None and stderr_bytes:
            stderr_file.write(stderr_bytes)
            stderr_file.flush()

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = self._final_rc
        if self._create_output and self._out_path is not None and self.stdin.chunks:
            self._out_path.write_bytes(b"fake-mp4:" + self.stdin.data[:16])
        return self.returncode


def _strip_file_prefix(arg: str) -> Path:
    """Strip the ``file:`` protocol prefix used in ffmpeg arguments."""
    return Path(arg[5:] if arg.startswith("file:") else arg)


def _solid_frames_bytes(
    colors: list[tuple[int, int, int]], width: int, height: int
) -> bytes:
    """Build raw RGB24 bytes for solid-colour frames."""
    parts = []
    for r, g, b in colors:
        arr = np.empty((height, width, 3), dtype=np.uint8)
        arr[:, :, 0] = r
        arr[:, :, 1] = g
        arr[:, :, 2] = b
        parts.append(arr.tobytes())
    return b"".join(parts)


def _install_mock_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
    *,
    info: video_mod.VideoInfo,
    raw_frames: bytes,
    reader_rc: int = 0,
    reader_stderr: bytes = b"",
    writer_rc: int = 0,
    writer_stderr: bytes = b"",
    on_write=None,
    fail_on_write: Exception | None = None,
    fail_after_writes: int = 0,
    create_output: bool = True,
) -> dict[str, object]:
    """Patch ffmpeg resolution, probing and Popen in lattice.video and return recorded state."""
    state: dict[str, object] = {
        "commands": [],
        "popen_kwargs": [],
        "reader": None,
        "writer": None,
    }
    monkeypatch.setattr(video_mod, "resolve_ffmpeg", lambda: "/fake/ffmpeg")
    monkeypatch.setattr(video_mod, "probe_video", lambda *a, **kw: info)

    def fake_popen(cmd, **kwargs):
        state["commands"].append(list(cmd))
        state["popen_kwargs"].append(dict(kwargs))
        if kwargs.get("stdout") == subprocess.PIPE:
            proc = _FakePopen(
                cmd,
                stdout_payload=raw_frames,
                returncode=reader_rc,
                stderr_bytes=reader_stderr,
                stderr_file=kwargs.get("stderr"),
                stdin_arg=kwargs.get("stdin"),
            )
            state["reader"] = proc
            return proc
        out_path = _strip_file_prefix(cmd[-1])
        proc = _FakePopen(
            cmd,
            stdout_payload=b"",
            returncode=writer_rc,
            stderr_bytes=writer_stderr,
            stderr_file=kwargs.get("stderr"),
            stdin_arg=kwargs.get("stdin"),
            on_write=on_write,
            fail_on_write=fail_on_write,
            fail_after_writes=fail_after_writes,
            out_path=out_path,
            create_output=create_output,
        )
        state["writer"] = proc
        return proc

    monkeypatch.setattr(video_mod.subprocess, "Popen", fake_popen)
    return state


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("30000/1001", pytest.approx(30000 / 1001)),
        ("24/1", 24.0),
        ("29.97", pytest.approx(29.97)),
        ("0/0", None),
        ("N/A", None),
        ("", None),
        (None, None),
        ("nan", None),
        ("inf", None),
        ("-10/1", None),
        ("10/0", None),
        ("bad", None),
    ],
)
def test_parse_frame_rate_cases(raw: str | None, expected: object) -> None:
    """Rational and decimal frame rates parse cleanly; malformed or non-positive return None."""
    assert video_mod._parse_frame_rate(raw) == expected


@pytest.mark.parametrize(
    ("side_data", "tags", "expected_size"),
    [
        ([{"rotation": -90}], {}, (24, 32)),
        ([{"rotation": 90}], {}, (24, 32)),
        ([{"rotation": 270}], {}, (24, 32)),
        ([{"rotation": 180}], {}, (32, 24)),
        ([], {"rotate": "90"}, (24, 32)),
        ([], {}, (32, 24)),
    ],
)
def test_probe_with_ffprobe_json_and_rotation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    side_data: list[dict],
    tags: dict,
    expected_size: tuple[int, int],
) -> None:
    """ffprobe JSON parsing preserves exact rational fps and swaps W/H on 90/270 rotation."""
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"placeholder")
    recorded: dict[str, object] = {}

    payload = {
        "streams": [
            {
                "codec_type": "video",
                "width": 32,
                "height": 24,
                "avg_frame_rate": "30000/1001",
                "r_frame_rate": "30/1",
                "side_data_list": side_data,
                "tags": tags,
            },
            {
                "codec_type": "audio",
                "codec_name": "aac",
            },
        ]
    }

    def fake_run(cmd, **kwargs):
        recorded["cmd"] = list(cmd)
        recorded["kwargs"] = dict(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(video_mod.subprocess, "run", fake_run)
    info = video_mod._probe_with_ffprobe(clip, "/fake/ffprobe")
    assert info is not None
    assert (info.width, info.height) == expected_size
    assert info.fps == pytest.approx(30000 / 1001)
    assert info.fps_expr == "30000/1001"
    assert info.has_audio is True
    assert info.audio_codec == "aac"
    assert "-i" in recorded["cmd"]
    assert recorded["cmd"][recorded["cmd"].index("-i") + 1].startswith("file:")
    assert recorded["kwargs"]["stdin"] == subprocess.DEVNULL
    assert recorded["kwargs"]["encoding"] == "utf-8"
    assert recorded["kwargs"]["errors"] == "replace"
    assert recorded["kwargs"]["timeout"] == video_mod.PROBE_TIMEOUT_SECONDS


def test_parse_ffmpeg_stderr_with_audio() -> None:
    """Fallback stderr parser handles ffmpeg v9 hex ids, resolution, fps and audio codec."""
    sample = (
        "Input #0, mov,mp4, from 'clip.mp4':\n"
        "  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), "
        "yuv420p(progressive), 32x24 [SAR 1:1 DAR 4:3], 22 kb/s, 29.97 fps, 29.97 tbr\n"
        "  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), "
        "44100 Hz, mono, fltp, 71 kb/s (default)\n"
    )
    info = video_mod._parse_ffmpeg_stderr(sample)
    assert info == video_mod.VideoInfo(
        width=32,
        height=24,
        fps=pytest.approx(29.97),
        has_audio=True,
        audio_codec="aac",
        fps_expr="29.97",
    )


def test_parse_ffmpeg_stderr_silent_odd_dimensions() -> None:
    """Fallback stderr parser extracts odd dimensions and tbr when fps is absent."""
    sample = "  Stream #0:0: Video: h264, yuv420p, 31x23, 25 tbr, 12800 tbn\n"
    info = video_mod._parse_ffmpeg_stderr(sample)
    assert info == video_mod.VideoInfo(
        width=31,
        height=23,
        fps=25.0,
        has_audio=False,
        audio_codec=None,
        fps_expr="25",
    )


def test_parse_ffmpeg_stderr_rotation_swaps_dimensions() -> None:
    """Fallback stderr parser swaps width and height on 90-degree displaymatrix rotation."""
    sample = (
        "  Stream #0:0: Video: h264, yuv420p, 1920x1080, 30 fps\n"
        "    Side data:\n"
        "      displaymatrix: rotation of -90.00 degrees\n"
    )
    info = video_mod._parse_ffmpeg_stderr(sample)
    assert info is not None
    assert (info.width, info.height) == (1080, 1920)


def test_probe_video_falls_back_to_ffmpeg_when_ffprobe_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """probe_video parses ``ffmpeg -nostdin -hide_banner -i`` when ffprobe is absent."""
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"placeholder")
    monkeypatch.setattr(video_mod, "resolve_ffprobe", lambda _bin=None: None)

    stderr = (
        "  Stream #0:0: Video: h264, yuv420p, 48x36, 12 fps, 12 tbr\n"
        "  Stream #0:1: Audio: opus, 48000 Hz, stereo\n"
    )

    def fake_run(cmd, **kwargs):
        assert cmd[0] == "/fake/ffmpeg"
        assert "-nostdin" in cmd
        assert cmd[-1].startswith("file:")
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["timeout"] == video_mod.PROBE_TIMEOUT_SECONDS
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=stderr)

    monkeypatch.setattr(video_mod.subprocess, "run", fake_run)
    info = video_mod.probe_video(clip, ffmpeg_bin="/fake/ffmpeg")
    assert info == video_mod.VideoInfo(
        width=48,
        height=36,
        fps=12.0,
        has_audio=True,
        audio_codec="opus",
        fps_expr="12",
    )


@pytest.mark.parametrize(
    ("suffix", "audio_codec", "expected_v", "expected_a"),
    [
        (".mp4", "aac", "libx264", "copy"),
        (".mp4", "mp3", "libx264", "copy"),
        (".mp4", "opus", "libx264", "aac"),
        (".mov", "pcm_s16le", "libx264", "aac"),
        (".m4v", "aac", "libx264", "copy"),
        (".mkv", "opus", "libx264", "copy"),
        (".mkv", "pcm_s16le", "libx264", "copy"),
        (".webm", "opus", "libvpx-vp9", "copy"),
        (".webm", "vorbis", "libvpx-vp9", "copy"),
        (".webm", "aac", "libvpx-vp9", "libopus"),
    ],
)
def test_choose_codecs_by_container(
    suffix: str, audio_codec: str, expected_v: str, expected_a: str
) -> None:
    """Video and audio codec selection matches container compatibility rules."""
    info = video_mod.VideoInfo(
        width=32, height=24, fps=24.0, has_audio=True, audio_codec=audio_codec
    )
    target = Path(f"out{suffix}")
    assert video_mod._choose_video_codec(target) == expected_v
    assert video_mod._choose_audio_codec(info, target) == expected_a


@pytest.mark.parametrize("bad_name", ["out.avi", "out.gif", "out"])
def test_unsupported_output_container_rejected_before_decoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    """Unsupported container extensions raise VideoError before launching any subprocess."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    called = False

    def fail_popen(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("Popen should not be called for unsupported container")

    monkeypatch.setattr(video_mod.subprocess, "Popen", fail_popen)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    with pytest.raises(video_mod.VideoError, match="unsupported output video container"):
        video_mod.process_video(src, tmp_path / bad_name, spec)
    assert not called


def test_output_same_as_input_raises_without_touching_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Writing --out to the same file as --in is rejected without modifying the source."""
    src = tmp_path / "clip.mp4"
    original = b"precious-original-video-bytes"
    src.write_bytes(original)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    with pytest.raises(video_mod.VideoError, match="must differ"):
        video_mod.process_video(src, src, spec)
    assert src.read_bytes() == original

    code = root_cli.main(
        ["dither", "video", "--preset", str(DITHER_PRESET), "--in", str(src), "--out", str(src)]
    )
    assert code == dither_cli.EXIT_RENDER
    assert "differ" in capsys.readouterr().err.lower()
    assert src.read_bytes() == original


@pytest.mark.skipif(
    os.name == "nt",
    reason="the fake ffmpeg is a script run through its shebang: Windows cannot execve it",
)
def test_stderr_flood_1mib_does_not_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ffmpeg binary flooding 1 MiB to stderr never deadlocks the streaming pipes."""
    w, h = 8, 6
    frame_bytes = w * h * 3
    fake_ffmpeg = tmp_path / "fake_ffmpeg.py"
    fake_ffmpeg.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "# Flood stderr with 1 MiB before doing any frame I/O.\n"
        "sys.stderr.buffer.write(b'W' * (1024 * 1024))\n"
        "sys.stderr.buffer.flush()\n"
        "if 'pipe:1' in args:\n"
        f"    sys.stdout.buffer.write(b'\\x80' * ({frame_bytes} * 2))\n"
        "    sys.stdout.buffer.flush()\n"
        "    sys.exit(0)\n"
        "data = sys.stdin.buffer.read()\n"
        "out_arg = args[-1]\n"
        "out_path = out_arg[5:] if out_arg.startswith('file:') else out_arg\n"
        "with open(out_path, 'wb') as handle:\n"
        "    handle.write(b'MP4:' + str(len(data)).encode('ascii'))\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_ffmpeg.chmod(fake_ffmpeg.stat().st_mode | stat.S_IXUSR)

    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "out.mp4"
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)
    monkeypatch.setattr(video_mod, "probe_video", lambda *a, **kw: info)

    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    outcome: dict[str, object] = {}

    def worker() -> None:
        try:
            outcome["result"] = video_mod.process_video(
                src, out, spec, ffmpeg_bin=str(fake_ffmpeg)
            )
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=15)
    assert not thread.is_alive(), "process_video deadlocked while draining 1 MiB stderr"
    if "error" in outcome:
        raise outcome["error"]  # type: ignore[misc]
    result = outcome["result"]
    assert isinstance(result, video_mod.VideoResult)
    assert result.frames == 2
    assert out.read_bytes() == f"MP4:{frame_bytes * 2}".encode("ascii")


def test_truncated_frame_raises_video_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partial trailing frame from the decoder raises VideoError instead of silent break."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "out.mp4"
    w, h = 8, 6
    frame_size = w * h * 3
    raw = _solid_frames_bytes([(100, 100, 100)], w, h) + b"\x00" * (frame_size // 2)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)
    _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    with pytest.raises(video_mod.VideoError, match="truncated video frame"):
        video_mod.process_video(src, out, spec)
    assert not out.exists()


def test_streaming_processes_frame_by_frame_bt709_faststart_and_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Frames stream one at a time with BT.709 colorimetry, faststart, exact fps and audio."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "out.mp4"
    w, h = 8, 6
    frame_size = w * h * 3
    raw = _solid_frames_bytes([(255, 0, 0), (0, 255, 0), (0, 0, 255)], w, h)
    info = video_mod.VideoInfo(
        width=w,
        height=h,
        fps=30000 / 1001,
        has_audio=True,
        audio_codec="aac",
        fps_expr="30000/1001",
    )

    reader_positions_at_write: list[int] = []
    state: dict[str, object] = {}

    def on_write(written_count: int) -> None:
        reader = state["reader"]
        assert reader is not None
        assert reader.stdout is not None
        reader_positions_at_write.append(reader.stdout._pos)

    state = _install_mock_ffmpeg(
        monkeypatch, info=info, raw_frames=raw, on_write=on_write
    )

    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    result = video_mod.process_video(src, out, spec)

    assert result.frames == 3
    assert result.width == w
    assert result.height == h
    assert result.fps == pytest.approx(30000 / 1001)
    assert result.audio_copied is True
    assert result.stable_palette is True
    assert out.is_file()
    # Each frame must be written before the next frame is read (true streaming).
    assert reader_positions_at_write == [frame_size, frame_size * 2, frame_size * 3]

    reader_cmd, writer_cmd = state["commands"]
    reader_kwargs, writer_kwargs = state["popen_kwargs"]
    assert "-nostdin" in reader_cmd
    assert reader_kwargs["stdin"] == subprocess.DEVNULL
    assert reader_kwargs["stderr"] != subprocess.PIPE
    assert writer_kwargs["stdout"] == subprocess.DEVNULL
    assert writer_kwargs["stderr"] != subprocess.PIPE
    assert reader_cmd[reader_cmd.index("-map") + 1] == "0:v:0"
    assert reader_cmd[reader_cmd.index("-vf") + 1] == "fps=30000/1001"
    assert "-pix_fmt" in reader_cmd and "rgb24" in reader_cmd and "pipe:1" in reader_cmd

    assert "-nostdin" in writer_cmd
    assert writer_cmd[writer_cmd.index("-s") + 1] == f"{w}x{h}"
    assert writer_cmd[writer_cmd.index("-r") + 1] == "30000/1001"
    assert writer_cmd[writer_cmd.index("-vf") + 1] == video_mod.WRITER_VF
    assert writer_cmd[writer_cmd.index("-color_range") + 1] == "tv"
    assert writer_cmd[writer_cmd.index("-colorspace") + 1] == "bt709"
    assert writer_cmd[writer_cmd.index("-color_primaries") + 1] == "bt709"
    assert writer_cmd[writer_cmd.index("-color_trc") + 1] == "bt709"
    assert writer_cmd[writer_cmd.index("-movflags") + 1] == "+faststart"
    assert "-map" in writer_cmd and "0:v:0" in writer_cmd and "1:a:0?" in writer_cmd
    assert writer_cmd[writer_cmd.index("-c:a") + 1] == "copy"
    # Without max_frames, -shortest must NOT be passed (shorter audio must not truncate video).
    assert "-shortest" not in writer_cmd


def test_max_frames_passes_shortest_with_audio_and_webm_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``max_frames`` enables ``-shortest`` for audio; ``.webm`` configures VP9 CRF and Opus."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    w, h = 8, 6
    raw = _solid_frames_bytes([(120, 120, 120), (140, 140, 140)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=True, audio_codec="aac")
    state = _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )

    video_mod.process_video(src, tmp_path / "out.webm", spec, max_frames=1)
    writer_cmd = state["commands"][1]
    assert "-shortest" in writer_cmd
    assert writer_cmd[writer_cmd.index("-c:v") + 1] == "libvpx-vp9"
    assert writer_cmd[writer_cmd.index("-b:v") + 1] == "0"
    assert writer_cmd[writer_cmd.index("-crf") + 1] == "30"
    assert writer_cmd[writer_cmd.index("-c:a") + 1] == "libopus"
    assert "-movflags" not in writer_cmd


def test_output_directory_rejected_before_decoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passing an existing directory as output raises VideoError before launching ffmpeg."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out_dir = tmp_path / "existing_dir.mp4"
    out_dir.mkdir()
    monkeypatch.setattr(
        video_mod.subprocess,
        "Popen",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Popen should not run")),
    )
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    with pytest.raises(video_mod.VideoError, match="directory"):
        video_mod.process_video(src, out_dir, spec)


def test_writer_zero_exit_without_output_file_raises_video_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Encoder exiting 0 without producing the partial output file raises VideoError."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "out.mp4"
    w, h = 8, 6
    raw = _solid_frames_bytes([(100, 100, 100)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)
    _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw, create_output=False)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    with pytest.raises(video_mod.VideoError, match="without creating"):
        video_mod.process_video(src, out, spec)
    assert not out.exists()


def test_fps_override_adds_reader_fps_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Specifying ``fps`` adds ``-vf fps=<fps>`` on the reader and matching ``-r`` on writer."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    w, h = 8, 6
    raw = _solid_frames_bytes([(120, 120, 120)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=30.0, has_audio=True, audio_codec="aac")
    state = _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )

    video_mod.process_video(src, tmp_path / "out.mp4", spec, fps=15.0)
    reader_cmd, writer_cmd = state["commands"]
    assert reader_cmd[reader_cmd.index("-vf") + 1] == "fps=15"
    assert writer_cmd[writer_cmd.index("-r") + 1] == "15"


def test_leading_dash_filename_uses_file_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paths starting with ``-`` are passed with ``file:`` so ffmpeg never treats them as flags."""
    src = tmp_path / "-clip.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "-out.mp4"
    w, h = 8, 6
    raw = _solid_frames_bytes([(90, 90, 90)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=True, audio_codec="aac")
    state = _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )

    video_mod.process_video(src, out, spec)
    reader_cmd, writer_cmd = state["commands"]
    assert reader_cmd[reader_cmd.index("-i") + 1] == f"file:{src.resolve()}"
    assert writer_cmd[-1].startswith("file:")
    assert out.is_file()


def test_no_audio_and_silent_source_omit_audio_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``copy_audio=False`` or a silent input maps no audio and passes ``-an``."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    w, h = 8, 6
    raw = _solid_frames_bytes([(100, 100, 100), (200, 200, 200)], w, h)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )

    state = _install_mock_ffmpeg(
        monkeypatch,
        info=video_mod.VideoInfo(width=w, height=h, fps=12.0, has_audio=True, audio_codec="aac"),
        raw_frames=raw,
    )
    res_no_audio = video_mod.process_video(src, tmp_path / "no_audio.mp4", spec, copy_audio=False)
    assert res_no_audio.audio_copied is False
    writer_cmd = state["commands"][1]
    assert "-an" in writer_cmd
    assert "1:a:0?" not in writer_cmd

    state_silent = _install_mock_ffmpeg(
        monkeypatch,
        info=video_mod.VideoInfo(width=w, height=h, fps=12.0, has_audio=False, audio_codec=None),
        raw_frames=raw,
    )
    res_silent = video_mod.process_video(src, tmp_path / "silent.mp4", spec, copy_audio=True)
    assert res_silent.audio_copied is False
    assert "-an" in state_silent["commands"][1]
    assert "1:a:0?" not in state_silent["commands"][1]


def test_stable_palette_resolved_once_vs_unstable_and_bit_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Frame 0 matches ``render()`` bit-for-bit; frame 1 stays inside frame 0's palette."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    w, h = 12, 8
    f0 = np.zeros((h, w, 3), dtype=np.uint8)
    f0[:, : w // 2] = (240, 20, 20)
    f0[:, w // 2 :] = (240, 220, 20)
    f1 = np.zeros((h, w, 3), dtype=np.uint8)
    f1[:, : w // 2] = (20, 40, 240)
    f1[:, w // 2 :] = (20, 220, 240)
    raw = f0.tobytes() + f1.tobytes()

    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="extracted", extract_k=2, extract_method="median_cut"),
    )
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)

    f0_float = np.ascontiguousarray(f0, dtype=np.float32) / np.float32(255.0)
    expected_f0 = render(f0_float, spec)
    expected_palette_u8 = {
        tuple(int(c) for c in row)
        for row in color.to_rgb8(resolve_palette(spec.palette, prepare_image(f0_float, spec)))
    }

    resolve_calls = 0
    orig_resolve = video_mod.resolve_palette

    def counting_resolve(*args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return orig_resolve(*args, **kwargs)

    monkeypatch.setattr(video_mod, "resolve_palette", counting_resolve)
    state_stable = _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)
    res_stable = video_mod.process_video(src, tmp_path / "stable.mp4", spec, stable=True)
    assert res_stable.stable_palette is True
    assert resolve_calls == 1

    stable_frame0 = np.frombuffer(
        state_stable["writer"].stdin.chunks[0], dtype=np.uint8
    ).reshape((h, w, 3))
    stable_frame1 = np.frombuffer(
        state_stable["writer"].stdin.chunks[1], dtype=np.uint8
    ).reshape((h, w, 3))
    assert np.array_equal(stable_frame0, expected_f0)
    frame1_colors = {tuple(int(c) for c in px) for px in stable_frame1.reshape(-1, 3)}
    assert frame1_colors.issubset(expected_palette_u8)

    render_calls = 0
    orig_render = video_mod.render

    def counting_render(*args, **kwargs):
        nonlocal render_calls
        render_calls += 1
        return orig_render(*args, **kwargs)

    monkeypatch.setattr(video_mod, "render", counting_render)
    state_unstable = _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)
    res_unstable = video_mod.process_video(src, tmp_path / "unstable.mp4", spec, stable=False)
    assert res_unstable.stable_palette is False
    assert render_calls == 2
    unstable_frame1 = state_unstable["writer"].stdin.chunks[1]
    assert state_stable["writer"].stdin.chunks[1] != unstable_frame1


@pytest.mark.parametrize(("total_frames", "max_frames"), [(6, 2), (3, 3)])
def test_max_frames_stops_early_and_exact_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, total_frames: int, max_frames: int
) -> None:
    """``max_frames`` handles both early truncation and exact frame count cleanly."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    w, h = 8, 6
    raw = _solid_frames_bytes([(i * 30, i * 30, i * 30) for i in range(total_frames)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=24.0, has_audio=False)
    state = _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )

    result = video_mod.process_video(src, tmp_path / "cut.mp4", spec, max_frames=max_frames)
    assert result.frames == max_frames
    assert len(state["writer"].stdin.chunks) == max_frames
    assert state["reader"].terminated is True


def test_reseed_advances_seed_by_step_times_frame_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``reseed`` increments ``spec.seed`` by ``reseed * frame_index`` on each frame."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    w, h = 8, 6
    raw = _solid_frames_bytes([(128, 128, 128)] * 4, w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)
    _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)

    seen_seeds: list[int] = []

    def fake_render(frame, frame_spec):
        seen_seeds.append(frame_spec.seed)
        return np.zeros((h, w, 3), dtype=np.uint8)

    spec = PipelineSpec(algorithm_id=None, palette=None, seed=10)
    result = video_mod.process_video(
        src, tmp_path / "out.mp4", spec, reseed=7, render_frame_fn=fake_render
    )
    assert result.frames == 4
    assert seen_seeds == [10, 17, 24, 31]


def test_odd_dimensions_pass_even_pad_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Odd source dimensions are preserved on rawvideo input and padded for yuv420p."""
    src = tmp_path / "odd.mp4"
    src.write_bytes(b"dummy")
    w, h = 31, 23
    raw = _solid_frames_bytes([(50, 120, 200), (200, 120, 50)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=15.0, has_audio=False)
    state = _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )

    result = video_mod.process_video(src, tmp_path / "odd_out.mp4", spec)
    assert result.frames == 2
    assert (result.width, result.height) == (31, 23)
    writer_cmd = state["commands"][1]
    assert writer_cmd[writer_cmd.index("-s") + 1] == "31x23"
    assert writer_cmd[writer_cmd.index("-vf") + 1] == video_mod.WRITER_VF
    assert len(state["writer"].stdin.chunks[0]) == 31 * 23 * 3


def test_shape_drift_on_subsequent_frame_raises_video_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A renderer returning a different shape on frame 1 raises VideoError and cleans up."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "out.mp4"
    w, h = 8, 6
    raw = _solid_frames_bytes([(10, 20, 30), (40, 50, 60)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)
    state = _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)
    calls = 0

    def drifting_render(frame, _spec):
        nonlocal calls
        calls += 1
        if calls == 1:
            return np.zeros((h, w, 3), dtype=np.uint8)
        return np.zeros((h + 2, w, 3), dtype=np.uint8)

    spec = PipelineSpec(algorithm_id=None, palette=None)
    with pytest.raises(video_mod.VideoError, match="does not match"):
        video_mod.process_video(src, out, spec, render_frame_fn=drifting_render)
    assert not out.exists()
    assert state["reader"].terminated is True
    assert state["writer"].terminated is True


def test_reader_failure_preserves_existing_output_and_cleans_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decoder non-zero exit raises VideoError without overwriting an existing output file."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "out.mp4"
    out.write_bytes(b"previous-good-output")
    w, h = 8, 6
    raw = _solid_frames_bytes([(100, 100, 100)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)
    _install_mock_ffmpeg(
        monkeypatch,
        info=info,
        raw_frames=raw,
        reader_rc=1,
        reader_stderr=b"corrupt stream header",
    )
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    with pytest.raises(video_mod.VideoError, match="corrupt stream header"):
        video_mod.process_video(src, out, spec)
    assert out.read_bytes() == b"previous-good-output"
    assert not list(tmp_path.glob("*.partial.*"))


def test_writer_failure_raises_video_error_and_cleans_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Encoder non-zero exit raises VideoError, cleans partial temp file and keeps old output."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "out.mp4"
    out.write_bytes(b"keep-me")
    w, h = 8, 6
    raw = _solid_frames_bytes([(100, 100, 100)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)
    _install_mock_ffmpeg(
        monkeypatch,
        info=info,
        raw_frames=raw,
        writer_rc=1,
        writer_stderr=b"x264 encoder boom",
    )
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    with pytest.raises(video_mod.VideoError, match="x264 encoder boom"):
        video_mod.process_video(src, out, spec)
    assert out.read_bytes() == b"keep-me"
    assert not list(tmp_path.glob("*.partial.*"))


def test_broken_pipe_on_writer_raises_video_error_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BrokenPipeError with non-zero encoder exit reports stderr and cleans up."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "out.mp4"
    w, h = 8, 6
    raw = _solid_frames_bytes([(100, 100, 100)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)
    state = _install_mock_ffmpeg(
        monkeypatch,
        info=info,
        raw_frames=raw,
        writer_rc=1,
        writer_stderr=b"muxer rejected codec",
        fail_on_write=BrokenPipeError("broken pipe"),
    )
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    with pytest.raises(video_mod.VideoError, match="muxer rejected codec"):
        video_mod.process_video(src, out, spec)
    assert not out.exists()
    assert state["reader"].terminated is True


def test_broken_pipe_with_zero_exit_after_frame_finishes_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the encoder exits cleanly with rc=0 after accepting frames, BrokenPipe finishes ok."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "out.mp4"
    w, h = 8, 6
    raw = _solid_frames_bytes([(100, 100, 100), (150, 150, 150)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)
    _install_mock_ffmpeg(
        monkeypatch,
        info=info,
        raw_frames=raw,
        writer_rc=0,
        fail_on_write=BrokenPipeError("closed early"),
        fail_after_writes=1,
    )
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    result = video_mod.process_video(src, out, spec)
    assert result.frames == 1
    assert out.is_file()


def test_render_exception_terminates_both_subprocesses_and_cleans_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception in render_frame_fn terminates both ffmpeg processes and leaves no output."""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "out.mp4"
    w, h = 8, 6
    raw = _solid_frames_bytes([(10, 10, 10), (20, 20, 20)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)
    state = _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)
    calls = 0

    def exploding_render(frame, _spec):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("boom on frame 1")
        return np.zeros((h, w, 3), dtype=np.uint8)

    spec = PipelineSpec(algorithm_id=None, palette=None)
    with pytest.raises(RuntimeError, match="boom on frame 1"):
        video_mod.process_video(src, out, spec, render_frame_fn=exploding_render)
    assert state["reader"].terminated is True
    assert state["writer"].terminated is True
    assert not out.exists()
    assert not list(tmp_path.glob("*.partial.*"))


@pytest.mark.parametrize(
    ("mode", "preset", "expected_code"),
    [
        ("dither", DITHER_PRESET, dither_cli.EXIT_RENDER),
        ("glyph", GLYPH_PRESET, glyph_cli.EXIT_RENDER),
        ("glitch", GLITCH_PRESET, glitch_cli.EXIT_RENDER),
    ],
)
def test_missing_ffmpeg_reports_clear_error_all_modes(
    mode: str,
    preset: Path,
    expected_code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When ffmpeg is unavailable, every mode exits non-zero without a traceback."""
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / f"{mode}.mp4"
    monkeypatch.setattr(video_mod, "resolve_ffmpeg", lambda: None)

    code = root_cli.main(
        [mode, "video", "--preset", str(preset), "--in", str(src), "--out", str(out), "--json"]
    )
    captured = capsys.readouterr()
    assert code == expected_code
    assert "Traceback" not in captured.err
    assert "ffmpeg" in captured.err.lower()
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["errors"]
    assert not out.exists()


@pytest.mark.parametrize(
    ("mode", "preset", "expected_code"),
    [
        ("dither", DITHER_PRESET, dither_cli.EXIT_INPUT),
        ("glyph", GLYPH_PRESET, glyph_cli.EXIT_RENDER),
        ("glitch", GLITCH_PRESET, glitch_cli.EXIT_RENDER),
    ],
)
def test_missing_input_video_exits_nonzero_all_modes(
    mode: str,
    preset: Path,
    expected_code: int,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A missing input video exits non-zero with a clean message on every mode."""
    out = tmp_path / f"{mode}.mp4"
    code = root_cli.main(
        [
            mode,
            "video",
            "--preset",
            str(preset),
            "--in",
            str(tmp_path / "does_not_exist.mp4"),
            "--out",
            str(out),
        ]
    )
    captured = capsys.readouterr()
    assert code == expected_code
    assert "Traceback" not in captured.err
    assert "not found" in captured.err.lower()
    assert not out.exists()


@pytest.mark.parametrize(
    ("mode", "preset"),
    [
        ("dither", DITHER_PRESET),
        ("glyph", GLYPH_PRESET),
        ("glitch", GLITCH_PRESET),
    ],
)
@pytest.mark.parametrize(
    "bad_args",
    [
        ["--fps", "0"],
        ["--fps", "nan"],
        ["--fps", "inf"],
        ["--max-frames", "0"],
        ["--reseed", "-1"],
    ],
)
def test_invalid_video_options_exit_usage_all_modes(
    mode: str,
    preset: Path,
    bad_args: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Out-of-range or non-finite numeric flags exit with code 1 on all 3 modes."""
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"dummy")
    code = root_cli.main(
        [
            mode,
            "video",
            "--preset",
            str(preset),
            "--in",
            str(src),
            "--out",
            str(tmp_path / "out.mp4"),
            *bad_args,
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "Traceback" not in captured.err


def test_glitch_video_cli_respects_preset_masks_and_reseed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Glitch video CLI honours embedded preset masks and steps seeds with --reseed."""
    w, h = 16, 12
    plane = np.zeros((h, w), dtype=np.float32)
    plane[:, w // 2 :] = 1.0
    mask_ref = lattice_mask.MaskRef.from_mask(plane, "right_half")

    preset_path = tmp_path / "masked_glitch.json"
    preset_path.write_text(
        json.dumps(
            {
                "version": 3,
                "app": "glitch",
                "seed": 42,
                "pipeline": {"algorithm": None, "palette": None, "pixel_size": 1},
                "palette": None,
                "masks": {"right_half": mask_ref.to_dict()},
                "effects": [
                    {
                        "name": "noise",
                        "stage": "post",
                        "enabled": True,
                        "mask": "right_half",
                        "params": {"amount": 0.4, "monochrome": False},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    src = tmp_path / "in.mp4"
    src.write_bytes(b"dummy")
    out = tmp_path / "out.mp4"
    raw = _solid_frames_bytes([(128, 128, 128), (128, 128, 128)], w, h)
    info = video_mod.VideoInfo(width=w, height=h, fps=10.0, has_audio=False)
    state = _install_mock_ffmpeg(monkeypatch, info=info, raw_frames=raw)

    code = root_cli.main(
        [
            "glitch",
            "video",
            "--preset",
            str(preset_path),
            "--in",
            str(src),
            "--out",
            str(out),
            "--reseed",
            "5",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["frames"] == 2

    frame0 = np.frombuffer(state["writer"].stdin.chunks[0], dtype=np.uint8).reshape((h, w, 3))
    frame1 = np.frombuffer(state["writer"].stdin.chunks[1], dtype=np.uint8).reshape((h, w, 3))
    assert np.all(frame0[:, : w // 2] == 128)
    assert np.all(frame1[:, : w // 2] == 128)
    assert not np.all(frame0[:, w // 2 :] == 128)
    assert not np.array_equal(frame0[:, w // 2 :], frame1[:, w // 2 :])


def test_video_module_and_clis_do_not_import_qt() -> None:
    """AST and runtime import checks confirm zero PySide6/lattice.ui imports in video & CLIs."""
    tree = ast.parse(Path(video_mod.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    for name in imported:
        assert not name.startswith("PySide6")
        assert not name.startswith("lattice.ui")
        assert not name.startswith("lattice.modes")

    script = (
        "import sys\n"
        "import lattice.cli, lattice.video\n"
        "import lattice.modes.dither.cli, lattice.modes.glyph.cli, lattice.modes.glitch.cli\n"
        "assert 'PySide6' not in sys.modules\n"
        "assert not [m for m in sys.modules if m.startswith(('PySide6', 'lattice.ui'))]\n"
    )
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def _make_synthetic_mp4(
    target: Path,
    *,
    width: int = 32,
    height: int = 24,
    fps: int = 10,
    duration: float = 0.4,
    with_audio: bool = True,
) -> Path:
    """Generate a tiny synthetic MP4 test clip using ffmpeg's lavfi source."""
    binary = video_mod.resolve_ffmpeg()
    assert binary is not None
    cmd = [
        binary,
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=size={width}x{height}:rate={fps}:duration={duration}",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"])
    cmd.extend(["-vf", video_mod.EVEN_PAD, "-c:v", "libx264", "-pix_fmt", "yuv420p"])
    if with_audio:
        cmd.extend(["-c:a", "aac"])
    cmd.append(f"file:{target}")
    result = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return target


@needs_ffmpeg
@pytest.mark.parametrize(
    ("mode", "preset"),
    [
        ("dither", DITHER_PRESET),
        ("glyph", GLYPH_PRESET),
        ("glitch", GLITCH_PRESET),
    ],
)
def test_e2e_video_cli_all_three_modes(
    mode: str,
    preset: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """End-to-end real ffmpeg transcode works on dither, glyph and glitch with audio."""
    src = _make_synthetic_mp4(tmp_path / "src.mp4", width=32, height=24, fps=10, duration=0.4)
    out = tmp_path / f"out_{mode}.mp4"

    code = root_cli.main(
        [
            mode,
            "video",
            "--preset",
            str(preset),
            "--in",
            str(src),
            "--out",
            str(out),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert out.is_file() and out.stat().st_size > 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["frames"] == 4
    assert payload["audio"] is True

    probed = video_mod.probe_video(out)
    assert (probed.width, probed.height) == (32, 24)
    assert probed.has_audio is True


@needs_ffmpeg
def test_e2e_video_cli_no_audio_max_frames_fps_unstable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """End-to-end check of --no-audio, --max-frames, --fps override and --unstable."""
    src = _make_synthetic_mp4(tmp_path / "src.mp4", width=32, height=24, fps=10, duration=0.4)
    out = tmp_path / "cut.mp4"

    code = root_cli.main(
        [
            "dither",
            "video",
            "--preset",
            str(DITHER_PRESET),
            "--in",
            str(src),
            "--out",
            str(out),
            "--no-audio",
            "--max-frames",
            "2",
            "--fps",
            "15",
            "--unstable",
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["frames"] == 2
    assert payload["audio"] is False
    assert payload["stable_palette"] is False
    assert payload["fps"] == pytest.approx(15.0)

    probed = video_mod.probe_video(out)
    assert (probed.width, probed.height) == (32, 24)
    assert probed.has_audio is False
    assert probed.fps == pytest.approx(15.0)


@needs_ffmpeg
@needs_ffprobe
def test_e2e_bt709_tags_and_short_audio_not_truncated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real ffmpeg output carries BT.709 tags and keeps all frames when audio is shorter."""
    binary = video_mod.resolve_ffmpeg()
    ffprobe_bin = video_mod.resolve_ffprobe(binary)
    assert binary is not None and ffprobe_bin is not None

    src = tmp_path / "short_audio.mp4"
    gen = subprocess.run(
        [
            binary,
            "-nostdin",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=32x24:rate=10:duration=0.5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            f"file:{src}",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert gen.returncode == 0, gen.stderr

    out = tmp_path / "rendered.mp4"
    code = root_cli.main(
        [
            "dither",
            "video",
            "--preset",
            str(DITHER_PRESET),
            "--in",
            str(src),
            "--out",
            str(out),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["frames"] == 5
    assert payload["audio"] is True

    probe = subprocess.run(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-i",
            f"file:{out}",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    streams = json.loads(probe.stdout)["streams"]
    video_stream = next(s for s in streams if s.get("codec_type") == "video")
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    assert video_stream.get("color_space") == "bt709"
    assert video_stream.get("color_primaries") == "bt709"
    assert video_stream.get("color_transfer") == "bt709"
    assert video_stream.get("color_range") == "tv"
    assert int(video_stream.get("nb_frames", "0")) == 5
    assert len(audio_streams) == 1
