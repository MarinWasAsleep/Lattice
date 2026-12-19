"""Tests for the native MCP stdio server (``lattice mcp``, Lot P0.2).

Two layers are covered: the JSON-RPC 2.0 protocol itself (``handle_message`` and a
full ``run_stdio`` session, plus a real subprocess), and the nine headless tools
through ``call_tool``. The server must never import PySide6 or ``lattice.ui``, so
one test scans its source the same way ``test_core_packaging`` does.
"""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image as PILImage

import lattice
from lattice import cli
from lattice.mcp_server import ToolError, call_tool, handle_message, run_stdio

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tests" / "data" / "baseline" / "source.png"
PRESET = ROOT / "presets" / "01_gameboy.json"

EXPECTED_TOOLS = {
    "list_looks",
    "list_algorithms",
    "list_effects",
    "list_renderers",
    "describe_params",
    "validate_preset",
    "render",
    "compare_looks",
    "export_print",
}


@pytest.fixture(autouse=True)
def _isolated_user_looks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the user looks tier empty and deterministic whatever the host config holds."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


def _image(path: Path, size: tuple[int, int] = (48, 36)) -> Path:
    """Write a small test image and return its path."""
    with PILImage.open(SOURCE) as handle:
        handle.convert("RGB").resize(size, PILImage.LANCZOS).save(path)
    return path


def _request(msg_id: int, method: str, params: dict | None = None) -> dict:
    """Build one JSON-RPC 2.0 request."""
    msg: dict = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def _tool_payload(response: dict) -> tuple[dict, bool]:
    """Return (payload, isError) of a tools/call result response."""
    result = response["result"]
    assert result["content"][0]["type"] == "text"
    return json.loads(result["content"][0]["text"]), result["isError"]


# ---------------------------------------------------------------------------
# Headless guarantee: no PySide6, no lattice.ui in the server or the dispatcher


@pytest.mark.parametrize(
    "module_path",
    (ROOT / "lattice" / "mcp_server.py", ROOT / "lattice" / "cli.py"),
)
def test_server_sources_never_import_qt_or_ui(module_path: Path) -> None:
    """The MCP server and the CLI dispatcher stay importable without the [ui] extra."""
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        for name in names:
            assert not name.startswith("PySide6"), f"{module_path.name} imports {name!r}"
            assert not name.startswith("lattice.ui"), f"{module_path.name} imports {name!r}"


def test_server_imports_without_pyside6_blocked() -> None:
    """Importing the server module never pulls PySide6 into sys.modules."""
    code = (
        "import importlib.abc\n"
        "import sys\n"
        "class Blocker(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] == 'PySide6':\n"
        "            raise ImportError('blocked: ' + name)\n"
        "        return None\n"
        "sys.meta_path.insert(0, Blocker())\n"
        "import lattice.mcp_server\n"
        "import lattice.cli\n"
        "assert not any(m.split('.')[0] == 'PySide6' for m in sys.modules)\n"
        "print('headless ok')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, timeout=120
    )
    assert proc.returncode == 0, proc.stderr
    assert "headless ok" in proc.stdout


# ---------------------------------------------------------------------------
# Protocol: handle_message


def test_initialize_reports_protocol_capabilities_and_server_info() -> None:
    """initialize answers protocolVersion 2024-11-05, tools capability and serverInfo."""
    response = handle_message(_request(1, "initialize", {"protocolVersion": "2024-11-05"}))
    assert response["jsonrpc"] == "2.0"
    assert response["id"] == 1
    result = response["result"]
    assert result["protocolVersion"] == "2024-11-05"
    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"] == {"name": "lattice", "version": lattice.__version__}


def test_notifications_initialized_gets_no_response() -> None:
    """A notification (no id) is never answered."""
    assert handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert handle_message({"jsonrpc": "2.0", "method": "notifications/cancelled",
                           "params": {"requestId": 1}}) is None


def test_ping_answers_empty_object() -> None:
    assert handle_message(_request(7, "ping")) == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_unknown_method_is_method_not_found() -> None:
    response = handle_message(_request(2, "resources/list"))
    assert response["id"] == 2
    assert response["error"]["code"] == -32601
    assert "resources/list" in response["error"]["message"]


def test_malformed_messages_are_invalid_requests() -> None:
    """A non-object message, a wrong jsonrpc tag and a missing method are all -32600."""
    for msg in (["not", "an", "object"], {"jsonrpc": "1.0", "id": 1, "method": "ping"},
                {"jsonrpc": "2.0", "id": 1}):
        response = handle_message(msg)  # type: ignore[arg-type]
        assert response["error"]["code"] == -32600
        assert response["id"] in (None, 1)


