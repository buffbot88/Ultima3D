"""Builder sweep: every registered builder must register its objects so the rest of the
pipeline can see them, not just the build result.

Curve-authored builders (`pipe`, `curve`) used to create CURVE objects that the MESH-only
manifest diff ignored, so build reported a scene while inspect raised "no asset in scene"
and validate raised "nothing to validate".
"""
# Every builder must also pass validate_asset on its own: bmesh-authored builders used to
# arrive with no UV layer, and composite builders that stack boxes face-to-face (stairs) used
# to report duplicate vertices. Both are repaired when the asset is normalized after assembly.
import json
import os
import subprocess
import sys

BLENDER = os.environ.get(
    "ULTIMA3D_BLENDER",
    r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe")
WORKER = os.path.join(os.path.dirname(__file__), "..", "blender", "worker.py")

# Keep in sync with BUILDERS in blender/worker.py.
BUILDERS = ["box", "rounded_box", "cylinder", "tapered_cylinder", "sphere", "torus",
            "arch", "panel", "pipe", "curve", "extrusion", "lathe", "loft", "rock", "beam",
            "barrel", "crate", "roof", "window", "door", "stairs", "column", "wall",
            "fence", "tree", "foliage_cluster", "weapon_blade", "weapon_handle", "text",
            "terrain", "scatter", "skydome", "stone_kerb", "flower_bed", "courier_statue", "bench", "lantern_post"]

# Builders whose geometry arguments have no usable default.
REQUIRED_ARGS = {
    "pipe": {"path": [[0, 0, 0], [0, 0, 1], [0.5, 0, 1.5]]},
    "curve": {"points": [[0, 0, 0], [0.5, 0.2, 0.5], [1, 0, 1]]},
    "extrusion": {"profile2d": [[0, 0], [1, 0], [1, 0.4], [0, 0.4]]},
    "loft": {"sections": [
        {"center": [0, 0, 0], "profile": [[-0.2, -0.15], [0.2, -0.15], [0.2, 0.15], [-0.2, 0.15]]},
        {"center": [0, 0, 0.5], "profile": [[-0.12, -0.1], [0.12, -0.1], [0.12, 0.1], [-0.12, 0.1]]}]},
    "lathe": {"profile2d": [[0.15, 0], [0.4, 0.1], [0.3, 0.5]], "segments": 16},
    "beam": {"start": [0, 0, 0], "end": [1, 1, 1]},
}

MATERIAL = {"name": "steel", "color": [0.5, 0.5, 0.55], "roughness": 0.4, "metallic": 0.8}

# Builders that cannot stand alone: scatter needs a source + terrain node built
# earlier in the same recipe; skydome is scene backdrop and registers no asset
# objects by design. Each maps to (recipe, expected "node" object count).
COMPOUND = {
    "scatter": ({"src": {"builder": "box", "size": [1, 1, 1]},
                 "ground": {"builder": "terrain", "size": [12, 12], "segments": 16},
                 "node": {"builder": "scatter", "source": "src", "terrain": "ground",
                           "count": 4, "seed": 2, "material": MATERIAL}}, 4),
    "skydome": ({"src": {"builder": "box", "size": [1, 1, 1], "material": MATERIAL},
                 "node": {"builder": "skydome", "radius": 60}}, 0),
}

proc = subprocess.Popen(
    [BLENDER, "--background", "--factory-startup", "--python", WORKER],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    text=True, encoding="utf-8", bufsize=1,
)

_id = 0


def call(op, params=None):
    global _id
    _id += 1
    proc.stdin.write(json.dumps({"id": _id, "op": op, "params": params or {}}) + "\n")
    proc.stdin.flush()
    while True:
        line = proc.stdout.readline()
        if not line:
            print("WORKER DIED")
            sys.exit(1)
        line = line.strip()
        if not line.startswith("@JSON@"):
            continue  # Blender log noise
        resp = json.loads(line[len("@JSON@"):])
        if resp.get("id") != _id:
            continue
        if not resp.get("ok"):
            return {"error": resp["error"]}
        return resp["result"]


print("ping:", call("ping")["blender"])

failures = []
for builder in BUILDERS:
    spec = {"builder": builder, "material": MATERIAL, **REQUIRED_ARGS.get(builder, {})}
    expected = None
    if builder in COMPOUND:
        recipe, expected = COMPOUND[builder]
    else:
        recipe = {"node": spec}
    built = call("build", {"recipe": recipe, "name": builder, "join": True})
    if "error" in built:
        failures.append((builder, f"build: {built['error']}"))
        continue
    registered = built["manifest"]["objects"]["node"]
    if expected is not None:
        if len(registered) != expected:
            failures.append((builder, f"expected {expected} node objects, got {len(registered)}"))
            continue
    elif not registered:
        failures.append((builder, "registered no objects in the manifest"))
        continue
    # The bug this guards: the node built, but the mesh-only manifest diff missed it,
    # leaving inspect/validate with nothing to act on.
    inspected = call("inspect", {})
    if "error" in inspected:
        failures.append((builder, f"inspect: {inspected['error']}"))
        continue
    # inspect reports the joined asset (one object, renamed to the asset name); the
    # manifest keeps the pre-join node names. Both must be non-empty.
    if inspected["object_count"] < 1 or inspected["triangles"] < 1:
        failures.append((builder, f"inspect sees no geometry: {inspected}"))
        continue
    validated = call("validate", {"triangle_budget": 8000})
    if "error" in validated:
        failures.append((builder, f"validate: {validated['error']}"))
        continue
    failed_checks = [c["check"] for c in validated["checks"] if not c["pass"]]
    if failed_checks:
        failures.append((builder, f"validate failed: {failed_checks}"))
        continue
    print(f"  [ok] {builder:16s} objects={len(registered)} tris={inspected['triangles']}")

print("\nextrusion bevel / subdivision:")
PROFILE = [[0, 0], [0.62, 0], [0.62, 0.34], [0.3, 0.5], [0.12, 0.44], [0, 0.36]]


def extrusion(name, **extra):
    return call("build", {"recipe": {"node": {"builder": "extrusion", "profile2d": PROFILE,
                                              "depth": 0.22, "material": MATERIAL, **extra}},
                          "name": name, "join": True})


def failures_for(label, built, budget=8000):
    """Validate the current asset and return the failed check names."""
    if "error" in built:
        failures.append((label, f"build: {built['error']}"))
        return None
    validated = call("validate", {"triangle_budget": budget})
    if "error" in validated:
        failures.append((label, f"validate: {validated['error']}"))
        return None
    return [c["check"] for c in validated["checks"] if not c["pass"]]


flat = extrusion("ext_flat")
flat_tris = flat.get("triangles", 0)
bad = failures_for("extrusion-flat", flat)
if bad:
    failures.append(("extrusion-flat", f"validate failed: {bad}"))

bev = extrusion("ext_bevel", bevel=0.02, bevel_segments=3)
if bev.get("ignored_params"):
    failures.append(("extrusion-bevel", f"bevel ignored: {bev['ignored_params']}"))
elif bev.get("triangles", 0) <= flat_tris:
    failures.append(("extrusion-bevel", f"bevel added no geometry ({flat_tris} -> {bev.get('triangles')})"))
else:
    bad = failures_for("extrusion-bevel", bev)
    if bad:
        failures.append(("extrusion-bevel", f"validate failed: {bad}"))
    else:
        print(f"  [ok] bevel  tris {flat_tris} -> {bev['triangles']}")

# An absurd bevel width must be clamped rather than folding the slab.
wide = extrusion("ext_wide", bevel=5.0, bevel_segments=2)
bad = failures_for("extrusion-bevel-clamp", wide)
if bad:
    failures.append(("extrusion-bevel-clamp", f"validate failed: {bad}"))
else:
    print(f"  [ok] bevel clamp (5.0 requested)  tris={wide['triangles']}")

sub = extrusion("ext_sub", bevel=0.02, bevel_segments=2, subdivision=1)
bad = failures_for("extrusion-subdivision", sub, budget=80000)
if bad:
    failures.append(("extrusion-subdivision", f"validate failed: {bad}"))
elif sub.get("triangles", 0) <= flat_tris:
    failures.append(("extrusion-subdivision", "subdivision added no geometry"))
else:
    print(f"  [ok] subdivision 1  tris {flat_tris} -> {sub['triangles']}")

proc.terminate()

if failures:
    print(f"\nBUILDER SWEEP FAILED ({len(failures)}/{len(BUILDERS)}):")
    for builder, why in failures:
        print(f"  - {builder}: {why}")
    sys.exit(1)
print(f"\nBUILDER SWEEP OK ({len(BUILDERS)} builders register, inspect and validate)")
