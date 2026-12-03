"""Metallic albedo bakes its base colour (not black), and non-metal albedo keeps its colour space."""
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
    """Per-channel and luminance percentiles over the atlas.

    Empty atlas regions bake to black, so percentiles describe the covered islands
    while `coverage` reports how much of the image was actually baked.
    """
    data = open(path, "rb").read()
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
    rs, gs, bs, lum = [], [], [], []
    covered = 0
    for r in rows:
        for x in range(0, stride, bpp):
            rs.append(r[x])
            gs.append(r[x + 1])
            bs.append(r[x + 2])
            value = 0.2126 * r[x] + 0.7152 * r[x + 1] + 0.0722 * r[x + 2]
            lum.append(value)
            if value > 2:
                covered += 1
    rs.sort()
    gs.sort()
    bs.sort()
    lum.sort()
    n = len(lum)

    def pct(values, q):
        return values[min(n - 1, int(n * q))]

    return {
        "r95": pct(rs, 0.95), "g95": pct(gs, 0.95), "b95": pct(bs, 0.95),
        "p95": pct(lum, 0.95), "max": lum[-1], "mean": sum(lum) / n,
        "coverage": covered / n,
    }


def bake(tag, builder, material):
    built = call("build", {"name": tag, "join": True,
                           "recipe": {"node": {"builder": builder, "size": [1, 1, 1],
                                               "material": material}}})
    if "error" in built:
        return {"error": built["error"]}
    out = tempfile.mkdtemp(prefix=f"u3d-{tag}-")
    fin = call("finalize", {"name": tag, "channels": ["albedo", "metallic"],
                            "texture_resolution": 128, "triangle_budget": 8000,
                            "lods": None, "dir": out})
    if "error" in fin:
        return {"error": fin["error"]}
    tex = fin["textures"]
    return {"albedo": png_stats(tex["albedo"]), "metallic": png_stats(tex["metallic"])}


print("ping:", call("ping")["blender"])

# A metal has no diffuse lobe, so the old DIFFUSE colour pass baked this to pure black.
gold = bake("gold_probe", "sphere",
            {"name": "gold_mat", "color": [0.95, 0.75, 0.25], "metallic": 1.0,
             "roughness": 0.25})
check("metallic asset bakes", "error" not in gold, str(gold)[:160])
if "error" not in gold:
    a = gold["albedo"]
    print(f"    gold albedo p95 rgb=({a['r95']:.0f},{a['g95']:.0f},{a['b95']:.0f}) "
          f"coverage={a['coverage'] * 100:.0f}%")
    check("metallic albedo is no longer black (p95 >= 200)", a["p95"] >= 200,
          f"p95={a['p95']:.0f} (was 0 before the emission bake)")
    check("metallic albedo carries the base colour", a["r95"] >= 220 and a["g95"] >= 195
          and a["b95"] >= 120, f"({a['r95']:.0f},{a['g95']:.0f},{a['b95']:.0f})")
    check("metallic albedo keeps its warm hue (r > g > b)",
          a["r95"] > a["g95"] > a["b95"],
          f"({a['r95']:.0f},{a['g95']:.0f},{a['b95']:.0f})")
    m = gold["metallic"]
    check("metallic channel bakes near 1.0", m["p95"] >= 250, f"p95={m['p95']:.0f}")

# Colour-space guard: linear 0.5/0.33/0.18 encodes to about 188/157/120 in sRGB.
wood = bake("wood_probe", "box",
            {"name": "wood_mat", "color": [0.5, 0.33, 0.18], "roughness": 0.7,
             "texture": "wood_grain", "tex_scale": 2.4, "tex_seed": 4})
check("non-metal asset bakes", "error" not in wood, str(wood)[:160])
if "error" not in wood:
    a = wood["albedo"]
    print(f"    wood albedo p95 rgb=({a['r95']:.0f},{a['g95']:.0f},{a['b95']:.0f}) "
          f"coverage={a['coverage'] * 100:.0f}%")
    for channel, expected in (("r95", 188), ("g95", 157), ("b95", 120)):
        check(f"non-metal albedo {channel} keeps its colour space (±25)",
              abs(a[channel] - expected) <= 25, f"{a[channel]:.0f} vs ~{expected}")
    check("non-metal albedo is textured, not flat white", a["max"] - a["mean"] > 5,
          f"mean={a['mean']:.0f} max={a['max']:.0f}")
    check("non-metal metallic channel stays dark", wood["metallic"]["p95"] <= 40,
          f"p95={wood['metallic']['p95']:.0f}")

proc.terminate()
print()
if failures:
    print(f"METAL BAKE TEST FAILED ({len(failures)}):")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("METAL BAKE TEST OK")