def test_tools_list_returns_the_nine_tools_with_schemas() -> None:
    """tools/list returns exactly the nine tools, each with a clean JSON Schema."""
    response = handle_message(_request(3, "tools/list"))
    tools = response["result"]["tools"]
    assert {tool["name"] for tool in tools} == EXPECTED_TOOLS
    assert len(tools) == 9
    for tool in tools:
        assert tool["description"]
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert isinstance(schema["properties"], dict)


def test_tools_call_wraps_the_payload_as_text_content() -> None:
    """tools/call returns {content: [{type: text, text: json}], isError: false}."""
    response = handle_message(_request(4, "tools/call", {
        "name": "list_renderers", "arguments": {},
    }))
    payload, is_error = _tool_payload(response)
    assert is_error is False
    assert payload["count"] >= 1
    assert any(r["name"] == "pixel" for r in payload["renderers"])


def test_tools_call_without_arguments_defaults_to_empty() -> None:
    response = handle_message(_request(5, "tools/call", {"name": "list_effects"}))
    payload, is_error = _tool_payload(response)
    assert is_error is False
    assert payload["count"] >= 1


def test_tools_call_unknown_tool_is_invalid_params() -> None:
    response = handle_message(_request(6, "tools/call", {"name": "nope", "arguments": {}}))
    assert response["error"]["code"] == -32602
    assert "unknown tool" in response["error"]["message"]


def test_tools_call_bad_params_are_invalid_params() -> None:
    """Missing name, non-object params and non-object arguments are all -32602."""
    for params in (None, {}, {"name": 3}, {"name": "ping", "arguments": [1]}):
        response = handle_message(_request(8, "tools/call", params))
        assert response["error"]["code"] == -32602


def test_tools_call_failure_is_is_error_not_a_crash(tmp_path: Path) -> None:
    """A tool error comes back as isError true with a clean message; the server lives on."""
    response = handle_message(_request(9, "tools/call", {
        "name": "render",
        "arguments": {"input_path": str(tmp_path / "nope.png"),
                      "output_path": str(tmp_path / "out.png"),
                      "preset_path": str(PRESET)},
    }))
    payload, is_error = _tool_payload(response)
    assert is_error is True
    assert "input not found" in payload["error"]
    # The server still answers afterwards.
    assert handle_message(_request(10, "ping"))["result"] == {}


def test_handle_message_never_raises() -> None:
    """Even a pathological message gets an error response, not an exception."""
    response = handle_message({"jsonrpc": "2.0", "id": {"weird": object()}, "method": "ping"})
    assert response["id"] == {"weird": response["id"]["weird"]}
    assert "result" in response


# ---------------------------------------------------------------------------
# Protocol: run_stdio line by line, including parse errors and clean EOF


def test_run_stdio_full_session() -> None:
    """A full stdio session: initialize, notification, ping, tools, errors, then EOF."""
    lines = [
        json.dumps(_request(1, "initialize")),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps(_request(2, "ping")),
        json.dumps(_request(3, "tools/list")),
        json.dumps(_request(4, "tools/call", {"name": "list_algorithms",
                                               "arguments": {"family": "ordered"}})),
        json.dumps(_request(5, "tools/call", {"name": "bogus"})),
        json.dumps(_request(6, "unknown/method")),
        "{not json at all",
        "",
        json.dumps(_request(7, "tools/call", {"name": "list_effects", "arguments": {}})),
    ]
    stdin = io.StringIO("\n".join(lines) + "\n")
    stdout = io.StringIO()
    run_stdio(stdin, stdout)
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    # The notification produced no response: 8 requests, 1 parse error, 8 answers.
    assert len(responses) == 8
    by_id = {response["id"]: response for response in responses if response["id"] is not None}
    assert by_id[1]["result"]["protocolVersion"] == "2024-11-05"
    assert by_id[2]["result"] == {}
    assert len(by_id[3]["result"]["tools"]) == 9
    payload, is_error = _tool_payload(by_id[4])
    assert is_error is False
    assert all(a["family"] == "ordered" for a in payload["algorithms"])
    assert by_id[5]["error"]["code"] == -32602
    assert by_id[6]["error"]["code"] == -32601
    parse_errors = [r for r in responses if r["id"] is None]
    assert len(parse_errors) == 1
    assert parse_errors[0]["error"]["code"] == -32700
    payload, is_error = _tool_payload(by_id[7])
    assert is_error is False and payload["count"] >= 1


def test_run_stdio_writes_only_json_lines_on_stdout() -> None:
    """Every stdout line of a session parses as JSON: logs never leak onto stdout."""
    lines = [json.dumps(_request(i, "ping")) for i in range(5)]
    stdin = io.StringIO("\n".join(lines))
    stdout = io.StringIO()
    run_stdio(stdin, stdout)
    output_lines = stdout.getvalue().splitlines()
    assert len(output_lines) == 5
    for line in output_lines:
        assert json.loads(line)["result"] == {}


