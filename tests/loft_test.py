"""Loft builder: cross-section counts, manifold caps, and every rejection path.

A loft is only useful if a bad recipe fails loudly, so each invalid case here asserts
both the failure and its message rather than just "it did not crash".
"""
import json
import os
import subprocess
import sys

BLENDER = os.environ.get(
    "ULTIMA3D_BLENDER",
    r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe")
WORKER = os.path.join(os.path.dirname(__file__), "..", "blender", "worker.py")

proc = subprocess.Popen(
    [BLENDER, "--background", "--factory-startup", "--python", WORKER],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    text=True, encoding="utf-8", bufsize=1,
)

_id = 0
failures = []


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


def check(label, passed, detail=""):
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{f' -- {detail}' if detail else ''}")
    if not passed:
        failures.append(label)


MATERIAL = {"name": "steel", "color": [0.5, 0.5, 0.55], "roughness": 0.4, "metallic": 0.8}
SQUARE = [[-0.15, -0.15], [0.15, -0.15], [0.15, 0.15], [-0.15, 0.15]]
SECTIONS = [
    {"center": [0, 0, 0], "profile": SQUARE, "scale": [1.0, 1.0]},
    {"center": [0, 0, 0.2], "profile": SQUARE, "scale": [0.9, 0.9]},
    {"center": [0.02, 0, 0.4], "profile": SQUARE, "scale": [0.7, 0.5]},
    {"center": [0.05, 0, 0.55], "profile": SQUARE, "scale": [0.4, 0.25]},
]


def build(name, **extra):
    spec = {"builder": "loft", "material": MATERIAL, **extra}
    return call("build", {"recipe": {"node": spec}, "name": name, "join": True})


print("ping:", call("ping")["blender"])

print("\nvalid loft:")
r = build("loft_ok", sections=SECTIONS)
check("builds", "error" not in r, str(r.get("error", "")))
check("reports no ignored parameters", r.get("ignored_params") == {}, f"{r.get('ignored_params')}")
check("reports no warnings", not (r.get("warnings") or []), f"{r.get('warnings')}")
insp = call("inspect", {})
# 3 spans x 4 sides = 12 quads = 24 tris, plus two square caps of 2 tris each = 28.
check("vertex count matches sections x profile points", insp.get("vertices") == 16,
      f"vertices={insp.get('vertices')}")
check("triangle count matches the built topology", insp.get("triangles") == 28,
      f"triangles={insp.get('triangles')}")
dims = insp.get("dimensions") or [0, 0, 0]
check("has volume on all three axes", all(d > 1e-3 for d in dims), f"dimensions={dims}")
v = call("validate", {"triangle_budget": 8000})
failed = [c["check"] for c in v["checks"] if not c["pass"]]
check("validates cleanly", not failed, f"failed={failed}")
check("is manifold with caps on", v["pass"], f"{[c for c in v['checks'] if c['check'] == 'non_manifold_edges']}")

print("\nopen shell:")
r = build("loft_open", sections=SECTIONS, cap_ends=False)
insp = call("inspect", {})
check("cap_ends=False still builds", "error" not in r and insp.get("triangles") == 24,
      f"triangles={insp.get('triangles')}")
v = call("validate", {"triangle_budget": 8000, "allow_non_manifold": False})
failed = [c["check"] for c in v["checks"] if not c["pass"]]
check("uncapped ends are reported as non-manifold", "non_manifold_edges" in failed, f"failed={failed}")

print("\nrejections:")
cases = [
    ("one section", {"sections": [SECTIONS[0]]}, "at least 2"),
    ("mismatched vertex counts",
     {"sections": [SECTIONS[0], dict(SECTIONS[1], profile=SQUARE[:3])]}, "same vertex count"),
    ("degenerate profile",
     {"sections": [dict(SECTIONS[0], profile=[[0, 0], [0, 0], [0, 0], [0, 0]]), SECTIONS[1]]},
     "degenerate"),
    ("zero-length span",
     {"sections": [SECTIONS[0], dict(SECTIONS[1], center=[0, 0, 0])]}, "share a centre"),
    ("shared centre",
     {"sections": [SECTIONS[0], dict(SECTIONS[1], center=[0, 0, 0])]}, "share a centre"),
    # A fold needs an interior section: with two sections there is nothing to fold.
    ("centreline doubling back",
     {"sections": [{"center": [0, 0, 0], "profile": SQUARE},
                   {"center": [0, 0, 0.3], "profile": SQUARE},
                   {"center": [0, 0, 0.2], "profile": SQUARE}]}, "doubles back"),
    ("non-positive scale",
     {"sections": [dict(SECTIONS[0], scale=[0, 1]), SECTIONS[1]]}, "positive"),
    ("profile point that is not a pair",
     {"sections": [dict(SECTIONS[0], profile=[[0, 0, 0], [1, 0], [0, 1]]), SECTIONS[1]]},
     "[u, v]"),
    ("center that is not a triple",
     {"sections": [dict(SECTIONS[0], center=[0, 0]), SECTIONS[1]]}, "[x, y, z]"),
]
for label, params, needle in cases:
    r = build("loft_bad", **params)
    err = str(r.get("error", ""))
    check(f"{label} is rejected with a clear message", needle in err, err[:160])

print("\nunknown parameters still surface through validation:")
r = build("loft_typo", sections=SECTIONS, sectionz=SECTIONS)
ignored = (r.get("ignored_params") or {}).get("node") or {}
check("a misspelled key is reported, not silently dropped",
      ignored.get("ignored") == ["sectionz"], f"{r.get('ignored_params')}")
v = call("validate", {"triangle_budget": 8000})
failed = [c["check"] for c in v["checks"] if not c["pass"]]
check("validate fails params_respected for it", "params_respected" in failed, f"failed={failed}")

proc.terminate()

if failures:
    print(f"\nLOFT TEST FAILED ({len(failures)}):")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("\nLOFT TEST OK")
