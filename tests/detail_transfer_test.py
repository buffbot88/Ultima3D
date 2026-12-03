"""detail_source: transferred sculpt normals must compose with procedural material relief.

Self-contained: builds its own 320-triangle plate and its 161,600-triangle twin, so no
external fixture is needed. Covers three-way composition, atomic texture replacement,
recovery from every reachable failure, state parity with a plain finalize, and
byte-identical behaviour when the feature is not used.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile

BLENDER = os.environ.get(
    "ULTIMA3D_BLENDER",
    r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe")
WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "blender", "worker.py")

CARD_W, CARD_H, CARD_T = 0.24, 0.24, 0.02
FRONT = CARD_T / 2.0
BANDS = [(0.200, 0.016), (0.150, 0.008), (0.100, 0.004), (0.050, 0.002)]
BAND_H = 0.028
MARBLE = {"name": "black_gold_marble", "color": [0.01, 0.01, 0.012], "roughness": 0.1,
          "metallic": 0.0, "texture": "marble", "tex_scale": 2.0, "tex_blend": 0.35,
          "tex_veins": 0.4, "tex_seed": 11, "tex_vein_tone": 0.5, "tex_vein_mix": 0.9,
          "tex_vein_color": [0.55, 0.36, 0.1]}


# --------------------------------------------------------------------------
# Blender-side passes: --build writes fixtures, --analyze measures the maps,
# --state checks scene-state parity against a plain finalize
# --------------------------------------------------------------------------

def _feature(x, z):
    """Triangular ridges (left) and V-grooves (right) whose slope scales with their depth."""
    if abs(z - CARD_H / 2.0) > CARD_H / 2.0 or abs(x) > CARD_W / 2.0:
        return 0.0
    for zc, depth in BANDS:
        dz = abs(z - zc)
        if dz > BAND_H / 2.0:
            continue
        taper = 1.0 - dz / (BAND_H / 2.0)
        if -0.115 <= x <= -0.015:
            return depth * taper
        if 0.015 <= x <= 0.115:
            return -depth * taper
    return 0.0


def _plate(n, features=False, z_offset=0.0):
    import bmesh
    import bpy
    me = bpy.data.meshes.new("plate")
    bm = bmesh.new()
    front, back = {}, {}
    for i in range(n + 1):
        x = -CARD_W / 2.0 + CARD_W * i / n
        for j in range(n + 1):
            z = CARD_H * j / n
            y = FRONT + (_feature(x, z) if features else 0.0)
            front[(i, j)] = bm.verts.new((x, y, z + z_offset))
            back[(i, j)] = bm.verts.new((x, -FRONT, z + z_offset))
    for i in range(n):
        for j in range(n):
            bm.faces.new((front[(i, j)], front[(i + 1, j)], front[(i + 1, j + 1)], front[(i, j + 1)]))
            bm.faces.new((back[(i, j)], back[(i, j + 1)], back[(i + 1, j + 1)], back[(i + 1, j)]))
    for i in range(n):
        bm.faces.new((front[(i, 0)], back[(i, 0)], back[(i + 1, 0)], front[(i + 1, 0)]))
        bm.faces.new((front[(i + 1, n)], back[(i + 1, n)], back[(i, n)], front[(i, n)]))
    for j in range(n):
        bm.faces.new((front[(0, j + 1)], back[(0, j + 1)], back[(0, j)], front[(0, j)]))
        bm.faces.new((front[(n, j)], back[(n, j)], back[(n, j + 1)], front[(n, j + 1)]))
    bm.normal_update()
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    bm.to_mesh(me)
    bm.free()
    ob = bpy.data.objects.new("plate_%d" % n, me)
    bpy.context.scene.collection.objects.link(ob)
    return ob


def _build_pass(out_dir):
    import math
    import bpy
    os.makedirs(out_dir, exist_ok=True)
    for name, n, feat, dz, slots in (("low", 8, False, 0.0, 1), ("high", 200, True, 0.0, 1),
                                     ("flat", 200, False, 0.0, 1), ("offset", 200, True, 0.5, 1),
                                     ("twomat", 8, False, 0.0, 2)):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        ob = _plate(n, features=feat, z_offset=dz)
        bpy.ops.object.select_all(action="DESELECT")
        ob.select_set(True)
        bpy.context.view_layer.objects.active = ob
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.mesh.remove_doubles(threshold=1e-5)
        bpy.ops.object.mode_set(mode="OBJECT")
        if not ob.data.uv_layers:
            ob.data.uv_layers.new(name="UVMap")
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=0.02)
        bpy.ops.object.mode_set(mode="OBJECT")
        for k in range(slots):
            mat = bpy.data.materials.new("probe_stone" if k == 0 else "probe_trim")
            mat.use_nodes = True
            mat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (
                (0.05, 0.05, 0.055, 1) if k == 0 else (0.6, 0.45, 0.2, 1))
            ob.data.materials.append(mat)
        bpy.ops.export_scene.gltf(filepath=os.path.join(out_dir, "card_%s.glb" % name),
                                  export_format="GLB", use_selection=True, export_apply=True)
    print("BUILD_OK")


def _read(path):
    import numpy as np
    import bpy
    img = bpy.data.images.load(path)
    try:
        img.colorspace_settings.name = "Non-Color"
        w, h = img.size
        arr = np.array(img.pixels[:], dtype=np.float64).reshape(h, w, 4)
    finally:
        bpy.data.images.remove(img)
    v = arr[:, :, :3] * 2.0 - 1.0
    return v / np.maximum(np.linalg.norm(v, axis=2, keepdims=True), 1e-9)


def _analyze_pass(paths_json, out_json):
    import numpy as np
    paths = json.load(open(paths_json))
    maps = {k: _read(p) for k, p in paths.items() if p and os.path.isfile(p)}
    res = {}

    def sig(m):
        return np.linalg.norm(m[:, :, :2], axis=2) > 0.02

    def corr(a, b, mask):
        if mask.sum() < 64:
            return 0.0
        xa = a[:, :, 0][mask]
        xb = b[:, :, 0][mask]
        xa = xa - xa.mean()
        xb = xb - xb.mean()
        d = np.linalg.norm(xa) * np.linalg.norm(xb)
        return float((xa * xb).sum() / d) if d else 0.0

    for k, m in maps.items():
        res[k] = {"mean_xy": round(float(np.linalg.norm(m[:, :, :2], axis=2).mean()), 5),
                  "signal_pct": round(100.0 * float(sig(m).mean()), 2),
                  "mean_z": round(float(m[:, :, 2].mean()), 4)}
    if {"combined", "marble", "sculpt"} <= set(maps):
        c, a, b = maps["combined"], maps["marble"], maps["sculpt"]
        vein_only = sig(a) & ~sig(b)
        sculpt_only = sig(b) & ~sig(a)
        res["three_way"] = {
            "vein_corr": round(corr(c, a, vein_only), 3),
            "sculpt_corr": round(corr(c, b, sculpt_only), 3),
            "vein_only_texels": int(vein_only.sum()),
            "sculpt_only_texels": int(sculpt_only.sum()),
            "diff_vs_marble_pct": round(float((np.abs(c - a).max(axis=2) > 4 / 255.0).mean()) * 100, 2),
            "diff_vs_sculpt_pct": round(float((np.abs(c - b).max(axis=2) > 4 / 255.0).mean()) * 100, 2),
        }
    json.dump(res, open(out_json, "w"), indent=1)
    print("ANALYZE_OK")


def _state_snapshot():
    """Every scene setting and datablock count the transfer could plausibly disturb."""
    import bpy
    sc = bpy.context.scene
    b = sc.render.bake
    props = {}
    for p in b.bl_rna.properties:
        if p.identifier == "rna_type" or p.is_readonly:
            continue
        v = getattr(b, p.identifier)
        props[p.identifier] = round(v, 6) if isinstance(v, float) else v
    vl = bpy.context.view_layer
    try:
        vl.update()
    except Exception:
        pass
    selection = {}
    for o in vl.objects:
        if o is None:  # a removed object can linger in the layer until the next update
            continue
        try:
            selection[o.name] = o.select_get()
        except Exception:
            pass
    return {
        "engine": sc.render.engine,
        "samples": int(getattr(sc.cycles, "samples", -1)),
        "bake_type": getattr(sc.cycles, "bake_type", None),
        "bake": props,
        "selection": selection,
        "active": getattr(vl.objects.active, "name", None),
        "counts": {
            "objects": len(bpy.data.objects),
            "meshes": len(bpy.data.meshes),
            "materials": len(bpy.data.materials),
            "images": len(bpy.data.images),
            "collections": len(bpy.data.collections),
            "nodes": sum(len(m.node_tree.nodes) for m in bpy.data.materials if m.use_nodes),
            "active_nodes": sum(1 for m in bpy.data.materials if m.use_nodes
                                and m.node_tree.nodes.active is not None),
        },
    }


def _state_pass(work_dir, out_json):
    """Run plain, detail and failing-detail finalizes in one process and compare state."""
    import runpy
    import bpy

    w = runpy.run_path(WORKER, run_name="ultima3d_worker")
    ops = w["OPS"]
    low = os.path.join(work_dir, "fixtures", "card_low.glb")
    high = os.path.join(work_dir, "fixtures", "card_high.glb")
    flat = os.path.join(work_dir, "fixtures", "card_flat.glb")
    exports = os.path.join(work_dir, "state_exports")
    os.makedirs(exports, exist_ok=True)

    def arm(name, detail=None, res=256, extra=None):
        ops["clear"]({})
        ops["import_glb"]({"path": low, "prepare": False})
        ops["set_material"](dict(MARBLE))
        params = {"name": name, "texture_resolution": res, "channels": ["albedo", "normal",
                  "roughness"], "dir": exports, "collision": "none"}
        if detail:
            params["detail_source"] = detail
        if extra:
            params.update(extra)
        try:
            result = ops["finalize"](params)
            err = None
        except Exception as exc:  # noqa: BLE001 - the arm is expected to fail
            result, err = None, "%s: %s" % (type(exc).__name__, exc)
        return _state_snapshot(), result, err

    def diff(a, b, keys=None):
        out = []
        for k in (keys or a.keys()):
            if a.get(k) != b.get(k):
                if k == "bake" and isinstance(a.get(k), dict):
                    sub = [p for p in a[k] if a[k].get(p) != b[k].get(p)]
                    out.append("bake:%s" % ",".join(sub))
                elif k == "selection":
                    sub = [n for n in a[k] if a[k].get(n) != b[k].get(n)]
                    out.append("selection:%s" % ",".join(sub))
                else:
                    out.append("%s %r -> %r" % (k, a.get(k), b.get(k)))
        return out

    res = {}
    plain_s, plain_r, plain_e = arm("state_plain")
    detail_s, detail_r, detail_e = arm("state_detail", detail=high)
    fail_s, fail_r, fail_e = arm("state_fail", detail=flat)

    res["errors"] = {"plain": plain_e, "detail": detail_e, "failure": fail_e}
    res["diff_detail_vs_plain"] = diff(plain_s, detail_s)
    res["diff_failure_vs_plain"] = diff(plain_s, fail_s,
                                         keys=["engine", "samples", "bake_type", "bake",
                                               "selection", "active"])
    res["plain"] = plain_s
    res["detail"] = detail_s
    res["failure"] = fail_s
    res["detail_result_detail_key"] = (detail_r or {}).get("detail")

    # unit checks that do not need a full finalize
    units = {}
    ops["clear"]({})
    ops["import_glb"]({"path": low, "prepare": False})
    low_ob = bpy.context.view_layer.objects.active
    high_ob = w["_import_detail_source"](high)

    def expect(label, fn, needle):
        try:
            fn()
            units[label] = "no error"
        except ValueError as exc:
            units[label] = "ok" if needle in str(exc) else "wrong message: %s" % exc
        except Exception as exc:  # noqa: BLE001
            units[label] = "wrong type: %s: %s" % (type(exc).__name__, exc)

    original = high_ob.matrix_world.copy()
    mirrored = original.copy()
    mirrored[0][0] = -mirrored[0][0]
    high_ob.matrix_world = mirrored
    expect("mirror", lambda: w["_validate_detail_source"](high_ob, [low_ob], 0.01), "mirrored")
    high_ob.matrix_world = original.copy()
    high_ob.scale = (1.5, 1.5, 1.5)
    bpy.context.view_layer.update()
    expect("scale", lambda: w["_validate_detail_source"](high_ob, [low_ob], 0.01), "scale")
    high_ob.matrix_world = original.copy()
    bpy.context.view_layer.update()
    expect("cage_zero", lambda: w["_validate_detail_source"](high_ob, [low_ob], 0.0), "positive")
    expect("cage_negative", lambda: w["_validate_detail_source"](high_ob, [low_ob], -0.01), "positive")
    expect("cage_too_large", lambda: w["_validate_detail_source"](high_ob, [low_ob], 1.0), "too large")
    expect("cage_nan", lambda: w["_validate_detail_source"](high_ob, [low_ob], float("nan")), "positive")

    dup = low_ob.copy()
    dup.data = low_ob.data.copy()
    for coll in low_ob.users_collection:
        coll.objects.link(dup)
        break
    try:
        ops["finalize"]({"name": "state_multi", "texture_resolution": 256, "dir": exports,
                         "collision": "none", "detail_source": high})
        units["multi_object"] = "no error"
    except ValueError as exc:
        units["multi_object"] = "ok" if "exactly one" in str(exc) else "wrong message: %s" % exc
    res["units"] = units

    json.dump(res, open(out_json, "w"), indent=1)
    print("STATE_OK")


def _timing_pass(out_json):
    """Time the UV-coverage raster at the regression plate and at a knight-sized budget."""
    import runpy
    import time

    import bpy

    w = runpy.run_path(WORKER, run_name="ultima3d_worker")
    coverage = w["_uv_coverage"]

    def _uvs(ob):
        me = ob.data
        uv = me.uv_layers.new(name="UVMap")
        for poly in me.polygons:
            for li in poly.loop_indices:
                co = me.vertices[me.loops[li].vertex_index].co
                uv.data[li].uv = (co.x / CARD_W + 0.5, co.z / CARD_H + 0.5)

    # warm-up: the first call imports numpy inside the worker
    bpy.ops.wm.read_factory_settings(use_empty=True)
    warm = _plate(2)
    _uvs(warm)
    coverage(warm, 64, 64, 0)

    rows = {}
    for n, label in ((8, "320_tris"), (29, "3596_tris")):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        ob = _plate(n)
        _uvs(ob)
        me = ob.data
        tris = len(me.polygons) * 2
        start = time.perf_counter()
        mask = coverage(ob, 1024, 1024, 8)
        seconds = time.perf_counter() - start
        rows[label] = {"triangles": tris, "seconds": round(seconds, 2),
                       "covered_pct": round(100.0 * float(mask.mean()), 2),
                       "resolution": 1024}
    json.dump(rows, open(out_json, "w"), indent=1)
    print("TIMING_OK")


if "--build" in sys.argv:
    _build_pass(sys.argv[sys.argv.index("--build") + 1])
    sys.exit(0)
if "--analyze" in sys.argv:
    _analyze_pass(sys.argv[sys.argv.index("--analyze") + 1],
                  sys.argv[sys.argv.index("--analyze") + 2])
    sys.exit(0)
if "--state" in sys.argv:
    _state_pass(sys.argv[sys.argv.index("--state") + 1],
                sys.argv[sys.argv.index("--state") + 2])
    sys.exit(0)
if "--timing" in sys.argv:
    _timing_pass(sys.argv[sys.argv.index("--timing") + 1])
    sys.exit(0)


# --------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------

failures = []


def check(label, cond, detail=""):
    print("  [%s] %s %s" % ("ok" if cond else "FAIL", label, detail))
    if not cond:
        failures.append(label)


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def png_size(path):
    """(width, height) from a PNG IHDR, without decoding the image."""
    with open(path, "rb") as fh:
        head = fh.read(24)
    return (int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big"))


def blender_pass(*args):
    return subprocess.run([BLENDER, "--background", "--factory-startup", "--python", __file__,
                           "--"] + list(args), capture_output=True, text=True, timeout=1800)


work = tempfile.mkdtemp(prefix="ultima3d-detail-")
fixtures = os.path.join(work, "fixtures")
exports = os.path.join(work, "exports")
os.makedirs(exports, exist_ok=True)

print("building fixtures ...")
bp = blender_pass("--build", fixtures)
check("fixture build", "BUILD_OK" in bp.stdout, (bp.stdout.strip()[-160:] or bp.stderr[-300:]))

STATE = {"proc": None, "id": 0}


def start_worker():
    STATE["proc"] = subprocess.Popen(
        [BLENDER, "--background", "--factory-startup", "--python", WORKER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", bufsize=1)
    STATE["id"] = 0


def call(op, params=None):
    STATE["id"] += 1
    proc = STATE["proc"]
    proc.stdin.write(json.dumps({"id": STATE["id"], "op": op, "params": params or {}}) + "\n")
    proc.stdin.flush()
    while True:
        line = proc.stdout.readline()
        if not line:
            raise SystemExit("worker died")
        line = line.strip()
        if not line.startswith("@JSON@"):
            continue
        resp = json.loads(line[len("@JSON@"):])
        if resp.get("id") != STATE["id"]:
            continue
        return {"error": resp["error"]} if not resp.get("ok") else resp["result"]


def stop_worker():
    if STATE["proc"] is None:
        return
    try:
        STATE["proc"].stdin.close()
    except Exception:
        pass
    STATE["proc"].terminate()
    try:
        STATE["proc"].wait(timeout=60)
    except Exception:
        pass
    STATE["proc"] = None


def load(low="card_low.glb"):
    call("clear", {})
    return call("import_glb", {"path": os.path.join(fixtures, low), "prepare": False})


def finalize(name, detail=None, cage=0.02, res=512, out=None, extra=None):
    params = {"name": name, "texture_resolution": res, "triangle_budget": 6000,
              "channels": ["albedo", "normal", "roughness"], "dir": out or exports,
              "collision": "none"}
    if detail:
        params["detail_source"] = os.path.join(fixtures, detail)
        params["cage_extrusion"] = cage
    if extra:
        params.update(extra)
    return call("finalize", params)


def normal_of(result):
    return (result.get("textures") or {}).get("normal")


def glb_of(result):
    return (result.get("files") or {}).get("main")


start_worker()
print("ping:", call("ping", {})["blender"])

# --- arm 1: marble only -----------------------------------------------------
load()
call("set_material", MARBLE)
marble = finalize("arm_marble")
check("marble-only finalize", "error" not in marble, str(marble)[:160])
check("marble tris 320", marble.get("triangles") == 320, str(marble.get("triangles")))
h_marble = sha(normal_of(marble)) if normal_of(marble) else ""

# --- arm 2: sculpt only -----------------------------------------------------
load()
sculpt = finalize("arm_sculpt", detail="card_high.glb")
check("sculpt-only finalize", "error" not in sculpt, str(sculpt)[:160])
check("sculpt tris 320", sculpt.get("triangles") == 320, str(sculpt.get("triangles")))
h_sculpt = sha(normal_of(sculpt)) if normal_of(sculpt) else ""
check("sculpt differs from marble", h_sculpt and h_sculpt != h_marble)

# --- arm 3: marble + sculpt -------------------------------------------------
load()
call("set_material", MARBLE)
combined = finalize("arm_combined", detail="card_high.glb")
check("combined finalize", "error" not in combined, str(combined)[:160])
check("combined tris 320", combined.get("triangles") == 320, str(combined.get("triangles")))
h_comb = sha(normal_of(combined)) if normal_of(combined) else ""
check("combined differs from marble", h_comb and h_comb != h_marble)
check("combined differs from sculpt", h_comb and h_comb != h_sculpt)
det = combined.get("detail") or {}
check("detail statistics returned",
      det.get("coverage_texels", 0) > 0 and det.get("moving_pct", 0) > 0
      and det.get("mean_z", 0) > 0.85, str(det))
check("detail statistics are per-finalize state",
      (marble.get("detail") or {}) == {}, str(marble.get("detail")))

paths_json = os.path.join(work, "paths.json")
analysis_json = os.path.join(work, "analysis.json")
json.dump({"marble": normal_of(marble), "sculpt": normal_of(sculpt),
           "combined": normal_of(combined)}, open(paths_json, "w"))
ap = blender_pass("--analyze", paths_json, analysis_json)
check("analysis pass", "ANALYZE_OK" in ap.stdout, ap.stderr[-300:])
analysis = json.load(open(analysis_json)) if os.path.isfile(analysis_json) else {}
tw = analysis.get("three_way", {})
check("vein relief survives in combined", tw.get("vein_corr", 0) >= 0.9, str(tw))
check("sculpt relief survives in combined", tw.get("sculpt_corr", 0) >= 0.9, str(tw))
check("combined carries both",
      tw.get("diff_vs_marble_pct", 0) > 5 and tw.get("diff_vs_sculpt_pct", 0) > 5, str(tw))
check("combined map is tangent space", analysis.get("combined", {}).get("mean_z", 0) > 0.85,
      str(analysis.get("combined")))

timing_json = os.path.join(work, "timing.json")
tp = blender_pass("--timing", timing_json)
check("coverage timing pass ran", "TIMING_OK" in tp.stdout, tp.stderr[-300:])
timing = json.load(open(timing_json)) if os.path.isfile(timing_json) else {}
check("coverage timing recorded at 320 and ~3.6k triangles",
      {"320_tris", "3596_tris"} <= set(timing)
      and all(v.get("seconds", -1) >= 0 for v in timing.values()), str(timing))
for key in ("320_tris", "3596_tris"):
    row = timing.get(key) or {}
    print("  uv coverage %-10s tris=%-5s %ss at %s^2 (%.1f%% covered)"
          % (key, row.get("triangles"), row.get("seconds"), row.get("resolution"),
             row.get("covered_pct", 0)))

# --- scene state parity with a plain finalize -------------------------------
state_json = os.path.join(work, "state.json")
sp = blender_pass("--state", work, state_json)
check("state pass ran", "STATE_OK" in sp.stdout, sp.stderr[-400:])
state = json.load(open(state_json)) if os.path.isfile(state_json) else {}
errs = state.get("errors") or {}
check("state pass: plain and detail arms succeeded",
      errs.get("plain") is None and errs.get("detail") is None, str(errs))
check("state pass: failure arm raised the flat-detail error",
      "no measurable surface detail" in str(errs.get("failure")), str(errs))
check("detail finalize leaves plain-finalize state",
      state.get("diff_detail_vs_plain") == [], str(state.get("diff_detail_vs_plain")))
check("failed detail finalize leaves plain bake state",
      state.get("diff_failure_vs_plain") == [], str(state.get("diff_failure_vs_plain")))
check("validation units reject mirror/scale/cage",
      all(v == "ok" for k, v in (state.get("units") or {}).items() if k != "multi_object"),
      str(state.get("units")))
check("validation units reject multiple objects",
      (state.get("units") or {}).get("multi_object") == "ok", str(state.get("units")))
check("unit arm returned detail statistics",
      bool((state.get("detail_result_detail_key") or {}).get("coverage_texels")),
      str(state.get("detail_result_detail_key")))


# --- failure injection ------------------------------------------------------
def assert_recovered(label, name):
    info = call("inspect", {})
    check("%s: asset intact" % label,
          info.get("object_count") == 1 and info.get("triangles") == 320, str(info)[:120])
    leftovers = [f for f in os.listdir(exports) if f.endswith((".prev", "_tmp.png"))]
    check("%s: no temp files" % label, not leftovers, str(leftovers))
    check("%s: no misleading GLB" % label,
          not os.path.isfile(os.path.join(exports, name + ".glb")), name + ".glb")
    again = finalize(name)
    check("%s: previous output still valid" % label,
          "error" not in again and sha(normal_of(again) or "/dev/null") == h_marble,
          str(again)[:120])


load()
call("set_material", MARBLE)
check("missing source rejected", "error" in finalize("fail_missing", detail="nope.glb"))
assert_recovered("missing source", "fail_missing")

load()
call("set_material", MARBLE)
check("non-glb source rejected", "error" in call("finalize", {
    "name": "fail_type", "dir": exports, "collision": "none",
    "detail_source": os.path.join(fixtures, "card_low.glb").replace(".glb", ".png")}))
assert_recovered("non-glb source", "fail_type")

load()
call("set_material", MARBLE)
check("mismatched bounds rejected", "error" in finalize("fail_bounds", detail="card_offset.glb"))
assert_recovered("mismatched bounds", "fail_bounds")

load()
call("set_material", MARBLE)
check("flat source rejected at blend", "error" in finalize("fail_flat", detail="card_flat.glb"))
assert_recovered("flat source", "fail_flat")

load()
call("set_material", MARBLE)
check("detail without baking rejected", "error" in finalize("fail_nobake", detail="card_high.glb",
                                                           extra={"bake": False}))
assert_recovered("detail without baking", "fail_nobake")

load()
call("set_material", MARBLE)
check("detail without the normal channel rejected",
      "error" in finalize("fail_nochan", detail="card_high.glb",
                          extra={"channels": ["albedo"]}))
check("no GLB for the rejected channel arm",
      not os.path.isfile(os.path.join(exports, "fail_nochan.glb")))

# A3 regression: a junk cage_extrusion must not affect a call that has no detail source
load()
call("set_material", MARBLE)
plain_junk = finalize("arm_junk_cage", extra={"cage_extrusion": "abc"})
check("junk cage ignored without detail_source", "error" not in plain_junk,
      str(plain_junk)[:140])
check("junk-cage output matches the marble baseline",
      sha(normal_of(plain_junk) or "/dev/null") == h_marble)

for bad in (0.0, -0.01, 1.0, float("nan")):
    load()
    call("set_material", MARBLE)
    res = finalize("fail_cage_%s" % str(bad).replace("-", "n").replace(".", "p"),
                   detail="card_high.glb", cage=bad)
    check("cage %r rejected" % bad, "error" in res, str(res)[:120])

# first-ever finalize failure in a fresh directory
fresh = os.path.join(work, "fresh")
os.makedirs(fresh, exist_ok=True)
load()
call("set_material", MARBLE)
first_fail = finalize("fresh_asset", detail="card_flat.glb", out=fresh)
check("first finalize fails cleanly", "error" in first_fail, str(first_fail)[:120])
check("first finalize: no GLB", not os.path.isfile(os.path.join(fresh, "fresh_asset.glb")))
check("first finalize: no .prev backup",
      not [f for f in os.listdir(fresh) if f.endswith(".prev")], str(os.listdir(fresh)))
check("first finalize: only baked PNGs remain (documented residual)",
      all(f.endswith(".png") for f in os.listdir(fresh)) and
      bool([f for f in os.listdir(fresh) if f.endswith(".png")]), str(os.listdir(fresh)))

# multi-material low-poly
load("card_twomat.glb")
call("set_material", MARBLE)
twomat = finalize("arm_twomat", detail="card_high.glb", res=256)
check("multi-material finalize", "error" not in twomat, str(twomat)[:160])
check("multi-material detail statistics", (twomat.get("detail") or {}).get("coverage_texels", 0) > 0,
      str(twomat.get("detail")))

# --- optional slow arm: full-resolution transfer ----------------------------
if "--slow" in sys.argv:
    load()
    call("set_material", MARBLE)
    big = finalize("arm_2048", detail="card_high.glb", res=2048)
    check("2048 detail finalize", "error" not in big, str(big)[:160])
    check("2048 detail statistics", (big.get("detail") or {}).get("coverage_texels", 0) > 0,
          str(big.get("detail")))
    check("2048 normal map is 2048x2048",
          png_size(normal_of(big) or os.path.join(exports, "arm_2048_normal.png")) == (2048, 2048),
          str(png_size(normal_of(big) or os.path.join(exports, "arm_2048_normal.png"))))
    check("2048 GLB keeps one object at 320 tris", big.get("triangles") == 320,
          str(big.get("triangles")))

# --- backward compatibility and determinism ---------------------------------
load()
call("set_material", MARBLE)
plain = finalize("arm_determinism")
hash_a = (sha(normal_of(plain) or "/dev/null"), sha(glb_of(plain) or "/dev/null"))
check("no-detail matches the marble baseline", hash_a[0] == h_marble, str(hash_a[0]))

load()
call("set_material", MARBLE)
detail_a = finalize("arm_det_a", detail="card_high.glb")
det_a = sha(normal_of(detail_a) or "/dev/null")

stop_worker()
start_worker()
load()
call("set_material", MARBLE)
plain2 = finalize("arm_determinism")
hash_b = (sha(normal_of(plain2) or "/dev/null"), sha(glb_of(plain2) or "/dev/null"))
check("no-detail export byte-identical across processes", hash_a == hash_b,
      "%s vs %s" % (hash_a, hash_b))

load()
call("set_material", MARBLE)
detail_b = finalize("arm_det_b", detail="card_high.glb")
det_b = sha(normal_of(detail_b) or "/dev/null")
check("detail normal byte-identical across processes", det_a == det_b,
      "%s vs %s" % (det_a[:24], det_b[:24]))

stop_worker()
print("\n%d failure(s)" % len(failures))
if failures:
    print("FAILED: " + ", ".join(failures))
    sys.exit(1)
print("detail_transfer_test: all checks passed")
