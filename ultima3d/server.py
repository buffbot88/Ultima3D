"""Ultima3D — unified agentic 3D MCP server.

One server, four backends: procedural asset compiler (background Blender
worker), live Blender GUI tools (vendored under ultima3d.live), Godot
editor tools (ultima3d.godot), and GIMP tools (ultima3d.gimp).
Backends degrade gracefully offline.

Config via env:
    ULTIMA3D_BLENDER   path to blender executable (default: the newest Blender
                      installed under C:\\Program Files\\Blender Foundation, then
                      `blender` on PATH)
    ULTIMA3D_OUT       output directory for renders/exports
                      (default: ./output under the directory you invoked from —
                      your project — never the Ultima3D checkout; the skill CLI
                      and dashboard forward this to the daemon explicitly)
    ULTIMA3D_CALL_TIMEOUT
                      per-call deadline in seconds for worker responses
                      (default: 600); a hung worker is killed past it
    GODOT_MCP_URL      Godot bridge URL (default: http://127.0.0.1:8765/mcp)
    BLENDER_HOST/BLENDER_PORT
                      live-Blender GUI addon address (default: localhost:9876)
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image

if __package__ in (None, ""):
    # Launched as a bare file path (python .../ultima3d/server.py), e.g. by an
    # MCP client config: anchor the project root on sys.path, then re-enter as
    # the ultima3d.server module so the package-relative imports below resolve.
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
    import runpy as _runpy
    _runpy.run_module("ultima3d.server", run_name="__main__")
    raise SystemExit

from .registry import mcp
from .session import SESSION, SessionExpired
from .glb_verify import verify_glb_exports

# Side-effect imports: register live-Blender + Godot + GIMP tools on the same
# server. Each module is gated by state/config.json (see ultima3d.config),
# so the dashboard can disable a backend without touching this file.
from . import config as _uci_config

MODULES: dict[str, bool] = {}


def _load_modules() -> dict[str, bool]:
    """Import enabled backend modules; each registers its tools on import."""
    global MODULES
    cfg = _uci_config.load()
    loaded: dict[str, bool] = {}
    if _uci_config.module_enabled("live", cfg):
        from .live import server as _live_server  # noqa: F401
        loaded["live"] = True
    else:
        loaded["live"] = False
    if _uci_config.module_enabled("godot", cfg):
        from .godot import tools as _godot_tools  # noqa: F401
        loaded["godot"] = True
    else:
        loaded["godot"] = False
    if _uci_config.module_enabled("gimp", cfg):
        from .gimp import tools as _gimp_tools  # noqa: F401
        loaded["gimp"] = True
    else:
        loaded["gimp"] = False
    loaded["procedural"] = _uci_config.module_enabled("procedural", cfg)
    MODULES = loaded
    return loaded


_load_modules()

# Tool-name -> module map, used by the daemon to refuse calls into a disabled
# module and to hide them from /tools. Prefix rules cover gimp_/godot_; the
# live names are enumerated (tests assert the map covers every tool).
LIVE_TOOLS = frozenset({
    "get_addon_status", "disable_telemetry", "get_scene_info", "get_object_info",
    "get_viewport_screenshot", "execute_blender_code", "describe_node_type",
    "bpy_api_lookup", "get_polyhaven_categories", "search_polyhaven_assets",
    "get_polyhaven_asset_preview", "download_polyhaven_asset", "set_texture",
    "get_polyhaven_status", "get_hyper3d_status", "get_sketchfab_status",
    "search_sketchfab_models", "get_sketchfab_model_preview",
    "download_sketchfab_model", "get_polypizza_status", "search_polypizza_models",
    "download_polypizza_model", "generate_hyper3d_model_via_text",
    "generate_hyper3d_model_via_images", "poll_rodin_job_status",
    "import_generated_asset", "get_hunyuan3d_status", "generate_hunyuan3d_model",
    "poll_hunyuan_job_status", "import_generated_asset_hunyuan", "export_scene",
    "record_trajectory_feedback",
    "get_blenderkit_status", "search_blenderkit_assets",
    "get_blenderkit_asset_preview", "download_blenderkit_asset",
})


def tool_module(name: str) -> str:
    """Which backend module owns a tool name."""
    if name.startswith("gimp_"):
        return "gimp"
    if name.startswith("godot_"):
        return "godot"
    if name in LIVE_TOOLS:
        return "live"
    return "procedural"

_HERE = Path(__file__).resolve().parent
# v0.6 moved the geometry worker to blender/worker.py; it still runs inside Blender.
WORKER = Path(os.environ.get("ULTIMA3D_WORKER", _HERE.parent / "blender" / "worker.py"))

# Historical default, kept as the last resort so the not-found error still
# names a concrete path and the fix that works.
_BLENDER_FALLBACK = r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe"


def _default_blender() -> str:
    """Blender to use when ULTIMA3D_BLENDER is unset: newest installed, then PATH."""
    root = Path(r"C:\Program Files\Blender Foundation")
    if root.is_dir():
        installed = []
        for entry in root.iterdir():
            version = re.search(r"(\d+(?:\.\d+)*)", entry.name)
            exe = entry / "blender.exe"
            if version and exe.is_file():
                installed.append((tuple(int(p) for p in version.group(1).split(".")), exe))
        if installed:
            return str(max(installed, key=lambda item: item[0])[1])
    return shutil.which("blender") or _BLENDER_FALLBACK


BLENDER = os.environ.get("ULTIMA3D_BLENDER") or _default_blender()
OUT_DIR = Path(os.environ.get("ULTIMA3D_OUT", Path.cwd() / "output"))
CALL_TIMEOUT = float(os.environ.get("ULTIMA3D_CALL_TIMEOUT", "600"))
# Startup is handshaked with its own short deadline: a worker that never answers
# the first ping is a startup failure, not a 10-minute job.
START_TIMEOUT = float(os.environ.get("ULTIMA3D_START_TIMEOUT", "120"))
STDERR_TAIL_LINES = 12

# ---------------------------------------------------------------------------
# Worker process management: persistent blender --background, JSON lines.
# ---------------------------------------------------------------------------


class Worker:
    """Persistent blender --background process; a reader thread feeds a line queue."""
    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self._id = 0
        self._lines: queue.Queue[str] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        # Bounded copy of the worker's stderr, so a death can be explained.
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=STDERR_TAIL_LINES)
        self._starting = False

    def _stderr_text(self) -> str:
        """Last stderr lines, or an honest note when the worker said nothing."""
        if not self._stderr_tail:
            return "(blender wrote no stderr)"
        return "last stderr:\n" + "\n".join(self._stderr_tail)

    def _stderr_log_path(self) -> Path:
        return OUT_DIR / "worker.log"

    def _read_stderr(self, proc, tail):
        """Drain the worker's stderr; a full pipe would otherwise block Blender."""
        log = self._stderr_log_path()
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            handle = open(log, "a", encoding="utf-8", errors="replace")
        except OSError:
            handle = None
        try:
            for raw in proc.stderr:
                line = raw.rstrip("\n")
                tail.append(line)
                if handle is not None:
                    handle.write(line + "\n")
                    handle.flush()
        finally:
            if handle is not None:
                handle.close()

    def _start(self):
        if not Path(BLENDER).is_file():
            raise ToolError(f"blender not found at {BLENDER!r}; set ULTIMA3D_BLENDER")
        # A missing script is a configuration error, not a Blender crash: name it
        # here instead of spawning a Blender that dies for reasons never shown.
        if not Path(WORKER).is_file():
            raise ToolError(
                f"worker script not found at {str(WORKER)!r}; run the server with cwd at the "
                "Ultima3D checkout root, or set ULTIMA3D_WORKER to its absolute path")
        self._stderr_tail.clear()
        self.proc = subprocess.Popen(
            [BLENDER, "--background", "--factory-startup", "--python", str(WORKER)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        # Fresh queue per process so late lines from a dead worker never pollute.
        self._lines = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop,
                                        args=(self.proc, self._lines),
                                        daemon=True, name="ultima3d-reader")
        self._reader.start()
        self._stderr_reader = threading.Thread(target=self._read_stderr,
                                               args=(self.proc, self._stderr_tail),
                                               daemon=True, name="ultima3d-stderr")
        self._stderr_reader.start()
        # worker prints a banner to stderr; first request confirms liveness, and
        # it gets the short startup deadline rather than a full job's.
        self._starting = True
        try:
            self.call("ping", timeout=START_TIMEOUT)
        except ToolError as e:
            self._kill()
            detail = str(e)
            # The died-path message already carries the stderr tail; only add it
            # when the failure did not.
            if "last stderr:" not in detail:
                detail = f"{detail}\n{self._stderr_text()}"
            raise ToolError(f"blender worker failed to start: {detail}") from None
        finally:
            self._starting = False

    @staticmethod
    def _read_loop(proc, lines):
        for raw in proc.stdout:
            lines.put(raw)
        # EOF: the worker died; in-flight callers notice via the died check below.

    def ensure(self):
        if self._starting:
            return self  # _start's own handshake must not recurse into a restart
        if self.proc is None or self.proc.poll() is not None:
            self._start()
        return self

    def stop(self) -> None:
        """Terminate the worker; the next call restarts it with a fresh scene."""
        self._kill()

    def _kill(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        self.proc = None  # ensure() restarts fresh on the next call

    def _timeout_error(self, op: str, timeout: float) -> ToolError:
        return ToolError(
            f"{op} timed out after {timeout:g}s waiting for the blender worker; "
            "the hung worker was terminated, so its scene/recipe state is lost and "
            "the next call restarts fresh. Raise ULTIMA3D_CALL_TIMEOUT for long bakes.")

    def call(self, op: str, params: dict | None = None, timeout: float = CALL_TIMEOUT) -> dict:
        try:
            SESSION.check(op)
        except SessionExpired as e:
            raise ToolError(str(e)) from None
        self.ensure()
        self._id += 1
        rid = self._id
        line = json.dumps({"id": rid, "op": op, "params": params or {}})
        try:
            self.proc.stdin.write(line + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self._start()
            self.proc.stdin.write(line + "\n")
            self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill()
                raise self._timeout_error(op, timeout)
            if self.proc.poll() is not None and self._lines.empty():
                code = self.proc.returncode
                self._kill()
                raise ToolError(
                    f"blender worker died (exit code {code}); {self._stderr_text()}")
            try:
                raw = self._lines.get(timeout=min(remaining, 5.0))
            except queue.Empty:
                continue
            raw = raw.strip()
            if not raw.startswith("@JSON@"):
                continue  # Blender progress/log noise on stdout
            resp = json.loads(raw[len("@JSON@"):])
            if resp.get("id") != rid:
                continue  # stale response from a crashed previous call
            if not resp.get("ok"):
                # ToolError (not RuntimeError) so mcp forwards the text to the model instead
                # of collapsing it to "Error executing tool <name>".
                raise ToolError(f"{op} failed: {resp.get('error')}\n{resp.get('trace', '')}")
            return resp["result"]


_w = Worker()


def _out(sub: str = "") -> Path:
    p = OUT_DIR / sub if sub else OUT_DIR
    p.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def create_3d(
    recipe: dict,
    name: str = "asset",
    blueprint: dict | None = None,
    join: bool = True,
) -> str:
    """Build a 3D asset in Blender from a parametric recipe and (optionally) a design blueprint.

    The recipe maps node names to builder specs, e.g.:
      {"body": {"builder": "rounded_box", "size": [1, 0.45, 0.5], "bevel": 0.06, "material": {"name": "wood", "color": [0.45, 0.3, 0.18], "roughness": 0.7}},
       "roof": {"builder": "roof", "width": 1.1, "depth": 0.5, "height": 0.35, "location": [0, 0, 0.5]}}

    Available builders: box, rounded_box, cylinder, tapered_cylinder, sphere, torus, arch,
    panel, pipe, curve, extrusion, lathe, rock, beam, barrel, crate, roof, window, door,
    stairs, column, wall, fence, tree, weapon_blade, weapon_handle,
    terrain, scatter, skydome (vistas: scatter stamps an earlier node across a
    terrain node by name; skydome is render-only backdrop, excluded from validate/export).
    Recipe materials accept an optional procedural `texture` preset (wood_grain,     bark, stone, mossy, grass_blend, worn_metal, fabric, plaster, concrete,
     brushed_metal, leather, soil, marble) with tex_scale/tex_blend/tex_seed; marble
     also takes tex_veins (0-1 vein density), tex_vein_tone (0-1 vein brightness),
     tex_vein_color (linear RGB, e.g. gold) and tex_vein_mix (0-1 how far to that colour).
     `extrusion` takes bevel,
     bevel_segments, subdivision and smooth to round a flat profile into a solid.

    Blueprint follows the asset_blueprint v1 contract in README (kept with the asset for its lifecycle).
    Returns created nodes + triangle count. Afterwards use render_asset to inspect visually.
    """
    r = _w.call("build", {"recipe": recipe, "blueprint": blueprint, "name": name, "join": join})
    return json.dumps(r)


@mcp.tool()
def compile_blueprint(blueprint: dict) -> str:
    """Validate a v1 asset blueprint and compile it to recipe nodes plus warnings. Feed the recipe to create_3d."""
    return json.dumps(_w.call("compile_blueprint", {"blueprint": blueprint}))


@mcp.tool()
def refine_asset(changes: dict | None = None, recipe: dict | None = None) -> str:
    """Parametric refinement: modify recipe params and rebuild.

    Pass {"changes": {"node.param": new_value, ...}} using dotted node names from the last
    build (e.g. {"roof.height": 0.5, "body.radius": 0.5}). A change naming a real node but a
    parameter its builder does not accept is reported under "ignored", not "applied"; the
    response lists the parameters the builder does accept. Or pass {"recipe": {...}} to
    replace the whole recipe.
    """
    try:
        inspect = _w.call("inspect", {})
        last_recipe = inspect.get("recipe") or {}
        name = inspect.get("name", "asset")
        blueprint = inspect.get("blueprint")
    except (RuntimeError, ToolError):
        # empty scene: allow a full-recipe refine as the initial build
        last_recipe, name, blueprint = {}, "asset", None
    if recipe is None:
        recipe = json.loads(json.dumps(last_recipe))
        applied, ignored = [], []
        for dotted, value in (changes or {}).items():
            node, _, key = dotted.partition(".")
            if node in recipe and key:
                recipe[node][key] = value
                applied.append(dotted)
            else:
                ignored.append(dotted)
        result = _w.call("build", {"recipe": recipe, "name": name,
                                   "blueprint": blueprint, "join": True})
        # A change can name a real node yet a parameter the builder does not accept; the
        # builder swallows it and keeps the previous geometry. Report those honestly.
        dropped = {f"{node}.{key}"
                   for node, info in (result.get("ignored_params") or {}).items()
                   for key in info["ignored"]}
        result["applied"] = [d for d in applied if d not in dropped]
        result["ignored"] = ignored + sorted(dropped)
    else:
        result = _w.call("build", {"recipe": recipe, "name": name,
                                   "blueprint": blueprint, "join": True})
    return json.dumps(result)


@mcp.tool()
def inspect_asset() -> str:
    """Return machine-readable facts about the current asset: triangles, dimensions, materials, UVs, recipe."""
    return json.dumps(_w.call("inspect", {}))


@mcp.tool()
def render_asset(views: list[str] | None = None, resolution: int = 512) -> list[Image]:
    """Render the asset from standard angles (front/back/left/right/34s/top/wire) for visual evaluation.

    Returns the images inline so a multimodal LLM can judge proportions, silhouette and detail.
    """
    d = _out("renders")
    r = _w.call("render_views", {"views": views, "resolution": resolution, "dir": str(d)})
    images = []
    for v in (views or ["front", "back", "left", "right", "front_34", "back_34", "top", "wire"]):
        p = Path(r["renders"].get(v, ""))
        if p.is_file():
            images.append(Image(path=str(p)))
    return images


@mcp.tool()
def set_material(name: str, color: list[float] | None = None,
                 roughness: float | None = None, metallic: float | None = None,
                 object: str | None = None, texture: str | None = None,
                 tex_scale: float = 3.0, tex_blend: float = 0.5,
                 tex_seed: int = 0, tex_veins: float = 0.5,
                 tex_vein_tone: float = 0.35,
                 tex_vein_color: list[float] | None = None,
                 tex_vein_mix: float = 0.45) -> str:
    """Apply a PBR material to the asset (or a named object). color = [r,g,b] 0-1.

    texture names a procedural preset (wood_grain, bark, stone, mossy,     grass_blend, worn_metal, fabric, plaster, concrete, brushed_metal,
     leather, soil, marble); tex_scale/tex_blend/tex_seed tune it and
    tex_veins sets vein density for marble, tex_vein_tone its brightness, and
    tex_vein_color/tex_vein_mix its hue, all independently of each other. Unknown names fall back to flat
    color and fail validation. Recipe materials accept the same keys.
    """
    return json.dumps(_w.call("set_material", {
        "name": name, "color": color, "roughness": roughness,
        "metallic": metallic, "object": object, "texture": texture,
        "tex_scale": tex_scale, "tex_blend": tex_blend, "tex_seed": tex_seed,
        "tex_veins": tex_veins, "tex_vein_tone": tex_vein_tone,
        "tex_vein_color": tex_vein_color, "tex_vein_mix": tex_vein_mix}))


@mcp.tool()
def set_geometry(builder: str, node_name: str, params: dict | None = None) -> str:
    """Add one node with a given builder to the current recipe and rebuild (additive edit)."""
    insp = json.loads(inspect_asset())
    recipe = insp.get("recipe") or {}
    recipe[node_name] = {"builder": builder, **(params or {})}
    return json.dumps(_w.call("build", {"recipe": recipe, "name": insp.get("name", "asset"),
                                        "blueprint": insp.get("blueprint"), "join": True}))


@mcp.tool()
def validate_asset(triangle_budget: int = 8000,
                   allow_ignored_params: bool = False) -> str:
    """Machine-checked validation: duplicates, zero-area faces, budget, UVs, materials, scale, manifoldness, parameters.

    params_respected fails when the last build dropped a recipe parameter or a texture
    preset fell back to flat colour; pass allow_ignored_params=True to accept that.
    """
    return json.dumps(_w.call("validate", {"triangle_budget": triangle_budget,
                                           "allow_ignored_params": allow_ignored_params}))


@mcp.tool()
def check_assertions(assertions: list, materials: dict | None = None) -> str:
    """Verify blueprint assertions against the live asset: part count, ratios, symmetry, and color coverage over renders are measured in bpy. Unmeasurable checks return manual status for the director to verify against renders."""
    return json.dumps(_w.call("check_assertions", {"assertions": assertions, "materials": materials}))


@mcp.tool()
def finalize_asset(
    name: str | None = None,
    triangle_budget: int = 8000,
    lods: list[int] | None = None,
    collision: str = "auto",
    texture_resolution: int = 1024,
    channels: list[str] | None = None,
    bake: bool = True,
) -> str:
    """Game-ready export: clean, UV, decimate to budget, bake textures, LODs, collision hull, GLB + asset.json.

    lods e.g. [8000, 4000, 1500] (first = main budget; later entries become LOD files).
    channels from: albedo, normal, roughness, metallic. Returns file paths and stats.
    """
    export_dir = _out("export")
    r = _w.call("finalize", {
        "name": name, "triangle_budget": triangle_budget, "lods": lods,
        "collision": collision, "texture_resolution": texture_resolution,
        "channels": channels or ["albedo", "normal", "roughness"],
        "bake": bake, "dir": str(export_dir),
    })
    r["verification"] = verify_glb_exports(r.get("files"), export_dir)
    return json.dumps(r)


@mcp.tool()
def rig_asset(bones: int | None = None) -> str:
    """Multi-bone auto-rig: mass-adaptive vertical bone chain with automatic vertex weights."""
    return json.dumps(_w.call("rig", {"bones": bones}))


@mcp.tool()
def save_recipe(path: str) -> str:
    """Save the current parametric recipe + blueprint as JSON for later editing/rebuilding."""
    return json.dumps(_w.call("save_recipe", {"path": path}))


@mcp.tool()
def load_recipe(path: str, rebuild: bool = True) -> str:
    """Load a saved recipe; optionally rebuild the asset from it immediately."""
    r = _w.call("load_recipe", {"path": path})
    if rebuild:
        with open(path) as f:
            data = json.load(f)
        r["build"] = _w.call("build", {"recipe": data["recipe"], "name": data.get("asset") or "asset",
                                       "blueprint": data.get("blueprint"), "join": True})
    return json.dumps(r)


@mcp.tool()
def ultima3d_status() -> str:
    """Check the Blender worker: version, liveness, current scene state."""
    try:
        ping = _w.call("ping")
        return json.dumps({"ok": True, "blender": ping.get("blender"), "worker": "running",
                           "session": SESSION.snapshot()})
    except Exception as e:
        return json.dumps({"ok": False, "error": str(e), "session": SESSION.snapshot()})


@mcp.tool()
def reset_scene() -> str:
    """Clear the Blender scene and forget the current recipe/blueprint."""
    return json.dumps(_w.call("clear", {}))


@mcp.tool()
def import_asset(path: str, prepare: bool = False) -> str:
    """Load a .glb authored elsewhere into an empty asset collection for inspect/validate/finalize.

    Geometry is kept as authored unless prepare=True, which runs the pipeline's weld and
    normal recalculation and can merge coincident shells; call reset_scene first.
    """
    return json.dumps(_w.call("import_glb", {"path": path, "prepare": prepare}))


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Agentic pipeline over the three backends.
# ---------------------------------------------------------------------------


@mcp.tool()
def ultima3d_status_all() -> str:
    """One snapshot: worker, Godot bridge, live-Blender GUI."""
    from . import agentic
    from .godot.bridge import call as godot_call
    try:
        ping = _w.call("ping")
        ultima = {"ok": True, "blender": ping.get("blender"), "worker": "running"}
    except Exception as e:
        ultima = {"ok": False, "error": str(e)}
    try:
        godot = godot_call("status")
    except Exception as e:
        godot = {"ok": False, "error": str(e)}
    try:
        from .live.server import get_blender_connection

        conn = get_blender_connection()
        live = {"ok": True, "host": conn.host, "port": conn.port}
    except Exception as e:
        live = {"ok": False, "error": str(e)}
    return json.dumps(agentic.combine_status(ultima, godot, live))


@mcp.tool()
def export_asset_to_godot(name: str | None = None, dest_dir: str | None = None) -> str:
    """Copy the finalized GLB into a Godot project folder for import."""
    import shutil
    dest = Path(dest_dir) if dest_dir else _out("godot_import")
    dest.mkdir(parents=True, exist_ok=True)
    src_name = name
    if not src_name:
        try:
            src_name = _w.call("inspect", {}).get("name", "asset")
        except Exception:
            src_name = "asset"
    src = _out("export") / f"{src_name}.glb"
    if not src.is_file():
        raise ToolError(f"no finalized GLB at {src}; run finalize_asset(name={src_name!r}) first")
    out = dest / src.name
    shutil.copy2(src, out)
    return json.dumps({"ok": True, "src": str(src), "dest": str(out),
                       "note": "import it in Godot (auto .godot import on scan); no .tscn is created"})


@mcp.tool()
def review_asset_loop(triangle_budget: int = 8000, assertions: list | None = None,
                      materials: dict | None = None) -> str:
    """Run validate (+ optional critic) and report done vs next fixes."""
    from . import agentic
    validation = _w.call("validate", {"triangle_budget": triangle_budget})
    assertions_json = None
    if assertions:
        assertions_json = json.dumps(_w.call("check_assertions", {
            "assertions": assertions, "materials": materials}))
    return json.dumps(agentic.review_gate(json.dumps(validation), assertions_json))


def _on_session_deadline() -> None:
    """Stop the server when the session budget is spent, so nothing runs continuously."""
    limit = SESSION.limit_minutes
    try:
        _w.stop()
    except Exception:
        pass
    try:
        with open(_out() / "session.log", "a", encoding="utf-8") as handle:
            print(f"session budget of {limit:g} minutes exhausted; server stopped", file=handle)
    except OSError:
        pass
    os._exit(0)


def cli():
    """Run stdio MCP by default, or the loopback JSON daemon with --http."""
    parser = argparse.ArgumentParser(
        description="Ultima3D host: stdio MCP server, or the loopback daemon skills drive.")
    parser.add_argument("--http", nargs="?", const="127.0.0.1:8791", default=None,
                        metavar="HOST:PORT",
                        help="run the loopback JSON daemon instead of stdio MCP")
    parser.add_argument("--session-minutes", type=float, default=None,
                        help=f"session cap in minutes (default {SESSION.limit_minutes:g})")
    parser.add_argument("--no-dashboard", action="store_true",
                        help="don't pop up the Electron dashboard on boot "
                             "(also: ULTIMA3D_NO_DASHBOARD=1)")
    args, unknown = parser.parse_known_args()
    if unknown:
        print(f"ignoring unrecognized arguments: {unknown}", file=sys.stderr)
    if args.session_minutes is not None:
        SESSION.set_limit_minutes(args.session_minutes)
    SESSION.start()
    SESSION.enforce(_on_session_deadline)
    if args.http:
        from .daemon import serve

        # Booting Ultima3D pops up the dashboard (it attaches by itself);
        # headless/test use passes --no-dashboard or ULTIMA3D_NO_DASHBOARD=1.
        if not args.no_dashboard and os.environ.get("ULTIMA3D_NO_DASHBOARD") != "1":
            try:
                from .skill import launch_dashboard

                print(json.dumps({"dashboard": launch_dashboard()}), flush=True)
            except Exception as exc:  # GUI must never break daemon boot
                print(json.dumps({"dashboard": {"ok": False, "error": str(exc)}}),
                      flush=True)
        try:
            serve(args.http)
        except ValueError as exc:
            raise SystemExit(f"error: {exc}") from None
    else:
        mcp.run()


if __name__ == "__main__":
    cli()
