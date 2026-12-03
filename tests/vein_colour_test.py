"""Vein colour is independent of stone colour, and raster albedo overrides keep defaults byte-identical."""
import importlib.util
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


def pixels(path):
    """Decoded RGB rows of an 8-bit PNG."""
    data = open(path, "rb").read()
    pos, w, h, ct, idat = 8, 0, 0, 2, b""
    while pos < len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ, chunk = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + ln]
        if typ == b"IHDR":
            w, h, _b, ct = struct.unpack(">IIBB", chunk[:10])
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
        rows.append([tuple(line[x:x + 3]) for x in range(0, stride, bpp)])
        prev = line
    return rows


def lum(px):
    return 0.2126 * px[0] + 0.7152 * px[1] + 0.0722 * px[2]


def bake(tag, material, channels=("albedo",)):
    built = call("build", {"name": tag, "join": True,
                           "recipe": {"body": {"builder": "box", "size": [1, 1, 1],
                                               "material": material}}})
    if "error" in built:
        return {"error": built["error"]}
    out = tempfile.mkdtemp(prefix=f"u3d-{tag}-")
    fin = call("finalize", {"name": tag, "channels": list(channels),
                            "texture_resolution": 128, "triangle_budget": 8000,
                            "lods": None, "dir": out})
    if "error" in fin:
        return {"error": fin["error"]}
    return fin["textures"]


print("ping:", call("ping")["blender"])

BLACK = [0.010, 0.010, 0.012]
GOLD = [0.78, 0.44, 0.10]

# --- black stone with gold veins ------------------------------------------------
stone = bake("black_gold_veins", {
    "name": "black_gold", "color": BLACK, "roughness": 0.1, "metallic": 0.0,
    "texture": "marble", "tex_scale": 2.0, "tex_blend": 0.45, "tex_veins": 0.4,
    "tex_seed": 11, "tex_vein_tone": 0.45, "tex_vein_mix": 0.9,
    "tex_vein_color": [0.55, 0.36, 0.10]})
check("black stone bakes", "error" not in stone, str(stone)[:140])
if "error" not in stone:
    rows = pixels(stone["albedo"])
    flat = [(px, lum(px)) for row in rows for px in row]
    base_lum = sorted(v for _px, v in flat)[int(len(flat) * 0.5)]
    veins = [px for px, v in flat if v > base_lum + 15]
    share = len(veins) / len(flat)
    mr = sum(p[0] for p in veins) / max(1, len(veins))
    mg = sum(p[1] for p in veins) / max(1, len(veins))
    mb = sum(p[2] for p in veins) / max(1, len(veins))
    top = max(v for _px, v in flat)
    core = sum(1 for _px, v in flat if v > base_lum + 0.7 * (top - base_lum)) / len(flat)
    print(f"    base lum {base_lum:.1f}, veins {share * 100:.1f}% (core {core * 100:.1f}%) "
          f"rgb=({mr:.0f},{mg:.0f},{mb:.0f}) top={top:.0f}")
    check("stone stays predominantly black", base_lum <= 30, f"{base_lum:.1f}")
    check("veins are gold-hued (R > G > B, R-B >= 20)", mr > mg > mb and mr - mb >= 20,
          f"rgb=({mr:.0f},{mg:.0f},{mb:.0f})")
    check("gold veins stay restrained (mean R <= 170)", mr <= 170, f"{mr:.0f}")
    # "Visible but not overpowering": most of the surface is stone, and the bright cores
    # stay a small part of it.
    check("vein area stays under 30%", share <= 0.30, f"{share * 100:.1f}%")
    check("bright vein cores stay under 10%", core <= 0.10, f"{core * 100:.1f}%")

# --- gold metal with black veins -------------------------------------------------
metal = bake("gold_black_veins", {
    "name": "gold_black", "color": GOLD, "roughness": 0.22, "metallic": 1.0,
    "texture": "marble", "tex_scale": 2.0, "tex_blend": 0.45, "tex_veins": 0.4,
    "tex_seed": 11, "tex_vein_tone": 1.0, "tex_vein_mix": 1.0,
    "tex_vein_color": [0.008, 0.008, 0.008]}, channels=("albedo", "metallic"))
