"""Exported normals must be smooth: split normals are the pawn's faceting cause, not triangle count."""
import json
import math
import os
import struct
import subprocess
import sys
import tempfile

BLENDER = os.environ.get(
    "ULTIMA3D_BLENDER",
    r"C:\Program Files\Blender Foundation\Blender 5.3\blender.exe")
WORKER = os.path.join(os.path.dirname(__file__), "..", "blender", "worker.py")

failures = []


def check(label, cond, detail=""):
    print(f"  [{'ok' if cond else 'FAIL'}] {label} {detail}")
    if not cond:
        failures.append(label)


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
            continue
        resp = json.loads(line[len("@JSON@"):])
        if resp.get("id") != _id:
            continue
        if not resp.get("ok"):
            return {"error": resp["error"]}
        return resp["result"]


def read_glb(path):
    data = open(path, "rb").read()
    clen = struct.unpack("<I", data[12:16])[0]
    return json.loads(data[20:20 + clen])


def accessor(glb, blob, index):
    acc = glb["accessors"][index]
    view = glb["bufferViews"][acc["bufferView"]]
    off = view.get("byteOffset", 0) + acc.get("byteOffset", 0)
    comps = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}[acc["type"]]
    fmt = {5126: "f", 5123: "H", 5125: "I", 5121: "B"}[acc["componentType"]]
    size = struct.calcsize(fmt)
    stride = view.get("byteStride") or size * comps
    return [struct.unpack_from("<" + fmt * comps, blob, off + k * stride)
            for k in range(acc["count"])]


def normal_report(path):
    """Share of shared positions whose corner normals disagree, plus the triangle count."""
    glb = read_glb(path)
    bin_off = 20 + struct.unpack("<I", open(path, "rb").read()[12:16])[0] + 8
    blob = open(path, "rb").read()[bin_off:]
    prim = glb["meshes"][0]["primitives"][0]
    pos = accessor(glb, blob, prim["attributes"]["POSITION"])
    nrm = accessor(glb, blob, prim["attributes"]["NORMAL"])
    groups = {}
    for i, p in enumerate(pos):
        groups.setdefault(tuple(round(c, 5) for c in p), []).append(i)
    shared = 0
    bad = 0
    for idxs in groups.values():
        if len(idxs) < 2:
            continue
        shared += 1
        base = nrm[idxs[0]]
        for i in idxs[1:]:
            dot = max(-1.0, min(1.0, sum(a * b for a, b in zip(base, nrm[i]))))
            if math.degrees(math.acos(dot)) > 5.0:
                bad += 1
                break
    tris = len(accessor(glb, blob, prim["indices"])) // 3 if "indices" in prim else len(pos) // 3
    return {"shared": shared, "split": bad, "tris": tris,
            "ratio": (bad / shared) if shared else 0.0}


print("ping:", call("ping")["blender"])

CASES = {
    "sphere_smooth": {"sphere": {"builder": "sphere", "segments": 32, "radius": 0.5,
                                 "location": [0, 0, 0.5]}},
    # The pawn's own path: an extruded profile with bevel + subdivision (the case that
    # exported flat-shaded facets even though the builder asked for smooth shading).
    "extrusion_smooth": {"body": {"builder": "extrusion", "bevel": 0.04,
                                  "bevel_segments": 2, "subdivision": 2, "smooth": True,
                                  "depth": 0.18, "location": [0, 0, 0.5],
                                  "profile2d": [[0.0, 0.0], [0.22, 0.0], [0.26, 0.5],
                                                [0.14, 0.62], [0.0, 0.62]]}},
}

for tag, recipe in CASES.items():
    built = call("build", {"name": tag, "join": True, "recipe": recipe})
    check(f"{tag} builds", "error" not in built, str(built)[:160])
    if "error" in built:
        continue
    inspected = call("inspect", {})
    built_tris = inspected.get("triangles")
    out = tempfile.mkdtemp(prefix=f"u3d-{tag}-")
    fin = call("finalize", {"name": tag, "channels": [], "bake": False,
                            "triangle_budget": 20000, "lods": None, "dir": out})
    check(f"{tag} finalizes", "error" not in fin, str(fin)[:160])
    if "error" in fin:
        continue
    path = (fin.get("files") or {}).get("main")
    check(f"{tag} glb on disk", bool(path) and os.path.isfile(path), str(path))
    if not path or not os.path.isfile(path):
        continue
    rep = normal_report(path)
    print(f"    {tag}: tris={rep['tris']} shared_positions={rep['shared']} "
          f"split={rep['split']} ratio={rep['ratio'] * 100:.1f}%")
    check(f"{tag} keeps its triangle count (no resolution change)", rep["tris"] == built_tris,
          f"{rep['tris']} vs {built_tris}")
    check(f"{tag} exports smooth normals (<=5% of shared positions split)",
          rep["ratio"] <= 0.05, f"{rep['ratio'] * 100:.1f}%")
    check(f"{tag} actually shares vertices", rep["shared"] > 0, f"shared={rep['shared']}")

proc.terminate()
print()
if failures:
    print(f"SHADING TEST FAILED ({len(failures)}):")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("SHADING TEST OK")