def test_run_stdio_eof_is_clean() -> None:
    """An empty stdin ends the loop without any output and without an error."""
    stdout = io.StringIO()
    run_stdio(io.StringIO(""), stdout)
    assert stdout.getvalue() == ""


def test_subprocess_stdio_server_speaks_json_rpc() -> None:
    """``python -m lattice.mcp_server`` answers a real stdio session and exits 0 on EOF."""
    lines = [
        json.dumps(_request(1, "initialize")),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps(_request(2, "ping")),
        json.dumps(_request(3, "tools/list")),
        "garbage{",
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "lattice.mcp_server"],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    responses = [json.loads(line) for line in proc.stdout.splitlines()]
    assert len(responses) == 4  # the notification got no answer
    assert responses[0]["result"]["serverInfo"]["name"] == "lattice"
    assert responses[1]["result"] == {}
    assert len(responses[2]["result"]["tools"]) == 9
    assert responses[3]["error"]["code"] == -32700


# ---------------------------------------------------------------------------
# CLI dispatch


def test_cli_dispatches_mcp_help_and_keeps_modes(capsys) -> None:
    """'lattice mcp --help' prints the server usage and exits 0; MODES is untouched."""
    assert cli.MODES == ("dither", "glyph", "glitch")
    assert cli.main(["mcp", "--help"]) == 0
    assert "usage: lattice mcp" in capsys.readouterr().out
    assert cli.main(["mcp", "--bogus"]) == 1
    assert cli.main(["not-a-mode"]) == 1


def test_cli_top_level_usage_mentions_mcp(capsys) -> None:
    assert cli.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "mcp" in out
    assert "dither" in out and "glyph" in out and "glitch" in out


