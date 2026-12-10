"""Structural verification for exported GLB files."""

import json
import struct
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ultima3d.glb_verify import verify_glb, verify_glb_exports


ROOT = Path(__file__).resolve().parents[1]


def _document(position_index=0, material_index=0):
    return {
        "asset": {"version": "2.0"},
        "buffers": [{"byteLength": 68}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": 36},
            {"buffer": 0, "byteOffset": 36, "byteLength": 24},
            {"buffer": 0, "byteOffset": 60, "byteLength": 6},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5126, "count": 3, "type": "VEC2"},
            {"bufferView": 2, "componentType": 5123, "count": 3, "type": "SCALAR"},
        ],
        "materials": [{}],
        "meshes": [{"primitives": [{
            "attributes": {"POSITION": position_index, "TEXCOORD_0": 1},
            "indices": 2,
            "material": material_index,
        }]}],
    }


def _write_glb(path, document):
    encoded = json.dumps(document, separators=(",", ":")).encode("utf-8")
    encoded += b" " * (-len(encoded) % 4)
    binary = bytes(68)
    chunks = (struct.pack("<I4s", len(encoded), b"JSON") + encoded
              + struct.pack("<I4s", len(binary), b"BIN\x00") + binary)
    path.write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks)


def main():
    with tempfile.TemporaryDirectory(dir=ROOT / "output") as temp:
        root = Path(temp) / "export"
        root.mkdir()
        valid = root / "asset.glb"
        _write_glb(valid, _document())
        report = verify_glb(valid)
        assert report["ok"] and report["triangle_count"] == 1, report
        assert report["has_uv"] and report["material_count"] == 1, report
        assert verify_glb_exports({"main": str(valid)}, root)["pass"]

        bad_reference = root / "bad_reference.glb"
        _write_glb(bad_reference, _document(position_index=99))
        assert not verify_glb(bad_reference)["ok"]
        bad_material = root / "bad_material.glb"
        _write_glb(bad_material, _document(material_index=99))
        assert not verify_glb(bad_material)["ok"]

        bad_json = root / "bad_json.glb"
        _write_glb(bad_json, _document())
        invalid_json = bytearray(bad_json.read_bytes())
        json_length = struct.unpack_from("<I", invalid_json, 12)[0]
        invalid_json[20:20 + json_length] = b"!" + b" " * (json_length - 1)
        bad_json.write_bytes(invalid_json)
        assert not verify_glb(bad_json)["ok"]

        truncated = root / "truncated.glb"
        truncated.write_bytes(b"glTF")
        assert not verify_glb(truncated)["ok"]
        bad_chunk = root / "bad_chunk.glb"
        _write_glb(bad_chunk, _document())
        chunk_bytes = bytearray(bad_chunk.read_bytes())
        struct.pack_into("<I", chunk_bytes, 12, 0xFFFFFFFC)
        bad_chunk.write_bytes(chunk_bytes)
        assert not verify_glb(bad_chunk)["ok"]
        empty = root / "empty.glb"
        empty.touch()
        assert not verify_glb(empty)["ok"]
        assert not verify_glb(root / "missing.glb")["ok"]

        outside = Path(temp) / "outside.glb"
        _write_glb(outside, _document())
        escaped = verify_glb_exports({"main": str(outside)}, root)
        assert not escaped["pass"] and "outside the export directory" in escaped["files"]["main"]["error"]

        partial = verify_glb_exports({"main": str(valid), "LOD1": str(root / "missing.glb")}, root)
        assert not partial["pass"] and partial["files"]["main"]["ok"]
    print("glb_verify_test: PASS")


if __name__ == "__main__":
    main()
