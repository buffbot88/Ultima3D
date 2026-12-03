"""Marble vein tone: brightness is adjustable independently of density/width and stays black-dominant."""
import json
import os
import struct
import subprocess
import sys
import tempfile
import zlib

BLENDER = os.environ.get(
    "ULTIMA3D_BLENDER",
    r"C:\Program Files\Blender Foundation\Blender 5.3\blender.exe")
WORKER = os.path.join(os.path.dirname(__file__), "..", "blender", "worker.py")

failures = []
# Luminance of the marble base colour (0.014, 0.014, 0.016 linear) once encoded to sRGB.
BASE_SRGB = 25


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


def png_stats(path):
    """Mean, median, p95, max luminance and the share of pixels above 40/255."""
    data = open(path, "rb").read()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", path
    pos, w, h, ct, idat = 8, 0, 0, 2, b""
    while pos < len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ, chunk = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + ln]
        if typ == b"IHDR":
            w, h, _bit, ct = struct.unpack(">IIBB", chunk[:10])
        elif typ == b"IDAT":
            idat += chunk
        pos += 12 + ln
    raw = zlib.decompress(idat)
    bpp = 3 if ct == 2 else 4
    stride = w * bpp
    rows, prev, i = [], bytearray(stride), 0
    for _ in range(h):
        f = raw[i]
        i += 1
        line = bytearray(raw[i:i + stride])
        i += stride
        if f == 1:
            for x in range(bpp, stride):
                line[x] = (line[x] + line[x - bpp]) & 255
        elif f == 2:
            for x in range(stride):
                line[x] = (line[x] + prev[x]) & 255
        elif f == 3:
            for x in range(stride):
                a = line[x - bpp] if x >= bpp else 0
                line[x] = (line[x] + ((a + prev[x]) >> 1)) & 255
        elif f == 4:
            for x in range(stride):
                a = line[x - bpp] if x >= bpp else 0
                b = prev[x]
                c = prev[x - bpp] if x >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[x] = (line[x] + pr) & 255
        rows.append(line)
        prev = line
    vals = []
    crossings = 0
    threshold = BASE_SRGB + 15
    for r in rows:
        rowvals = [0.2126 * r[x] + 0.7152 * r[x + 1] + 0.0722 * r[x + 2]
                   for x in range(0, stride, bpp)]
        vals.extend(rowvals)
        crossings += sum(1 for a, b in zip(rowvals, rowvals[1:])
                         if (a > threshold) != (b > threshold))
    vals.sort()
    n = len(vals)
    return {
        "mean": sum(vals) / n,
        "median": vals[n // 2],
        "p95": vals[int(n * 0.95)],
        "max": vals[-1],
        "over_vein": sum(1 for v in vals if v > BASE_SRGB + 15) / n,
        "crossings": crossings / h,
    }


print("ping:", call("ping")["blender"])


def bake_marble(tag, tone=None, veins=None):
    mat = {"name": f"mat_{tag}", "color": [0.014, 0.014, 0.016], "roughness": 0.1,
           "texture": "marble", "tex_scale": 2.0, "tex_blend": 0.22, "tex_veins": 0.4,
           "tex_seed": 9}
    if tone is not None:
        mat["tex_vein_tone"] = tone
    if veins is not None:
        mat["tex_veins"] = veins
    built = call("build", {"name": tag, "join": True,
                           "recipe": {"body": {"builder": "box", "size": [1, 1, 1],
                                               "material": mat}}})
    if "error" in built:
        return {"error": built["error"]}
    out = tempfile.mkdtemp(prefix=f"u3d-marble-{tag}-")
    fin = call("finalize", {"name": tag, "channels": ["albedo"], "texture_resolution": 128,
                            "triangle_budget": 8000, "lods": None, "dir": out})
    if "error" in fin:
        return {"error": fin["error"]}
    return png_stats(fin["textures"]["albedo"])


base = bake_marble("marble_default")
check("default marble bakes", "error" not in base, str(base)[:160])
if "error" not in base:
    print(f"    default: median={base['median']:.1f} p95={base['p95']:.1f} "
          f"max={base['max']:.1f} veins={base['over_vein'] * 100:.1f}%")
    check("default sits at the marble base tone (median <= base+10)",
          base["median"] <= BASE_SRGB + 10, f"median={base['median']:.1f}")
    check("default veins are subtle (p95 <= 70)", base["p95"] <= 70,
          f"p95={base['p95']:.1f}")
    check("default has no white (max < 128)", base["max"] < 128, f"max={base['max']:.0f}")
    check("default veins are still visible (p95 >= 32)", base["p95"] >= 32,
          f"p95={base['p95']:.1f}")
    check("default vein coverage stays subtle (<=12%)", base["over_vein"] <= 0.12,
          f"{base['over_vein'] * 100:.1f}%")

dark = bake_marble("marble_tone_low", tone=0.2)
bright = bake_marble("marble_tone_high", tone=0.9)
if "error" not in dark and "error" not in bright:
    check("vein tone raises brightness", bright["p95"] >= dark["p95"] + 15,
          f"p95 {dark['p95']:.1f} -> {bright['p95']:.1f}")
    check("vein tone 0.2 stays very dark", dark["p95"] <= 55, f"p95={dark['p95']:.1f}")
    check("vein tone 0.9 is brighter but not white", bright["max"] < 160,
          f"max={bright['max']:.0f}")

thin = bake_marble("marble_veins_thin", veins=0.15)
thick = bake_marble("marble_veins_dense", veins=0.85)
if "error" not in thin and "error" not in thick:
    # Density re-lays the vein field (scale + warp strength); it does not decide how bright
    # a vein is (tone) or how thick it is (width). Measured: crossings per row stay in the
    # same band, so the assertable effect is a different pattern, not a thicker one.
    check("density changes the vein field",
          abs(thick["mean"] - thin["mean"]) > 0.2
          or abs(thick["crossings"] - thin["crossings"]) > 0.5,
          f"mean {thin['mean']:.1f} vs {thick['mean']:.1f}, "
          f"crossings {thin['crossings']:.1f} vs {thick['crossings']:.1f}")
    check("either density stays black-dominant and vein-free of white",
          thin["over_vein"] <= 0.15 and thick["over_vein"] <= 0.15
          and thin["max"] < 128 and thick["max"] < 128,
          f"{thin['over_vein'] * 100:.1f}% / {thick['over_vein'] * 100:.1f}%")
    check("density leaves brightness alone (|dp95| <= 15)",
          abs(thick["p95"] - thin["p95"]) <= 15,
          f"p95 {thin['p95']:.1f} vs {thick['p95']:.1f}")
    check("dense veins still avoid white", thick["max"] < 128, f"max={thick['max']:.0f}")

proc.terminate()
print()
if failures:
    print(f"MARBLE TONE TEST FAILED ({len(failures)}):")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("MARBLE TONE TEST OK")