check("gold metal bakes", "error" not in metal, str(metal)[:140])
if "error" not in metal:
    rows = pixels(metal["albedo"])
    flat = [(px, lum(px)) for row in rows for px in row]
    vals = sorted(v for _px, v in flat)
    base_lum = vals[int(len(vals) * 0.95)]
    dark = [px for px, v in flat if v < base_lum - 60]
    share = len(dark) / len(flat)
    md = sum(lum(p) for p in dark) / max(1, len(dark))
    print(f"    base p95 lum {base_lum:.1f}, black veins {share * 100:.1f}% mean lum {md:.1f}")
    check("gold base is bright metal (p95 >= 150)", base_lum >= 150, f"{base_lum:.1f}")
    check("veins are genuinely black (mean lum <= 40)", md <= 40, f"{md:.1f}")
    check("black vein area stays under 30%", share <= 0.30, f"{share * 100:.1f}%")
    mrows = pixels(metal["metallic"])
    mvals = sorted(lum(px) for row in mrows for px in row)
    check("metallic channel survives the marble chain", mvals[int(len(mvals) * 0.5)] >= 240,
          f"median={mvals[int(len(mvals) * 0.5)]:.0f}")

# --- defaults: omitting the new keys must reproduce the old grey veins -----------
implicit = bake("marble_implicit_default", {
    "name": "m_implicit", "color": BLACK, "roughness": 0.1, "texture": "marble",
    "tex_scale": 2.0, "tex_blend": 0.4, "tex_veins": 0.4, "tex_seed": 11})
explicit = bake("marble_explicit_default", {
    "name": "m_explicit", "color": BLACK, "roughness": 0.1, "texture": "marble",
    "tex_scale": 2.0, "tex_blend": 0.4, "tex_veins": 0.4, "tex_seed": 11,
    "tex_vein_tone": 0.35, "tex_vein_mix": 0.45, "tex_vein_color": [0.32, 0.33, 0.37]})
if "error" not in implicit and "error" not in explicit:
    same = open(implicit["albedo"], "rb").read() == open(explicit["albedo"], "rb").read()
    check("omitted vein keys reproduce the historical grey default", same,
          "atlas bytes identical")
else:
    check("default marble builds", False, str(implicit)[:120] + str(explicit)[:120])

# --- raster override -------------------------------------------------------------
spec = importlib.util.spec_from_file_location(
    "u3d_textures", os.path.join(os.path.dirname(__file__), "..", "ultima3d", "textures.py"))
tex = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tex)
work = tempfile.mkdtemp(prefix="u3d-raster-")
default = tex.make_texture("marble", size=128, seed=3, out_dir=work, name="raster_default")
same = tex.make_texture("marble", size=128, seed=3, out_dir=work, name="raster_explicit",
                        albedo_lo=(9, 9, 11), albedo_hi=(104, 106, 114))
identical = (open(default["files"]["albedo"], "rb").read()
             == open(same["files"]["albedo"], "rb").read())
check("raster defaults are byte-identical to the registry pair", identical, "albedo bytes")

gold_tile = tex.make_texture("marble", size=128, seed=3, out_dir=work, name="raster_gold_veins",
                             albedo_lo=(9, 9, 11), albedo_hi=(150, 112, 52))
