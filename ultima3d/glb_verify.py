"""Read-only structural checks for GLB files written by finalize_asset."""

from __future__ import annotations

import json
import struct
from pathlib import Path

_HEADER = struct.Struct("<4sII")
_CHUNK = struct.Struct("<I4s")
_JSON_CHUNK = b"JSON"
_MAX_JSON_CHUNK = 64 * 1024 * 1024


def _index(items, value, label):
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < len(items):
        raise ValueError(f"{label} index is out of range")
    return items[value]


def verify_glb(path: str | Path) -> dict:
    """Check the GLB container and its mesh, accessor, UV, and material references."""
    path = Path(path)
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            header = stream.read(_HEADER.size)
            if len(header) != _HEADER.size:
                raise ValueError("truncated GLB header")
            magic, version, declared_size = _HEADER.unpack(header)
            if magic != b"glTF" or version != 2 or declared_size != size:
                raise ValueError("invalid GLB 2.0 header or file length")

            cursor = _HEADER.size
            document = None
            first = True
            while cursor < declared_size:
                chunk_header = stream.read(_CHUNK.size)
                if len(chunk_header) != _CHUNK.size:
                    raise ValueError("truncated GLB chunk header")
                length, kind = _CHUNK.unpack(chunk_header)
                cursor += _CHUNK.size
                end = cursor + length
                if length % 4 or end > declared_size:
                    raise ValueError("invalid GLB chunk length")
                if first and kind != _JSON_CHUNK:
                    raise ValueError("GLB JSON chunk must be first")
                first = False
                if kind == _JSON_CHUNK:
                    if document is not None or length > _MAX_JSON_CHUNK:
                        raise ValueError("duplicate or oversized GLB JSON chunk")
                    raw = stream.read(length)
                    if len(raw) != length:
                        raise ValueError("truncated GLB JSON chunk")
                    document = json.loads(raw.decode("utf-8"))
                else:
                    stream.seek(length, 1)
                cursor = end

        if cursor != declared_size or not isinstance(document, dict):
            raise ValueError("missing GLB JSON document")
        if not isinstance(document.get("asset"), dict) or document["asset"].get("version") != "2.0":
            raise ValueError("GLB document is not glTF 2.0")
        meshes = document.get("meshes")
        accessors = document.get("accessors")
        materials = document.get("materials", [])
        if not isinstance(meshes, list) or not meshes or not isinstance(accessors, list):
            raise ValueError("GLB has no meshes or accessors")
        if not isinstance(materials, list):
            raise ValueError("GLB materials must be an array")

        primitive_count = triangle_count = 0
        uv_flags = []
        material_refs = set()
        for mesh in meshes:
            primitives = mesh.get("primitives") if isinstance(mesh, dict) else None
            if not isinstance(primitives, list) or not primitives:
                raise ValueError("GLB mesh has no primitives")
            for primitive in primitives:
                if not isinstance(primitive, dict):
                    raise ValueError("invalid GLB mesh primitive")
                attributes = primitive.get("attributes")
                if not isinstance(attributes, dict) or "POSITION" not in attributes:
                    raise ValueError("GLB primitive has no POSITION accessor")
                position = _index(accessors, attributes["POSITION"], "POSITION accessor")
                if (not isinstance(position, dict) or position.get("type") != "VEC3"
                        or not isinstance(position.get("count"), int)
                        or isinstance(position["count"], bool) or position["count"] < 1):
                    raise ValueError("invalid POSITION accessor")
                for semantic, accessor_index in attributes.items():
                    accessor = _index(accessors, accessor_index, f"{semantic} accessor")
                    if (not isinstance(accessor, dict)
                            or not isinstance(accessor.get("count"), int)
                            or isinstance(accessor["count"], bool)
                            or accessor["count"] != position["count"]):
                        raise ValueError(f"invalid {semantic} accessor")
                    if semantic.startswith("TEXCOORD_") and accessor.get("type") != "VEC2":
                        raise ValueError(f"invalid {semantic} accessor")
                uv_flags.append("TEXCOORD_0" in attributes)

                mode = primitive.get("mode", 4)
                if not isinstance(mode, int) or isinstance(mode, bool) or mode not in range(7):
                    raise ValueError("invalid GLB primitive mode")
                count = position["count"]
                if "indices" in primitive:
                    indices = _index(accessors, primitive["indices"], "index accessor")
                    if (not isinstance(indices, dict) or indices.get("type") != "SCALAR"
                            or not isinstance(indices.get("count"), int)
                            or isinstance(indices["count"], bool) or indices["count"] < 1
                            or indices.get("componentType") not in (5121, 5123, 5125)):
                        raise ValueError("invalid GLB index accessor")
                    count = indices["count"]
                if mode == 4:
                    if count % 3:
                        raise ValueError("triangle primitive count is not divisible by three")
                    triangle_count += count // 3
                elif mode in (5, 6):
                    triangle_count += max(0, count - 2)

                if "material" in primitive:
                    _index(materials, primitive["material"], "material")
                    material_refs.add(primitive["material"])
                primitive_count += 1

        if not triangle_count:
            raise ValueError("GLB contains no triangle geometry")
        return {
            "ok": True,
            "path": str(path),
            "size_bytes": size,
            "mesh_count": len(meshes),
            "primitive_count": primitive_count,
            "triangle_count": triangle_count,
            "has_uv": bool(uv_flags) and all(uv_flags),
            "material_count": len(material_refs),
        }
    except (OSError, ValueError, UnicodeDecodeError, RecursionError, struct.error) as exc:
        return {"ok": False, "path": str(path), "error": str(exc)}


def verify_glb_exports(files: dict, export_dir: str | Path) -> dict:
    """Verify only GLBs returned by finalize and contained in its export directory."""
    if not isinstance(files, dict) or "main" not in files:
        return {"pass": False, "files": {}, "error": "finalize returned no main GLB"}

    root = Path(export_dir).resolve()
    results = {}
    for name, raw_path in files.items():
        if not isinstance(raw_path, str):
            results[str(name)] = {"ok": False, "error": "worker returned a non-path file entry"}
            continue
        try:
            path = Path(raw_path).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            results[str(name)] = {"ok": False, "error": f"invalid file path: {exc}"}
            continue
        if not path.is_relative_to(root):
            results[str(name)] = {"ok": False, "path": str(path), "error": "file is outside the export directory"}
            continue
        results[str(name)] = verify_glb(path)
    return {"pass": all(item.get("ok", False) for item in results.values()), "files": results}