def test_subprocess_lattice_mcp_help() -> None:
    """``python -m lattice mcp --help`` routes through the top-level CLI."""
    proc = subprocess.run(
        [sys.executable, "-m", "lattice", "mcp", "--help"],
        capture_output=True, text=True, cwd=ROOT, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "usage: lattice mcp" in proc.stdout


# ---------------------------------------------------------------------------
# Tools: catalogue, registry, params, validation


def test_list_looks_reads_the_curated_catalogue() -> None:
    """list_looks loads presets/looks/index.json without any UI import."""
    result = call_tool("list_looks", {})
    assert result["count"] >= 42
    assert set(result["families"]) >= {"arcade", "print", "terminal", "tape", "broken"}
    pocket = next(look for look in result["looks"] if look["id"] == "pocket_green")
    assert pocket["name"] == "Pocket Green"
    assert pocket["family"] == "arcade"
    assert pocket["mode"] == "dither"
    assert pocket["readonly"] is True
    assert Path(pocket["path"]).as_posix().endswith("presets/01_gameboy.json")
    assert pocket["swatches"]


def test_list_looks_filters_by_family_and_query() -> None:
    arcade = call_tool("list_looks", {"family": "arcade"})
    assert arcade["count"] >= 1
    assert all(look["family"] == "arcade" for look in arcade["looks"])
    all_count = call_tool("list_looks", {})["count"]
    assert call_tool("list_looks", {"family": "all"})["count"] == all_count
    queried = call_tool("list_looks", {"query": "gameboy"})
    assert any(look["id"] == "pocket_green" for look in queried["looks"])
    assert call_tool("list_looks", {"query": "no-such-look-xyz"})["count"] == 0


def test_list_looks_rejects_non_string_arguments() -> None:
    with pytest.raises(ToolError):
        call_tool("list_looks", {"family": 3})


def test_list_algorithms_and_effects() -> None:
    algorithms = call_tool("list_algorithms", {})
    assert algorithms["count"] >= 10
    by_id = {a["id"]: a for a in algorithms["algorithms"]}
    assert by_id["floyd_steinberg"]["family"] == "error_diffusion"
    assert isinstance(by_id["floyd_steinberg"]["param_ids"], list)
    ordered = call_tool("list_algorithms", {"family": "ordered"})
    assert ordered["count"] >= 1
    assert all(a["family"] == "ordered" for a in ordered["algorithms"])
    effects = call_tool("list_effects", {})
    assert effects["count"] >= 1
    assert all({"id", "label", "param_ids"} <= set(e) for e in effects["effects"])


def test_list_renderers_exposes_default_options() -> None:
    from lattice.renderers.options import defaults_for

    result = call_tool("list_renderers", {})
    by_name = {r["name"]: r for r in result["renderers"]}
    assert "pixel" in by_name
    for name, entry in by_name.items():
        assert entry["options"] == defaults_for(name)


def test_describe_params_returns_full_param_specs() -> None:
    result = call_tool("describe_params", {"kind": "algorithm", "id": "floyd_steinberg"})
    assert result["kind"] == "algorithm"
    assert result["params"]
    for param in result["params"]:
        assert set(param) == {"id", "label", "kind", "default", "min", "max", "step",
                              "choices", "unit"}
    effect = call_tool("describe_params", {"kind": "effect", "id": "glow"})
    assert effect["kind"] == "effect"
    with pytest.raises(ToolError):
        call_tool("describe_params", {"kind": "renderer", "id": "pixel"})
    with pytest.raises(ToolError):
        call_tool("describe_params", {"kind": "algorithm", "id": "nope"})


def test_validate_preset_ok() -> None:
    result = call_tool("validate_preset", {"preset_json": PRESET.read_text()})
    assert result["ok"] is True
    assert result["errors"] == []
    summary = result["summary"]
    assert summary["algorithm"] == "floyd_steinberg"
    assert summary["renderer"] == "pixel"
    assert summary["palette"]["source"] == "builtin"


def test_validate_preset_accepts_a_dict() -> None:
    payload = json.loads(PRESET.read_text())
    result = call_tool("validate_preset", {"preset_json": payload})
    assert result["ok"] is True


def test_validate_preset_reports_errors() -> None:
    broken = json.loads(PRESET.read_text())
    broken["algorithm_id"] = "no_such_algorithm"
    broken["post_effects"] = [{"effect_id": "no_such_effect", "params": {}, "enabled": True}]
    broken["renderer"] = "no_such_renderer"
    result = call_tool("validate_preset", {"preset_json": json.dumps(broken)})
    assert result["ok"] is False
    joined = " ".join(result["errors"])
    assert "no_such_algorithm" in joined
    assert "no_such_effect" in joined
    assert "no_such_renderer" in joined


def test_validate_preset_invalid_json_is_not_ok() -> None:
    result = call_tool("validate_preset", {"preset_json": "{nope"})
    assert result["ok"] is False
    assert result["errors"]
    with pytest.raises(ToolError):
        call_tool("validate_preset", {"preset_json": 42})


# ---------------------------------------------------------------------------
# Tools: render, compare_looks, export_print


def test_render_png_with_preset_path(tmp_path: Path) -> None:
    out = tmp_path / "out.png"
    result = call_tool("render", {
        "input_path": str(_image(tmp_path / "in.png")),
        "output_path": str(out),
        "preset_path": str(PRESET),
    })
    assert result == {
        "output_path": str(out),
        "width": 48,
        "height": 36,
        "channels": 3,
        "format": "png",
        "bytes": out.stat().st_size,
    }
    assert out.is_file() and out.stat().st_size > 0


def test_render_with_look_id_and_overrides_and_webp(tmp_path: Path) -> None:
    out = tmp_path / "out"
    result = call_tool("render", {
        "input_path": str(_image(tmp_path / "in.png")),
        "output_path": str(out),
        "look_id": "pocket_green",
        "format": "webp",
        "overrides": {"pixel_size": 4, "seed": 3, "brightness": 0.1},
    })
    assert result["format"] == "webp"
    assert result["output_path"].endswith(".webp")
    assert Path(result["output_path"]).is_file()
    with PILImage.open(result["output_path"]) as handle:
        assert handle.format == "WEBP"
        assert handle.size == (48, 36)


def test_render_with_preset_json_and_palette_override(tmp_path: Path) -> None:
    payload = json.loads(PRESET.read_text())
    result = call_tool("render", {
        "input_path": str(_image(tmp_path / "in.png")),
        "output_path": str(tmp_path / "out.png"),
        "preset_json": json.dumps(payload),
        "overrides": {"palette": ["#000000", "#ff0000", "#ffffff"]},
    })
    assert result["format"] == "png"
    assert Path(result["output_path"]).is_file()


def test_render_svg_txt_ansi_html(tmp_path: Path) -> None:
    src = _image(tmp_path / "in.png")
    svg = call_tool("render", {
        "input_path": str(src), "output_path": str(tmp_path / "out.svg"),
        "preset_path": str(PRESET),
    })
    assert svg["format"] == "svg"
    assert (tmp_path / "out.svg").read_text(encoding="utf-8").startswith("<svg")
    for fmt, suffix in (("txt", ".txt"), ("ansi", ".ansi"), ("html", ".html")):
        result = call_tool("render", {
            "input_path": str(src), "output_path": str(tmp_path / f"out{suffix}"),
            "preset_path": str(PRESET),
            "overrides": {"renderer": "glyph_ramp", "pixel_size": 4},
        })
        assert result["format"] == fmt
        assert Path(result["output_path"]).stat().st_size > 0


def test_render_errors_are_tool_errors(tmp_path: Path) -> None:
    src = _image(tmp_path / "in.png")
    base = {"input_path": str(src), "output_path": str(tmp_path / "o.png"),
            "preset_path": str(PRESET)}
    with pytest.raises(ToolError, match="input not found"):
        call_tool("render", {**base, "input_path": str(tmp_path / "nope.png")})
    with pytest.raises(ToolError, match="unsupported output suffix"):
        call_tool("render", {**base, "output_path": str(tmp_path / "o.gif")})
    with pytest.raises(ToolError, match="unknown format"):
        call_tool("render", {**base, "format": "gif"})
    with pytest.raises(ToolError, match="one of look_id"):
        call_tool("render", {"input_path": str(src), "output_path": str(tmp_path / "o.png")})
    with pytest.raises(ToolError, match="mutually exclusive"):
        call_tool("render", {**base, "look_id": "pocket_green"})
    with pytest.raises(ToolError, match="unknown look_id"):
        call_tool("render", {**base, "look_id": "no-such-look", "preset_path": None})
    with pytest.raises(ToolError, match="unknown override"):
        call_tool("render", {**base, "overrides": {"nope": 1}})
    with pytest.raises(ToolError, match="pixel_size"):
        call_tool("render", {**base, "overrides": {"pixel_size": 0}})
    with pytest.raises(ToolError, match="unknown algorithm"):
        call_tool("render", {**base, "overrides": {"algorithm_id": "nope"}})
    with pytest.raises(ToolError, match="flatten"):
        call_tool("render", {**base, "output_path": str(tmp_path / "o.svg"),
                             "flatten": "#ffffff"})
    with pytest.raises(ToolError, match="invalid arguments"):
        call_tool("render", {"input_path": str(src)})


def test_render_flatten_on_rgba_source(tmp_path: Path) -> None:
    """An RGBA input renders with 4 channels and can be flattened over a colour."""
    rgba = tmp_path / "rgba.png"
    with PILImage.open(SOURCE) as handle:
        base = handle.convert("RGBA").resize((32, 24), PILImage.LANCZOS)
    base.putalpha(0)  # fully transparent: to_float_auto only keeps a real alpha channel
    base.save(rgba)
    kept = call_tool("render", {"input_path": str(rgba), "output_path": str(tmp_path / "a.png"),
                                "preset_path": str(PRESET)})
    assert kept["channels"] == 4
    flat = call_tool("render", {"input_path": str(rgba), "output_path": str(tmp_path / "b.png"),
                                "preset_path": str(PRESET), "flatten": "#ffffff"})
    assert flat["channels"] == 3


def test_compare_looks_writes_a_labelled_sheet(tmp_path: Path) -> None:
    out = tmp_path / "sheet.png"
    result = call_tool("compare_looks", {
        "input_path": str(_image(tmp_path / "in.png")),
        "look_ids": ["pocket_green", "cartridge_candy", "cyan_motel"],
        "output_path": str(out),
        "max_tile_side": 64,
        "columns": 2,
    })
    assert result["looks"] == ["pocket_green", "cartridge_candy", "cyan_motel"]
    assert result["output_path"] == str(out)
    assert result["width"] > 0 and result["height"] > 0
    with PILImage.open(out) as handle:
        assert handle.format == "PNG"
        assert handle.size == (result["width"], result["height"])


def test_compare_looks_validates_its_arguments(tmp_path: Path) -> None:
    src = _image(tmp_path / "in.png")
    base = {"input_path": str(src), "output_path": str(tmp_path / "s.png")}
    with pytest.raises(ToolError, match="2 to 9"):
        call_tool("compare_looks", {**base, "look_ids": ["pocket_green"]})
    with pytest.raises(ToolError, match="2 to 9"):
        call_tool("compare_looks", {**base, "look_ids": [f"look{i}" for i in range(10)]})
    with pytest.raises(ToolError, match="unknown look_id"):
        call_tool("compare_looks", {**base, "look_ids": ["pocket_green", "nope"]})
    with pytest.raises(ToolError, match="max_tile_side"):
        call_tool("compare_looks", {**base, "look_ids": ["pocket_green", "cartridge_candy"],
                                    "max_tile_side": 4})


def test_export_print_riso(tmp_path: Path) -> None:
    out = tmp_path / "poster.pdf"
    result = call_tool("export_print", {
        "input_path": str(_image(tmp_path / "in.png")),
        "output_path": str(out),
        "kind": "riso",
        "preset_path": str(PRESET),
        "options": {"dpi": 150, "max_inks": 4},
    })
    assert result["kind"] == "riso"
    assert result["plate_count"] >= 1
    assert result["coverage"] > 0
    assert result["plates"][0]["name"]
    assert out.is_file()
    for file in result["files"]:
        assert Path(file).is_file()


def test_export_print_plotter_svg(tmp_path: Path) -> None:
    out = tmp_path / "plot.svg"
    result = call_tool("export_print", {
        "input_path": str(_image(tmp_path / "in.png", (64, 48))),
        "output_path": str(out),
        "kind": "plotter_svg",
        "preset_path": str(PRESET),
        "options": {"mode": "hatching", "density": 1.5, "unit": "px"},
    })
    assert result["kind"] == "plotter_svg"
    assert result["files"] == [str(out)]
    assert out.is_file()
    assert "<svg" in out.read_text(encoding="utf-8")
    assert result["path_count"] >= 1
    assert result["layer_count"] >= 1
    assert result["travel_distance"] >= 0
    assert result["bytes"] == out.stat().st_size


def test_export_print_validates_kind_and_options(tmp_path: Path) -> None:
    src = _image(tmp_path / "in.png")
    base = {"input_path": str(src), "output_path": str(tmp_path / "o"),
            "preset_path": str(PRESET)}
    with pytest.raises(ToolError, match="kind"):
        call_tool("export_print", {**base, "kind": "pdf"})
    with pytest.raises(ToolError, match="unknown riso options"):
        call_tool("export_print", {**base, "kind": "riso", "options": {"nope": 1}})
    with pytest.raises(ToolError, match="must be a boolean"):
        call_tool("export_print", {**base, "kind": "riso", "options": {"pdf": "yes"}})
    with pytest.raises(ToolError, match="unknown plotter options"):
        call_tool("export_print", {**base, "kind": "plotter_svg", "options": {"nope": 1}})
    with pytest.raises(ToolError, match="unit"):
        call_tool("export_print", {**base, "kind": "plotter_svg", "options": {"unit": "furlong"}})


# ---------------------------------------------------------------------------
# Protocol end-to-end through tools/call with real rendering


def test_tools_call_render_over_stdio(tmp_path: Path) -> None:
    """A render driven through handle_message writes the file and reports metrics."""
    src = _image(tmp_path / "in.png")
    out = tmp_path / "via_mcp.png"
    response = handle_message(_request(1, "tools/call", {
        "name": "render",
        "arguments": {"input_path": str(src), "output_path": str(out),
                      "look_id": "pocket_green"},
    }))
    payload, is_error = _tool_payload(response)
    assert is_error is False
    assert payload["format"] == "png"
    assert payload["width"] == 48 and payload["height"] == 36
    assert payload["bytes"] == out.stat().st_size
    assert out.is_file()


def test_call_tool_unknown_name_raises_tool_error() -> None:
    with pytest.raises(ToolError, match="unknown tool"):
        call_tool("bogus", {})


# ---------------------------------------------------------------------------
# Review P0.2 fixes: hostile stdio input, bool traps, path safety, contracts


class _AsciiStdout:
    """A stdout stand-in that encodes strictly like an ASCII/cp1252 terminal."""

    def __init__(self) -> None:
        self.data = ""

    def write(self, text: str) -> int:
        self.data += text.encode("ascii").decode("ascii")
        return len(text)

    def flush(self) -> None:
        pass


def test_write_message_falls_back_to_ascii_on_encode_error() -> None:
    """A lone surrogate in a response must not kill the write: ASCII escapes are used."""
    from lattice.mcp_server import _write_message

    stream = _AsciiStdout()
    _write_message(stream, {"jsonrpc": "2.0", "id": "\ud800", "result": {}})
    lines = stream.data.splitlines()
    assert len(lines) == 1
    assert lines[0].isascii()
    assert json.loads(lines[0])["id"] == "\ud800"


def test_run_stdio_survives_recursion_error_and_surrogate_id() -> None:
    """Deep nesting is a -32700 parse error and a surrogate id still gets its answer."""
    deep = "[" * 100000
    surrogate_id = json.dumps({"jsonrpc": "2.0", "id": "\ud800", "method": "ping"})
    lines = [deep, surrogate_id, json.dumps(_request(1, "ping"))]
    stdout = io.StringIO()
    run_stdio(io.StringIO("\n".join(lines) + "\n"), stdout)
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert len(responses) == 3
    assert responses[0]["error"]["code"] == -32700
    assert responses[1]["id"] == "\ud800" and responses[1]["result"] == {}
    assert responses[2]["result"] == {}


def test_subprocess_survives_hostile_lines_and_answers_ping_afterwards() -> None:
    """In a real subprocess (ASCII locale): deep nesting, a surrogate, then a live ping."""
    deep = "[" * 200000
    surrogate_id = json.dumps({"jsonrpc": "2.0", "id": "\ud800", "method": "ping"})
    lines = [deep, surrogate_id, json.dumps(_request(42, "ping"))]
    env = dict(os.environ, PYTHONIOENCODING="ascii")
    proc = subprocess.run(
        [sys.executable, "-m", "lattice.mcp_server"],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=180,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    responses = [json.loads(line) for line in proc.stdout.splitlines()]
    assert len(responses) == 3
    assert responses[0]["error"]["code"] == -32700
    assert responses[1]["id"] == "\ud800" and responses[1]["result"] == {}
    assert responses[2]["result"] == {}


def test_subprocess_full_render_keeps_stdout_strict_json_lines(tmp_path: Path) -> None:
    """A complete render over stdio: every stdout line is exactly one JSON object."""
    src = _image(tmp_path / "in.png")
    out = tmp_path / "out.png"
    lines = [
        json.dumps(_request(1, "initialize")),
        json.dumps(_request(2, "ping")),
        json.dumps(_request(3, "tools/call", {"name": "render", "arguments": {
            "input_path": str(src), "output_path": str(out), "look_id": "pocket_green"}})),
        json.dumps(_request(4, "ping")),
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "lattice.mcp_server"],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr
    out_lines = proc.stdout.splitlines()
    assert len(out_lines) == 4
    responses = [json.loads(line) for line in out_lines]
    assert responses[0]["result"]["serverInfo"]["name"] == "lattice"
    assert responses[1]["result"] == {}
    payload, is_error = _tool_payload(responses[2])
    assert is_error is False
    assert payload["format"] == "png"
    assert payload["width"] == 48 and payload["height"] == 36
    assert out.is_file() and out.stat().st_size == payload["bytes"]
    assert responses[3]["result"] == {}


def test_bool_arguments_are_rejected_as_tool_errors(tmp_path: Path) -> None:
    """Booleans are not numbers: pixel_size/seed/dpi/bleed_mm/... = True -> isError."""
    src = _image(tmp_path / "in.png")
    render_base = {"input_path": str(src), "output_path": str(tmp_path / "o.png"),
                   "preset_path": str(PRESET)}
    for key in ("pixel_size", "seed"):
        response = handle_message(_request(1, "tools/call", {
            "name": "render",
            "arguments": {**render_base, "overrides": {key: True}},
        }))
        payload, is_error = _tool_payload(response)
        assert is_error is True
        assert key in payload["error"]
    for key in ("dpi", "bleed_mm", "trapping_px", "ink_opacity", "max_inks"):
        response = handle_message(_request(1, "tools/call", {
            "name": "export_print",
            "arguments": {"input_path": str(src), "output_path": str(tmp_path / "o.pdf"),
                          "kind": "riso", "preset_path": str(PRESET),
                          "options": {key: True}},
        }))
        payload, is_error = _tool_payload(response)
        assert is_error is True, key
        assert key in payload["error"]


def test_output_path_equal_to_input_path_is_refused(tmp_path: Path) -> None:
    """render/compare_looks/export_print never overwrite the original input file."""
    src = _image(tmp_path / "in.png")
    before = src.read_bytes()
    cases = (
        ("render", {"input_path": str(src), "output_path": str(src),
                    "preset_path": str(PRESET)}),
        ("compare_looks", {"input_path": str(src), "output_path": str(src),
                           "look_ids": ["pocket_green", "cartridge_candy"]}),
        ("export_print", {"input_path": str(src), "output_path": str(src), "kind": "riso",
                          "preset_path": str(PRESET)}),
        ("export_print", {"input_path": str(src), "output_path": str(src),
                          "kind": "plotter_svg", "preset_path": str(PRESET)}),
    )
    for tool, arguments in cases:
        response = handle_message(_request(1, "tools/call",
                                            {"name": tool, "arguments": arguments}))
        payload, is_error = _tool_payload(response)
        assert is_error is True, tool
        assert "input_path" in payload["error"], tool
    # Same resolved path through a detour is refused too.
    sneaky = tmp_path / "sub" / ".." / "in.png"
    response = handle_message(_request(1, "tools/call", {
        "name": "render",
        "arguments": {"input_path": str(src), "output_path": str(sneaky),
                      "preset_path": str(PRESET)},
    }))
    payload, is_error = _tool_payload(response)
    assert is_error is True and "input_path" in payload["error"]
    assert src.read_bytes() == before


def test_rejected_render_creates_no_output_directory(tmp_path: Path) -> None:
    """A parameter error must not leave an empty parent directory behind."""
    src = _image(tmp_path / "in.png")
    fresh = tmp_path / "fresh"
    base = {"input_path": str(src), "preset_path": str(PRESET)}
    for arguments in (
        {**base, "output_path": str(fresh / "o.png"), "overrides": {"pixel_size": 0}},
        {**base, "output_path": str(fresh / "o.svg"), "flatten": "#ffffff"},
        {**base, "output_path": str(fresh / "o.png"), "overrides": {"brightness": 2.0}},
    ):
        response = handle_message(_request(1, "tools/call",
                                            {"name": "render", "arguments": arguments}))
        _payload, is_error = _tool_payload(response)
        assert is_error is True
        assert not fresh.exists()


def test_render_preserves_real_alpha_in_png_and_webp(tmp_path: Path) -> None:
    """A partial-alpha RGBA input keeps its real alpha channel in PNG and WebP output."""
    rgba = tmp_path / "rgba.png"
    arr = np.zeros((24, 32, 4), dtype=np.uint8)
    arr[..., 0] = 200
    arr[..., 1] = 60
    arr[..., 2] = 30
    arr[..., 3] = 255
    arr[:, :16, 3] = 0  # left half fully transparent, right half fully opaque
    PILImage.fromarray(arr, mode="RGBA").save(rgba)
    for fmt, name in (("png", "a.png"), ("webp", "b.webp")):
        result = call_tool("render", {
            "input_path": str(rgba),
            "output_path": str(tmp_path / name),
            "preset_path": str(PRESET),
            "format": fmt,
        })
        assert result["channels"] == 4
        with PILImage.open(result["output_path"]) as handle:
            assert handle.mode == "RGBA"
            plane = np.asarray(handle.getchannel("A"))
        assert int(plane.min()) == 0
        assert int(plane.max()) == 255


def test_export_print_plotter_honours_preset_renderer_style(tmp_path: Path) -> None:
    """export_print(plotter_svg) merges spec.renderer_style; options override it."""
    src = _image(tmp_path / "in.png", (64, 48))
    out = tmp_path / "plot.svg"
    result = call_tool("export_print", {
        "input_path": str(src),
        "output_path": str(out),
        "kind": "plotter_svg",
        "look_id": "copperplate",
    })
    assert result["kind"] == "plotter_svg"
    text = out.read_text(encoding="utf-8")
    # The copperplate preset declares background #F4EFE6 in its renderer_style.
    assert "#F4EFE6" in text
    out2 = tmp_path / "plot2.svg"
    call_tool("export_print", {
        "input_path": str(src),
        "output_path": str(out2),
        "kind": "plotter_svg",
        "look_id": "copperplate",
        "options": {"background": "#112233"},
    })
    text2 = out2.read_text(encoding="utf-8")
    assert "#112233" in text2
    assert "#F4EFE6" not in text2


def test_export_print_enforces_the_output_suffix(tmp_path: Path) -> None:
    """riso needs a .pdf output_path, plotter_svg a .svg one; a bare path gets it appended."""
    src = _image(tmp_path / "in.png")
    base = {"input_path": str(src), "preset_path": str(PRESET)}
    with pytest.raises(ToolError, match=r"\.pdf"):
        call_tool("export_print", {**base, "output_path": str(tmp_path / "o.png"),
                                   "kind": "riso"})
    with pytest.raises(ToolError, match=r"\.svg"):
        call_tool("export_print", {**base, "output_path": str(tmp_path / "o.pdf"),
                                   "kind": "plotter_svg"})
    result = call_tool("export_print", {**base, "output_path": str(tmp_path / "bare"),
                                        "kind": "plotter_svg"})
    assert result["output_path"].endswith(".svg")
    assert Path(result["output_path"]).is_file()


def test_export_print_unit_must_be_a_string(tmp_path: Path) -> None:
    """unit=['px'] (unhashable) is a clean tool error, not a TypeError crash."""
    src = _image(tmp_path / "in.png")
    response = handle_message(_request(1, "tools/call", {
        "name": "export_print",
        "arguments": {"input_path": str(src), "output_path": str(tmp_path / "o.svg"),
                      "kind": "plotter_svg", "preset_path": str(PRESET),
                      "options": {"unit": ["px"]}},
    }))
    payload, is_error = _tool_payload(response)
    assert is_error is True
    assert "unit" in payload["error"]


def test_palette_overrides_validate_locked_order_and_tone_bounds(tmp_path: Path) -> None:
    """locked (hex list) and order (int list) are validated; tones are bounded to [-1, 1]."""
    src = _image(tmp_path / "in.png")
    base = {"input_path": str(src), "output_path": str(tmp_path / "o.png"),
            "preset_path": str(PRESET)}
    with pytest.raises(ToolError, match="locked"):
        call_tool("render", {**base, "overrides": {"palette": {
            "source": "extracted", "extract_k": 4, "locked": ["#12345"]}}})
    with pytest.raises(ToolError, match="locked"):
        call_tool("render", {**base, "overrides": {"palette": {
            "source": "extracted", "extract_k": 4, "locked": "#000000"}}})
    with pytest.raises(ToolError, match="order"):
        call_tool("render", {**base, "overrides": {"palette": {
            "source": "custom", "colors": ["#000000", "#ffffff"], "order": [0, 0]}}})
    with pytest.raises(ToolError, match="order"):
        call_tool("render", {**base, "overrides": {"palette": {
            "source": "custom", "colors": ["#000000", "#ffffff"], "order": [True, 1]}}})
    for key in ("brightness", "contrast", "saturation"):
        with pytest.raises(ToolError, match=key):
            call_tool("render", {**base, "overrides": {key: 1.5}})
    result = call_tool("render", {
        **base,
        "output_path": str(tmp_path / "ok.png"),
        "overrides": {
            "brightness": 1.0,
            "contrast": -1.0,
            "saturation": 0.5,
            "palette": {"source": "extracted", "extract_k": 4,
                        "locked": ["#000000", "#ffffff"], "order": [1, 0, 2, 3]},
        },
    })
    assert Path(result["output_path"]).is_file()