rows = pixels(gold_tile["files"]["albedo"])
flat = [lum(px) for row in rows for px in row]
mid = sorted(flat)[len(flat) // 2]
warm = [px for row in rows for px in row if lum(px) > mid + 15]
mean_red = sum(p[0] for p in warm) / max(1, len(warm))
mean_blue = sum(p[2] for p in warm) / max(1, len(warm))
check("raster gold-vein tile is warm on black", mean_red > mean_blue,
      f"R={mean_red:.0f} B={mean_blue:.0f}")

dark_tile = tex.make_texture("marble", size=128, seed=3, out_dir=work, name="raster_black_veins",
                             albedo_lo=(176, 132, 66), albedo_hi=(8, 8, 9))
rows = pixels(dark_tile["files"]["albedo"])
flat = sorted(lum(px) for row in rows for px in row)
# Endpoint colours only: the veins sit on the ramp's shoulder, so they darken the base by a
# measurable margin but cannot reach near-black. A dedicated contrast control is proposed
# separately and is NOT implemented here.
base_lum = flat[int(len(flat) * 0.5)]
vein_lum = flat[int(len(flat) * 0.05)]
check("raster black-vein tile keeps a gold base", base_lum >= 90, f"p50={base_lum:.0f}")
check("raster black-vein tile darkens its veins", vein_lum <= base_lum - 25,
      f"p50={base_lum:.0f} p05={vein_lum:.0f}")

# vein_contrast reshapes the albedo mapping only; roughness and normal must not move.
vc_kwargs = dict(albedo_lo=(7, 7, 9), albedo_hi=(200, 152, 74))
vc_base = tex.make_texture("marble", size=128, seed=3, out_dir=work, name="vc_base", **vc_kwargs)
vc_zero = tex.make_texture("marble", size=128, seed=3, out_dir=work, name="vc_zero",
                           vein_contrast=0.0, **vc_kwargs)
check("vein_contrast=0.0 is byte-identical on every channel",
      all(open(vc_base["files"][c], "rb").read() == open(vc_zero["files"][c], "rb").read()
          for c in ("albedo", "rough", "normal")), "albedo+rough+normal")

vc_one = tex.make_texture("marble", size=128, seed=3, out_dir=work, name="vc_one",
                          vein_contrast=1.0, **vc_kwargs)
same_side = [c for c in ("rough", "normal")
             if open(vc_base["files"][c], "rb").read() == open(vc_one["files"][c], "rb").read()]
check("vein_contrast leaves roughness and normal byte-identical", len(same_side) == 2,
      f"identical: {same_side}")

base_lums = sorted(lum(px) for row in pixels(vc_base["files"]["albedo"]) for px in row)
one_lums = sorted(lum(px) for row in pixels(vc_one["files"]["albedo"]) for px in row)
b_med, o_med = base_lums[len(base_lums) // 2], one_lums[len(one_lums) // 2]
b_p95, o_p95 = base_lums[int(len(base_lums) * 0.95)], one_lums[int(len(one_lums) * 0.95)]
check("vein_contrast deepens the albedo base", o_med <= b_med * 0.85, f"median {b_med:.0f} -> {o_med:.0f}")
# smoothstep pulls the field's shoulder down, so the tail can dip in absolute terms; the point
# is that the gap between base and tail widens.
b_span, o_span = b_p95 - b_med, o_p95 - o_med
check("vein_contrast widens the base-to-vein gap", o_span >= b_span * 1.15,
      f"span {b_span:.0f} -> {o_span:.0f} (p95 {b_p95:.0f}->{o_p95:.0f}, median {b_med:.0f}->{o_med:.0f})")

vc_over = tex.make_texture("marble", size=128, seed=3, out_dir=work, name="vc_over",
                           vein_contrast=4.0, **vc_kwargs)
check("vein_contrast clamps above 1.0",
      open(vc_over["files"]["albedo"], "rb").read() == open(vc_one["files"]["albedo"], "rb").read(),
      "4.0 == 1.0")

rows = pixels(vc_one["files"]["albedo"])
lo_b, hi_b = (7, 7, 9), (200, 152, 74)
inside = all(lo_b[i] <= px[i] <= hi_b[i] for row in rows for px in row for i in range(3))
check("vein_contrast never leaves the endpoint range", inside, f"{lo_b}..{hi_b}")

proc.terminate()
print()
if failures:
    print(f"VEIN COLOUR TEST FAILED ({len(failures)}):")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("VEIN COLOUR TEST OK")
