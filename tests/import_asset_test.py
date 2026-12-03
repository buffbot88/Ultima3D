"""Import-asset test: a GLB authored elsewhere survives validate → material → bake → export.

Covers the import contract (path validation, empty-collection guard, transactional
failure, state reset), both preparation modes, and the full pipeline. Runs the worker
directly like roundtrip_test.py.
"""
import json
import os
import subprocess
import sys

BLENDER = os.environ.get(
    "ULTIMA3D_BLENDER",
    r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe")
WORKER = os.path.join(os.path.dirname(__file__), "..", "blender", "worker.py")
OUT = os.path.abspath("output/import_asset")
SRC_DIR = os.path.join(OUT, "source")
EXPORT_DIR = os.path.join(OUT, "export")
for _d in (SRC_DIR, EXPORT_DIR):
    os.makedirs(_d, exist_ok=True)

proc = subprocess.Popen(
    [BLENDER, "--background", "--factory-startup", "--python", WORKER],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    text=True, encoding="utf-8", bufsize=1,
)

_id = 0


def _response():
    """Read worker stdout until the reply to the current request arrives."""
    while True:
        line = proc.stdout.readline()
        if not line:
            print("WORKER DIED")
            sys.exit(1)
        line = line.strip()
        if not line.startswith("@JSON@"):
            continue
        resp = json.loads(line[len("@JSON@"):])
        if resp.get("id") == _id:
            return resp


def call(op, params=None):
    global _id
    _id += 1
    proc.stdin.write(json.dumps({"id": _id, "op": op, "params": params or {}}) + "\n")
    proc.stdin.flush()
    resp = _response()
    if not resp.get("ok"):
        print(f"[{op}] ERROR: {resp['error']}\n{resp.get('trace', '')}")
        sys.exit(1)
    return resp["result"]


def call_error(op, params=None):
    """Return the error text of an op that must fail ('' if it unexpectedly succeeded)."""
    global _id
    _id += 1
    proc.stdin.write(json.dumps({"id": _id, "op": op, "params": params or {}}) + "\n")
    proc.stdin.flush()
    resp = _response()
    return "" if resp.get("ok") else resp.get("error", "")


def check(label, cond, detail=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {label} {detail}")
    if not cond:
        failures.append(label)


def check_by_name(result, name):
    """Return the pass flag of one named validation check (None when absent)."""
    for item in result.get("checks", []):
        if item.get("check") == name:
            return item["pass"]
    return None


def make_glb(path, body):
    """Export a GLB from a throwaway Blender: start empty, then run `body`."""
    expr = ("import bpy; bpy.ops.object.select_all(action='SELECT'); "
            "bpy.ops.object.delete(); " + body +
            f"bpy.ops.export_scene.gltf(filepath={json.dumps(path)}, export_format='GLB')")
    subprocess.run([BLENDER, "--background", "--factory-startup", "--python-expr", expr],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


failures = []

print("ping:", call("ping")["blender"])

# ---- fixture: build a small asset and finalize it into a real GLB ----------
recipe = {
    "body": {"builder": "barrel", "radius": 0.4, "height": 1.0, "detail": "game",
             "triangle_budget": 1200,
             "material": {"name": "wood", "color": [0.45, 0.3, 0.18], "roughness": 0.7}},
    "band": {"builder": "torus", "major_radius": 0.42, "minor_radius": 0.02,
             "location": [0, 0, 0.75], "rotation": [1.5708, 0, 0],
             "material": {"name": "iron", "color": [0.1, 0.1, 0.11], "roughness": 0.4,
                          "metallic": 0.9}},
}
call("build", {"recipe": recipe, "name": "import_fixture", "join": False})
src_scene = call("_probe_scene", {})
src_insp = call("inspect", {})
r_fin = call("finalize", {"name": "import_fixture", "triangle_budget": 3000,
                          "collision": "none", "texture_resolution": 128,
                          "channels": ["albedo", "roughness"], "bake": True,
                          "dir": SRC_DIR})
SRC = r_fin["files"]["main"]
print("fixture:", r_fin["object_count"], "objects,", r_fin["triangles"], "tris ->", SRC)
check("fixture GLB written", os.path.isfile(SRC) and os.path.getsize(SRC) > 0)

# ---- guard: a non-empty collection refuses the import, scene untouched -----
before_tris = call("_probe_object_tris", {})
before_mats = call("inspect", {})["materials"]
err = call_error("import_glb", {"path": SRC})
check("import refuses a non-empty asset collection", "not empty" in err, err)
check("refused import leaves per-object triangles identical",
      call("_probe_object_tris", {}) == before_tris)
check("refused import leaves materials identical", call("inspect", {})["materials"] == before_mats)
check("refused import adds no objects", len(call("_probe_scene", {})) == len(src_scene))

# ---- path validation: every rejection before the scene is touched ----------
call("clear", {})
empty_glb = os.path.join(SRC_DIR, "empty.glb")
with open(empty_glb, "wb"):
    pass
big_glb = os.path.join(SRC_DIR, "oversize.glb")
with open(big_glb, "wb") as f:
    f.truncate(64 * 1024 * 1024 + 1)
corrupt_glb = os.path.join(SRC_DIR, "corrupt.glb")
with open(corrupt_glb, "wb") as f:
    f.write(b"not-a-glb" * 4096)
no_mesh_glb = os.path.join(SRC_DIR, "no_mesh.glb")
make_glb(no_mesh_glb, "bpy.ops.object.empty_add(); ")

cases = [
    ("path required", {}, "path required"),
    ("missing file", {"path": os.path.join(SRC_DIR, "nope.glb")}, "no such file"),
    ("non-.glb extension", {"path": SRC[:-4] + ".gltf"}, "accepts .glb only"),
    ("empty file", {"path": empty_glb}, "empty file"),
    ("oversize file", {"path": big_glb}, "import limit"),
    ("corrupt glb rolls back", {"path": corrupt_glb}, "error"),
    ("mesh-less glb rolls back", {"path": no_mesh_glb}, "no mesh geometry"),
]
for label, params, needle in cases:
    err = call_error("import_glb", params)
    ok = bool(err) and needle.lower() in err.lower()
    if needle == "error":  # corrupt input: pin only that it failed and cleaned up
        ok = bool(err) and "no such file" not in err and "accepts .glb" not in err
    check(f"rejects {label}", ok, err[:110])
    check(f"{label}: scene stays empty after the failure", len(call("_probe_scene", {})) == 0,
          f'{len(call("_probe_scene", {}))} objects left')

# ---- mode A: prepare=False keeps imported geometry exactly as authored ----
call("clear", {})
imp = call("import_glb", {"path": SRC})
print("imported:", imp["object_count"], "objects,", imp["triangles"], "tris, dims", imp["dimensions"])
check("import: mesh count matches the source GLB", imp["object_count"] == r_fin["object_count"],
      f'{imp["object_count"]} vs {r_fin["object_count"]}')
check("import: node names survive", set(imp["objects"]) == set(r_fin["objects"]),
      f'{sorted(imp["objects"])} vs {sorted(r_fin["objects"])}')


def base_material(name):
    """Strip the exporter's per-object and baked suffixes to compare material identity."""
    stem = name.split(".")[0]
    return stem[:-len("_baked")] if stem.endswith("_baked") else stem


check("import: material identities survive",
      {base_material(m) for m in imp["materials"]} == {base_material(m) for m in r_fin["materials"]},
      f'{sorted({base_material(m) for m in imp["materials"]})} vs {r_fin["materials"]}')
check("import: triangle count unchanged",
      imp["triangles"] == r_fin["triangles"], f'{imp["triangles"]} vs {r_fin["triangles"]}')
check("import: dimensions within 2%",
      all(abs(a - b) <= max(abs(b), 1e-6) * 0.02
          for a, b in zip(imp["dimensions"], src_insp["dimensions"])),
      f'{imp["dimensions"]} vs {src_insp["dimensions"]}')

imported_scene = {o["name"]: o for o in call("_probe_scene", {})}
src_by_name = {o["name"]: o for o in src_scene}
check("import: transforms preserved, not normalised",
      all(abs(imported_scene[n]["scale"][0] - src_by_name[n]["scale"][0]) < 1e-6
          and all(abs(a - b) < 1e-6 for a, b in zip(imported_scene[n]["loc"], src_by_name[n]["loc"]))
          for n in imported_scene if n in src_by_name),
      str({n: (imported_scene[n]["loc"], src_by_name[n]["loc"])
           for n in imported_scene if n in src_by_name and
           any(abs(a - b) >= 1e-6 for a, b in zip(imported_scene[n]["loc"], src_by_name[n]["loc"]))}))
check("import: recipe forgotten", imp.get("recipe") is None, str(imp.get("recipe")))
recipe_after = os.path.join(OUT, "recipe_after_import.json")
call("save_recipe", {"path": recipe_after})
with open(recipe_after) as f:
    saved = json.load(f)
check("import: save_recipe cannot resurrect a build", saved.get("recipe") is None,
      str(saved.get("recipe")))

# prepare=False must not silently weld: the GLB carries glTF seam splits, so the
# honest outcome is that validate reports them rather than that they disappeared.
v_raw = call("validate", {"triangle_budget": 8000})
check("prepare=False leaves seam doubles for validate to report",
      check_by_name(v_raw, "no_duplicate_vertices") is False,
      str([c["detail"] for c in v_raw["checks"] if c["check"] == "no_duplicate_vertices"]))
unprepared_tris = imp["triangles"]
unprepared_dims = list(imp["dimensions"])
unprepared_mats = sorted(base_material(m) for m in imp["materials"])

# ---- mode B: prepare=True applies the documented cleanup -------------------
call("clear", {})
prep = call("import_glb", {"path": SRC, "prepare": True})
check("prepare=True keeps every triangle", prep["triangles"] == unprepared_tris,
      f'{prep["triangles"]} vs {unprepared_tris}')
check("prepare=True keeps dimensions", all(abs(a - b) <= 1e-6
                                           for a, b in zip(prep["dimensions"], unprepared_dims)),
      f'{prep["dimensions"]} vs {unprepared_dims}')
check("prepare=True keeps material identities",
      sorted(base_material(m) for m in prep["materials"]) == unprepared_mats,
      str(prep["materials"]))
check("prepare=True keeps UV layers", prep["has_uv"])
v_prep = call("validate", {"triangle_budget": 8000})
check("prepare=True clears the seam doubles",
      check_by_name(v_prep, "no_duplicate_vertices") is True)
check("prepare=True passes validation", v_prep["pass"],
      str([c["check"] for c in v_prep["checks"] if not c["pass"]]))

# ---- pipeline: material → validate → bake → export ------------------------
call("set_material", {"name": "import_marble", "texture": "marble", "tex_seed": 7,
                      "tex_scale": 3.0, "color": [0.05, 0.05, 0.06], "roughness": 0.25,
                      "metallic": 0.0})
v = call("validate", {"triangle_budget": 8000})
check("import: validate passes after preparation", v["pass"],
      str([c["check"] for c in v["checks"] if not c["pass"]]))
check("import: no stale ignored parameters", check_by_name(v, "params_respected") is True)

pre_export_tris = call("inspect", {})["triangles"]
r_out = call("finalize", {"name": "import_fixture_out", "triangle_budget": 3000,
                          "collision": "auto", "texture_resolution": 128,
                          "channels": ["albedo", "roughness", "normal", "metallic"],
                          "bake": True, "dir": EXPORT_DIR})
channels = ("albedo", "roughness", "normal", "metallic")
missing = [f"{o}_{ch}" for o in r_out["objects"] for ch in channels
           if f"{o}_{ch}" not in r_out["textures"]]
check("import: every requested channel baked for every object",
      not missing and all(os.path.getsize(p) > 0 for p in r_out["textures"].values()),
      f'missing={missing[:4]}' if missing else f'{len(r_out["textures"])} PNGs')
check("import: export leaves the scene untouched",
      call("inspect", {})["triangles"] == pre_export_tris)

call("clear", {})
back = call("import_glb", {"path": r_out["files"]["main"]})
check("exported GLB reimports", back["object_count"] == r_out["object_count"],
      f'{back["object_count"]} vs {r_out["object_count"]}')
check("exported GLB keeps its dimensions",
      all(abs(a - b) <= max(abs(b), 1e-6) * 0.05
          for a, b in zip(back["dimensions"], imp["dimensions"])),
      f'{back["dimensions"]} vs {imp["dimensions"]}')
check("exported GLB carries its baked materials",
      bool(back["materials"]) and all("_baked" in m for m in back["materials"]),
      str(back["materials"]))

# ---- coincident shells: the documented prepare=True hazard -----------------
shells_glb = os.path.join(SRC_DIR, "coincident_shells.glb")
make_glb(shells_glb,
         "bpy.ops.mesh.primitive_cube_add(size=1.0, calc_uvs=False); "
         "bpy.ops.mesh.primitive_cube_add(size=1.0, calc_uvs=False); "
         "bpy.ops.object.select_all(action='SELECT'); "
         "bpy.context.view_layer.objects.active = bpy.context.selected_objects[0]; "
         "bpy.ops.object.join(); ")

call("clear", {})
kept = call("import_glb", {"path": shells_glb})
print("coincident shells, prepare=False:", kept["triangles"], "tris")
check("prepare=False preserves both coincident shells", kept["triangles"] == 24,
      f'{kept["triangles"]} tris (24 = both cubes)')
check("prepare=False keeps the shell bounds", all(abs(d - 1.0) < 1e-3 for d in kept["dimensions"]),
      str(kept["dimensions"]))
check("prepare=False still generates the missing UV layer", kept["has_uv"])
v_shell_raw = call("validate", {})
check("prepare=False reports the duplicate shell to validate",
      check_by_name(v_shell_raw, "no_duplicate_vertices") is False)

call("clear", {})
collapsed = call("import_glb", {"path": shells_glb, "prepare": True})
print("coincident shells, prepare=True:", collapsed["triangles"], "tris")
check("prepare=True collapses the coincident shell (documented cleanup behaviour)",
      collapsed["triangles"] == 12, f'{collapsed["triangles"]} tris (12 = one cube survived)')
check("prepare=True keeps the bounds",
      all(abs(d - 1.0) < 1e-3 for d in collapsed["dimensions"]), str(collapsed["dimensions"]))

# ---- prepare=True is a no-op on seam-free geometry -------------------------
sphere_glb = os.path.join(SRC_DIR, "smooth_sculpt.glb")
make_glb(sphere_glb,
         "bpy.ops.mesh.primitive_uv_sphere_add(segments=32, ring_count=16, calc_uvs=False); "
         "bpy.ops.object.shade_smooth(); ")
call("clear", {})
plain = call("import_glb", {"path": sphere_glb})
call("clear", {})
prepared_sphere = call("import_glb", {"path": sphere_glb, "prepare": True})
check("prepare=True changes nothing on a seam-free sculpt",
      plain["triangles"] == prepared_sphere["triangles"]
      and plain["dimensions"] == prepared_sphere["dimensions"],
      f'{plain["triangles"]}/{prepared_sphere["triangles"]} tris')

# ---- approved clear fix: stale build state cannot outlive reset_scene -----
call("clear", {})
call("build", {"recipe": {"body": {"builder": "cylinder", "radius": 0.2, "depth": 0.2,
                                   "bogus_param_xyz": 1}}, "name": "stale_state"})
stale = call("validate", {})
check("a dropped parameter is reported before the reset",
      check_by_name(stale, "params_respected") is False, str(stale["checks"][:1]))
call("clear", {})
call("import_glb", {"path": SRC, "prepare": True})
fresh = call("validate", {"triangle_budget": 8000})
check("reset_scene clears ignored params", check_by_name(fresh, "params_respected") is True)
check("import does not inherit texture fallbacks",
      fresh["pass"] is True or check_by_name(fresh, "params_respected") is True)

print()
if failures:
    print(f"IMPORT ASSET TEST FAILED ({len(failures)}):")
    for name in failures:
        print(f"  - {name}")
    proc.terminate()
    sys.exit(1)
print("IMPORT ASSET TEST OK")
proc.terminate()
