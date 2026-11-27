#!/usr/bin/env python3
"""Backup-first texture inventory, conversion, and restore utility.

The converter supports ordinary 8-bit PNG, JPEG, and BMP images in conservative
pixel modes. DDS and other texture containers are inventoried and backed up,
then skipped until a verified decoder/encoder exists for their exact format.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
SUPPORTED_MODES = {
    "PNG": {"L", "LA", "RGB", "RGBA"},
    "JPEG": {"L", "RGB"},
    "BMP": {"L", "RGB"},
}
INVENTORY_FIELDS = [
    "path", "extension", "detected_format", "is_texture", "width", "height",
    "channels", "bit_depth", "has_alpha", "compression", "mipmaps",
    "tiling", "frames", "size_bytes", "sha256", "status", "details",
]
CONVERSION_FIELDS = [
    "original_path", "detected_format", "original_width", "original_height",
    "output_width", "output_height", "output_format", "original_size_bytes",
    "output_size_bytes", "size_reduction_percent", "original_sha256",
    "backup_path", "backup_sha256", "output_path", "output_sha256",
    "mipmaps_original", "mipmaps_final", "conversion_status", "error",
]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_signature(path: Path) -> tuple[str | None, dict[str, Any]]:
    """Identify common image/texture containers from their bytes, not suffix."""
    try:
        with path.open("rb") as stream:
            head = stream.read(160)
    except OSError as exc:
        return None, {"details": f"read error: {exc}"}

    if head.startswith(b"DDS "):
        details: dict[str, Any] = {"tiling": "unknown"}
        if len(head) >= 128:
            header_size = int.from_bytes(head[4:8], "little")
            if header_size == 124:
                details.update(
                    width=int.from_bytes(head[16:20], "little"),
                    height=int.from_bytes(head[12:16], "little"),
                    mipmaps=max(1, int.from_bytes(head[28:32], "little")),
                )
                fourcc = head[84:88]
                fourcc_names = {
                    b"DXT1": "BC1", b"DXT2": "BC2-premultiplied",
                    b"DXT3": "BC2", b"DXT4": "BC3-premultiplied",
                    b"DXT5": "BC3", b"ATI1": "BC4", b"BC4U": "BC4",
                    b"ATI2": "BC5", b"BC5U": "BC5", b"DX10": "DX10",
                }
                details["compression"] = fourcc_names.get(fourcc, fourcc.decode("ascii", "replace").strip() or "unknown")
                if fourcc == b"DX10" and len(head) >= 148:
                    dxgi = int.from_bytes(head[128:132], "little")
                    details["compression"] = {
                        71: "BC1_UNORM", 72: "BC1_SRGB", 74: "BC2_UNORM",
                        75: "BC2_SRGB", 77: "BC3_UNORM", 78: "BC3_SRGB",
                        80: "BC4_UNORM", 81: "BC4_SNORM", 83: "BC5_UNORM",
                        84: "BC5_SNORM", 95: "BC6H_UF16", 96: "BC6H_SF16",
                        98: "BC7_UNORM", 99: "BC7_SRGB",
                    }.get(dxgi, f"DXGI_FORMAT_{dxgi}")
        return "DDS", details

    signatures = (
        (b"\x89PNG\r\n\x1a\n", "PNG"),
        (b"\xff\xd8\xff", "JPEG"),
        (b"BM", "BMP"),
        (b"GIF87a", "GIF"),
        (b"GIF89a", "GIF"),
        (b"II*\x00", "TIFF"),
        (b"MM\x00*", "TIFF"),
    )
    for signature, fmt in signatures:
        if head.startswith(signature):
            return fmt, {}
    if len(head) >= 12 and head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "WEBP", {}
    if head.startswith(b"\xabKTX 11\xbb\r\n\x1a\n"):
        byte_order = "little" if head[12:16] == b"\x01\x02\x03\x04" else "big"
        endian = "little" if byte_order == "little" else "big"
        return "KTX1", {
            "width": int.from_bytes(head[36:40], endian) if len(head) >= 40 else None,
            "height": int.from_bytes(head[40:44], endian) if len(head) >= 44 else None,
            "mipmaps": max(1, int.from_bytes(head[56:60], endian)) if len(head) >= 60 else None,
            "compression": (f"GL_INTERNAL_FORMAT_0x{int.from_bytes(head[28:32], endian):04X}"
                            if len(head) >= 32 else "unknown"),
            "tiling": "container-dependent/unknown",
        }
    if head.startswith(b"\xabKTX 20\xbb\r\n\x1a\n"):
        return "KTX2", {
            "width": int.from_bytes(head[20:24], "little") if len(head) >= 24 else None,
            "height": int.from_bytes(head[24:28], "little") if len(head) >= 28 else None,
            "mipmaps": max(1, int.from_bytes(head[40:44], "little")) if len(head) >= 44 else None,
            "compression": f"VK_FORMAT_{int.from_bytes(head[12:16], 'little')}" if len(head) >= 16 else "unknown",
            "tiling": "container-dependent/unknown",
        }
    if head.startswith(b"\x13\xab\xa1\x5c"):
        block = "x".join(str(value) for value in head[4:7])
        return "ASTC", {
            "width": int.from_bytes(head[7:10], "little") if len(head) >= 10 else None,
            "height": int.from_bytes(head[10:13], "little") if len(head) >= 13 else None,
            "compression": f"ASTC {block}", "tiling": "unknown",
        }
    if head.startswith(b"PVR\x03"):
        return "PVR", {
            "width": int.from_bytes(head[28:32], "little") if len(head) >= 32 else None,
            "height": int.from_bytes(head[24:28], "little") if len(head) >= 28 else None,
            "mipmaps": max(1, int.from_bytes(head[44:48], "little")) if len(head) >= 48 else None,
            "compression": f"PVR_PIXEL_FORMAT_{int.from_bytes(head[8:16], 'little')}" if len(head) >= 16 else "unknown",
            "tiling": "container-dependent/unknown",
        }
    if head.startswith(b"XPR2"):
        return "Xbox XPR2", {"tiling": "proprietary/unknown"}
    return None, {}


def ensure_safe_parent(root: Path, rel: Path) -> Path:
    """Create parent directories while rejecting symlink-based path escapes."""
    current = root
    current.mkdir(parents=True, exist_ok=True)
    for part in rel.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise RuntimeError(f"refusing symlink in destination path: {current}")
        current.mkdir(exist_ok=True)
        if not current.is_dir():
            raise NotADirectoryError(current)
    return current / rel.name


def reject_overlapping_paths(input_root: Path, locations: Iterable[Path]) -> None:
    for location in locations:
        path = location.resolve()
        if path == input_root or path.is_relative_to(input_root) or input_root.is_relative_to(path):
            raise ValueError(f"input and generated data paths must be separate: {input_root} / {path}")


def reject_overlapping_roots(locations: Iterable[Path]) -> None:
    roots = list(dict.fromkeys(path.resolve() for path in locations))
    for index, first in enumerate(roots):
        for second in roots[index + 1:]:
            if (first == second or first.is_relative_to(second) or
                    second.is_relative_to(first)):
                raise ValueError(f"generated data locations must be separate: {first} / {second}")


def image_metadata(path: Path) -> dict[str, Any]:
    detected, meta = file_signature(path)
    row: dict[str, Any] = {
        "detected_format": detected or "unknown",
        "is_texture": detected is not None,
        "width": meta.get("width"),
        "height": meta.get("height"),
        "channels": None,
        "bit_depth": None,
        "has_alpha": None,
        "compression": meta.get("compression"),
        "mipmaps": meta.get("mipmaps"),
        "tiling": meta.get("tiling", "not indicated"),
        "frames": None,
        "status": "identified" if detected else "unrecognized",
        "details": meta.get("details", ""),
    }
    if detected == "DDS":
        row["status"] = "identified; decode/encode support not assumed"
        return row

    if not detected:
        # Let image plugins recognize other formats from their byte structure;
        # the path extension is not passed as a format hint.
        try:
            from PIL import Image

            with Image.open(path) as image:
                detected = image.format
            if detected:
                row["detected_format"] = detected
                row["is_texture"] = True
                row["status"] = "identified by image decoder"
        except Exception:
            return row

    try:
        from PIL import Image

        # Image.open reads format/header metadata lazily; pixel decoding happens
        # only after every candidate has a verified backup.
        with Image.open(path) as image:
            row["detected_format"] = image.format or detected
            row["width"], row["height"] = image.size
            # Avoid Pillow's n_frames property here: some plugins seek through
            # frame data to calculate it. Pixel decoding is delayed until after
            # verified backups exist.
            row["frames"] = image.info.get("n_frames", 1)
            mode = image.mode
            row["channels"] = {"1": 1, "L": 1, "LA": 2, "P": 1, "RGB": 3,
                               "RGBA": 4, "CMYK": 4}.get(mode)
            row["bit_depth"] = {"1": 1, "L": 8, "LA": 8, "P": 8,
                                "RGB": 8, "RGBA": 8, "CMYK": 8}.get(mode)
            row["has_alpha"] = mode in {"LA", "RGBA"} or "transparency" in image.info
            row["compression"] = image.info.get("compression", "format default")
            if row["frames"] > 1:
                row["details"] = f"animated/multi-frame image ({row['frames']} frames)"
    except Exception as exc:
        # A recognized signature remains a candidate and will be backed up
        # before any later decoding attempt.
        row["status"] = "header inspection failed"
        row["details"] = f"{type(exc).__name__}: {exc}"
    return row


def iter_input_files(root: Path) -> Iterable[Path]:
    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        dirs[:] = sorted(d for d in dirs if not (current_path / d).is_symlink())
        for name in sorted(files):
            if name.startswith((".backup-pending-", ".restore-pending-")):
                continue
            path = current_path / name
            if path.is_file() and not path.is_symlink():
                yield path


def relative_path(path: Path, root: Path) -> Path:
    rel = path.relative_to(root)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe relative path: {rel}")
    return rel


def write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def write_inventory(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=INVENTORY_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def write_conversion_report(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=CONVERSION_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for record in records:
            original_size = record.get("original_size_bytes") or 0
            output_size = record.get("output_size_bytes")
            reduction = None
            if output_size is not None and original_size:
                reduction = round((original_size - output_size) * 100 / original_size, 2)
            writer.writerow({
                **record,
                "original_width": record.get("width"),
                "original_height": record.get("height"),
                "output_format": record.get("detected_format") if record.get("output_path") else None,
                "size_reduction_percent": reduction,
                "mipmaps_original": record.get("mipmaps"),
                "mipmaps_final": record.get("mipmaps") if record.get("output_path") else None,
            })


def log_error(log_path: Path, rel: str, phase: str, exc: BaseException) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    event = {
        "time_utc": datetime.now(timezone.utc).isoformat(),
        "path": rel,
        "phase": phase,
        "error": f"{type(exc).__name__}: {exc}",
    }
    with log_path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")


def backup_one(source: Path, backup_root: Path, input_root: Path) -> dict[str, Any]:
    rel = relative_path(source, input_root)
    target = ensure_safe_parent(backup_root, rel)
    original_stat = source.stat()
    original_hash = sha256_file(source)

    if target.exists():
        if not target.is_file() or target.is_symlink():
            raise FileExistsError(f"backup path exists and is not a regular file: {target}")
        backup_hash = sha256_file(target)
        if backup_hash != original_hash:
            raise FileExistsError(f"existing backup differs; it was left untouched: {target}")
        if sha256_file(source) != original_hash:
            raise RuntimeError("original changed while its existing backup was being verified")
        return {
            "backup_path": rel.as_posix(), "original_sha256": original_hash,
            "backup_sha256": backup_hash, "size_bytes": original_stat.st_size,
            "original_mode": stat.S_IMODE(original_stat.st_mode),
            "original_atime_ns": original_stat.st_atime_ns,
            "original_mtime_ns": original_stat.st_mtime_ns,
            "backup_status": "reused_and_verified",
        }

    fd, temp_name = tempfile.mkstemp(prefix=".backup-pending-", dir=target.parent)
    temp_path = Path(temp_name)
    copied_hash = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as dst, source.open("rb") as src:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                dst.write(chunk)
                copied_hash.update(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        if copied_hash.hexdigest() != original_hash:
            raise RuntimeError("original changed during backup copy; no conversion is allowed")
        after_copy_stat = source.stat()
        if (after_copy_stat.st_size != original_stat.st_size or
                after_copy_stat.st_mtime_ns != original_stat.st_mtime_ns):
            raise RuntimeError("original metadata changed during backup copy; conversion is cancelled")
        shutil.copystat(source, temp_path)
        os.utime(temp_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        readonly_mode = (stat.S_IMODE(original_stat.st_mode) & ~0o222) | stat.S_IRUSR
        os.chmod(temp_path, readonly_mode)
        try:
            # Hard-link creation is exclusive: an existing backup is never replaced.
            os.link(temp_path, target)
        except FileExistsError:
            existing_hash = sha256_file(target)
            if existing_hash != original_hash:
                raise FileExistsError(f"a different backup appeared; it was left untouched: {target}")
        backup_hash = sha256_file(target)
        if backup_hash != original_hash:
            raise RuntimeError("backup SHA-256 does not match original")
        if sha256_file(source) != original_hash:
            raise RuntimeError("original changed after backup; conversion is cancelled")
        return {
            "backup_path": rel.as_posix(), "original_sha256": original_hash,
            "backup_sha256": backup_hash, "size_bytes": original_stat.st_size,
            "original_mode": stat.S_IMODE(original_stat.st_mode),
            "original_atime_ns": original_stat.st_atime_ns,
            "original_mtime_ns": original_stat.st_mtime_ns,
            "backup_status": "created_and_verified",
        }
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


def save_png(image: Any, path: Path, info: dict[str, Any]) -> None:
    options: dict[str, Any] = {}
    for key in ("icc_profile", "dpi", "transparency"):
        if key in info and info[key] is not None:
            options[key] = info[key]
    image.save(path, format="PNG", **options)


def convert_texture(record: dict[str, Any], input_root: Path, backup_root: Path,
                    output_root: Path, temp_root: Path, max_resolution: int,
                    filter_name: str) -> None:
    from PIL import Image
    from PIL import JpegImagePlugin

    rel = Path(record["original_path"])
    source = input_root / rel
    backup = backup_root / Path(record["backup_path"])
    target = output_root / rel
    if target.exists():
        raise FileExistsError(f"output already exists and will not be overwritten: {target}")
    if sha256_file(source) != record["original_sha256"]:
        raise RuntimeError("original changed after backup verification")
    if sha256_file(backup) != record["backup_sha256"]:
        raise RuntimeError("backup changed after verification")

    work_dir = Path(tempfile.mkdtemp(prefix="texture-", dir=temp_root))
    try:
        decoded_png = work_dir / "decoded.png"
        resized_png = work_dir / "resized.png"
        encoded_file = work_dir / "validated-output.png"
        source_format = record["detected_format"]
        jpeg_quantization: dict[int, list[int]] | None = None
        jpeg_sampling: int | None = None

        # Decode from the verified, read-only backup; never decode the mutable input.
        with Image.open(backup) as original:
            original.load()
            if original.format != source_format:
                raise ValueError(f"detected format is {original.format}, expected {source_format}")
            if source_format not in SUPPORTED_MODES:
                raise ValueError(f"no verified decoder/encoder for {source_format}")
            if original.mode not in SUPPORTED_MODES[source_format]:
                raise ValueError(f"{source_format} mode {original.mode} is not safely supported")
            if getattr(original, "n_frames", 1) != 1:
                raise ValueError("multi-frame images are not supported")
            if source_format == "JPEG":
                jpeg_quantization = getattr(original, "quantization", None)
                jpeg_sampling = JpegImagePlugin.get_sampling(original)
                if not jpeg_quantization or jpeg_sampling not in {0, 1, 2}:
                    raise ValueError("JPEG quantization tables/subsampling could not be preserved")
            if source_format == "BMP" and original.info.get("icc_profile"):
                raise ValueError("BMP with embedded ICC profile is not enabled for recoding")
            original_size = original.size
            original_mode = original.mode
            has_alpha = original_mode in {"LA", "RGBA"} or "transparency" in original.info
            original_info = dict(original.info)
            save_png(original, decoded_png, original_info)

        with Image.open(decoded_png) as decoded:
            decoded.load()
            width, height = decoded.size
            if max(width, height) <= max_resolution:
                record["conversion_status"] = "unchanged"
                record["output_path"] = None
                record["output_sha256"] = None
                return
            scale = max_resolution / max(width, height)
            new_size = (max(1, round(width * scale)), max(1, round(height * scale)))
            resampling = getattr(Image, "Resampling", Image).LANCZOS
            filters = {"lanczos": resampling}
            if filter_name not in filters:
                raise ValueError(f"unsupported filter: {filter_name}")
            resized = decoded.resize(new_size, filters[filter_name])
            save_png(resized, resized_png, original_info)
            resized.close()

        # Re-encode with the detected source format and its supported pixel mode.
        with Image.open(resized_png) as resized:
            resized.load()
            encode_options: dict[str, Any] = {}
            if source_format == "PNG":
                save_png(resized, encoded_file, original_info)
            elif source_format == "JPEG":
                encoded_file = work_dir / "validated-output.jpg"
                for key in ("icc_profile", "exif", "dpi"):
                    if key in original_info and original_info[key] is not None:
                        encode_options[key] = original_info[key]
                resized.save(encoded_file, format="JPEG", qtables=jpeg_quantization,
                             subsampling=jpeg_sampling, **encode_options)
            elif source_format == "BMP":
                encoded_file = work_dir / "validated-output.bmp"
                if original_info.get("dpi") is not None:
                    encode_options["dpi"] = original_info["dpi"]
                resized.save(encoded_file, format="BMP", **encode_options)

        with Image.open(encoded_file) as validation:
            validation.load()
            if validation.format != source_format or validation.size != new_size:
                raise ValueError("re-encoded file failed format/dimension validation")
            if validation.mode != original_mode:
                raise ValueError("re-encoded file changed pixel mode")
            output_alpha = validation.mode in {"LA", "RGBA"} or "transparency" in validation.info
            if output_alpha != has_alpha:
                raise ValueError("re-encoded file changed alpha presence")
            if source_format == "JPEG":
                if validation.quantization != jpeg_quantization:
                    raise ValueError("re-encoded JPEG quantization tables differ from original")
                if JpegImagePlugin.get_sampling(validation) != jpeg_sampling:
                    raise ValueError("re-encoded JPEG chroma subsampling differs from original")

        if sha256_file(source) != record["original_sha256"]:
            raise RuntimeError("original changed during conversion; output was not published")
        if sha256_file(backup) != record["backup_sha256"]:
            raise RuntimeError("backup changed during conversion; output was not published")

        target = ensure_safe_parent(output_root, rel)
        try:
            # Exclusive publication: never replace an existing optimized file.
            os.link(encoded_file, target)
        except FileExistsError:
            raise FileExistsError(f"output appeared during conversion and was left untouched: {target}")
        record.update(
            conversion_status="converted_and_validated",
            output_path=rel.as_posix(),
            output_root=output_root.resolve().as_posix(),
            output_sha256=sha256_file(target),
            output_size_bytes=target.stat().st_size,
            output_width=new_size[0], output_height=new_size[1],
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def output_already_valid(record: dict[str, Any], output_root: Path,
                         max_resolution: int) -> bool:
    """Recognize a previous output only when the manifest hash still matches."""
    if record.get("output_path") != record.get("original_path"):
        return False
    if record.get("output_root") != output_root.resolve().as_posix():
        return False
    expected_hash = record.get("output_sha256")
    width, height = record.get("width"), record.get("height")
    if not expected_hash or not isinstance(width, int) or not isinstance(height, int):
        return False
    if max(width, height) <= max_resolution:
        return False
    scale = max_resolution / max(width, height)
    expected_size = (max(1, round(width * scale)), max(1, round(height * scale)))
    if (record.get("output_width"), record.get("output_height")) != expected_size:
        return False
    target = output_root / Path(record["original_path"])
    if not target.is_file() or target.is_symlink():
        return False
    return sha256_file(target) == expected_hash


def scan_command(args: argparse.Namespace) -> int:
    input_root = args.input.resolve()
    if not input_root.is_dir():
        raise NotADirectoryError(f"input directory does not exist: {input_root}")
    reject_overlapping_paths(input_root, [args.report.parent])
    rows: list[dict[str, Any]] = []
    for path in iter_input_files(input_root):
        rel = relative_path(path, input_root)
        try:
            info = image_metadata(path)
            row = {"path": rel.as_posix(), "extension": path.suffix.lower(),
                   "size_bytes": path.stat().st_size, "sha256": sha256_file(path), **info}
            rows.append(row)
        except Exception as exc:
            rows.append({"path": rel.as_posix(), "extension": path.suffix.lower(),
                         "size_bytes": path.stat().st_size, "sha256": "",
                         "detected_format": "unknown", "is_texture": False,
                         "status": "scan failed", "details": f"{type(exc).__name__}: {exc}"})
    write_inventory(args.report, rows)
    total = sum(1 for row in rows if row.get("is_texture"))
    print(f"Inventario: {len(rows)} archivos; {total} formatos de imagen/textura identificados.")
    print(f"CSV: {args.report}")
    return 0


def convert_command(args: argparse.Namespace) -> int:
    input_root = args.input.resolve()
    if not input_root.is_dir():
        raise NotADirectoryError(f"input directory does not exist: {input_root}")
    reject_overlapping_paths(input_root, [
        args.backup, args.temporary, args.output,
        args.report.parent, args.manifest.parent, args.log.parent,
    ])
    reject_overlapping_roots([
        args.backup, args.temporary, args.output,
        args.report.parent, args.manifest.parent, args.log.parent,
    ])
    args.backup = args.backup.resolve()
    args.temporary = args.temporary.resolve()
    args.output = args.output.resolve()
    args.report = args.report.resolve()
    args.manifest = args.manifest.resolve()
    args.log = args.log.resolve()

    rows: list[dict[str, Any]] = []
    for path in iter_input_files(input_root):
        info = image_metadata(path)
        rel = relative_path(path, input_root)
        row = {"path": rel.as_posix(), "extension": path.suffix.lower(),
               "size_bytes": path.stat().st_size, "sha256": sha256_file(path), **info}
        rows.append(row)
    write_inventory(args.report, rows)
    candidates = [row for row in rows if row.get("is_texture")]
    if args.dry_run:
        print(f"Simulación: se respaldarían {len(candidates)} candidatos; no se creó ningún backup ni salida.")
        print(f"Inventario: {args.report}")
        return 0

    # Complete and verify the backup pass for every identified candidate before
    # the first call that decodes pixels or writes a converted image.
    previous_manifest: list[dict[str, Any]] = []
    if args.manifest.is_file():
        try:
            previous_data = json.loads(args.manifest.read_text(encoding="utf-8"))
            if isinstance(previous_data, list):
                previous_manifest = [item for item in previous_data if isinstance(item, dict)]
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"existing manifest is unreadable; no conversion started: {exc}") from exc
    manifest: list[dict[str, Any]] = list(previous_manifest)
    current_records: list[dict[str, Any]] = []
    source_by_rel = {row["path"]: input_root / row["path"] for row in candidates}
    for row in candidates:
        rel = row["path"]
        record: dict[str, Any] = {
            "original_path": rel, "detected_format": row["detected_format"],
            "extension": row["extension"], "width": row.get("width"),
            "height": row.get("height"), "channels": row.get("channels"),
            "bit_depth": row.get("bit_depth"), "has_alpha": row.get("has_alpha"),
            "compression": row.get("compression"), "mipmaps": row.get("mipmaps"),
            "tiling": row.get("tiling"), "original_size_bytes": row["size_bytes"],
            "original_sha256": row["sha256"], "backup_status": "pending",
            "conversion_status": "not_started", "output_path": None,
            "output_sha256": None, "created_utc": datetime.now(timezone.utc).isoformat(),
        }
        try:
            details = backup_one(source_by_rel[rel], args.backup, input_root)
            record.update(details)
            previous = next((item for item in manifest
                             if item.get("original_path") == rel and
                             item.get("original_sha256") == details["original_sha256"]), None)
            if previous and previous.get("backup_sha256") == details["backup_sha256"]:
                for field in ("output_path", "output_root", "output_sha256", "output_size_bytes",
                              "output_width", "output_height"):
                    if field in previous:
                        record[field] = previous[field]
            if details["original_sha256"] != row["sha256"]:
                record["backup_verified"] = False
                record["backup_status"] = "verified_but_input_changed_after_scan"
                record["conversion_status"] = "cancelled_input_changed_after_scan"
                record["error"] = "El original cambió entre la identificación y el backup; conversión cancelada."
            else:
                record["backup_verified"] = True
        except Exception as exc:
            record["backup_status"] = "failed"
            record["backup_verified"] = False
            record["conversion_status"] = "cancelled_backup_failed"
            record["error"] = f"{type(exc).__name__}: {exc}"
            log_error(args.log, rel, "backup", exc)
        key = (record["original_path"], record["original_sha256"])
        manifest = [item for item in manifest
                    if (item.get("original_path"), item.get("original_sha256")) != key]
        manifest.append(record)
        current_records.append(record)
        # Keep a durable ledger during the backup pass. Conversion still waits
        # until every candidate has reached a terminal backup status.
        write_json_atomic(args.manifest, manifest)

    # Persist the complete backup ledger. If it cannot be written, do not decode.
    write_json_atomic(args.manifest, manifest)
    if any(not record.get("backup_verified", False) for record in current_records):
        print("Algunos backups fallaron; esos archivos se cancelaron. Se continuará solo con copias verificadas.", file=sys.stderr)

    args.temporary.mkdir(parents=True, exist_ok=True)
    args.output.mkdir(parents=True, exist_ok=True)
    for record in current_records:
        if not record.get("backup_verified"):
            continue
        rel = record["original_path"]
        if record["detected_format"] not in SUPPORTED_MODES:
            record["conversion_status"] = "skipped_no_verified_decoder_encoder"
            record["error"] = f"No se ha habilitado una conversión fiable para {record['detected_format']}."
            write_json_atomic(args.manifest, manifest)
            continue
        if output_already_valid(record, args.output, args.max_resolution):
            record["conversion_status"] = "already_converted_and_verified"
            write_json_atomic(args.manifest, manifest)
            continue
        try:
            convert_texture(record, input_root, args.backup, args.output, args.temporary,
                            args.max_resolution, args.filter)
        except Exception as exc:
            record["conversion_status"] = "failed"
            record["error"] = f"{type(exc).__name__}: {exc}"
            log_error(args.log, rel, "conversion", exc)
        write_json_atomic(args.manifest, manifest)

    write_inventory(args.report, rows)
    report_path = args.report.parent / "conversion_report.csv"
    write_conversion_report(report_path, manifest)
    converted = sum(r.get("conversion_status") == "converted_and_validated" for r in current_records)
    skipped = sum(str(r.get("conversion_status", "")).startswith("skipped") for r in current_records)
    failed = sum(r.get("conversion_status") == "failed" or not r.get("backup_verified") for r in current_records)
    print(f"Candidatos: {len(current_records)}; convertidos y validados: {converted}; omitidos: {skipped}; fallidos/cancelados: {failed}.")
    print(f"Manifiesto: {args.manifest}")
    print(f"Inventario: {args.report}")
    print(f"Informe de conversión: {report_path}")
    return 0 if failed == 0 else 1


def restore_command(args: argparse.Namespace) -> int:
    backup_root = args.backup.resolve()
    if not backup_root.is_dir():
        raise NotADirectoryError(f"backup directory does not exist: {backup_root}")
    output_root = args.output.resolve()
    if output_root == backup_root or output_root.is_relative_to(backup_root) or backup_root.is_relative_to(output_root):
        raise ValueError("restore output and backup directories must be separate")
    reject_overlapping_roots([backup_root, output_root, args.log.parent])
    manifest_path = args.manifest
    if manifest_path is None:
        candidate = backup_root.parent.parent / "reports" / "manifest.json"
        manifest_path = candidate if candidate.is_file() else None
    manifest_metadata: dict[str, dict[str, Any]] = {}
    if manifest_path and manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_metadata = {item["backup_path"]: item for item in data if item.get("backup_path")}
        except (OSError, ValueError, TypeError):
            manifest_metadata = {}

    restored = 0
    failures = 0
    for backup in iter_input_files(backup_root):
        rel = relative_path(backup, backup_root)
        target = output_root / rel
        temp_path: Path | None = None
        try:
            if target.exists():
                raise FileExistsError(f"destination exists and will not be overwritten: {target}")
            target = ensure_safe_parent(output_root, rel)
            expected_hash = sha256_file(backup)
            fd, temp_name = tempfile.mkstemp(prefix=".restore-pending-", dir=target.parent)
            temp_path = Path(temp_name)
            with os.fdopen(fd, "wb") as dst, backup.open("rb") as src:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
                dst.flush()
                os.fsync(dst.fileno())
            if sha256_file(temp_path) != expected_hash:
                raise RuntimeError("restored file SHA-256 differs from backup")
            metadata = manifest_metadata.get(rel.as_posix(), {})
            if "original_mode" not in metadata:
                shutil.copystat(backup, temp_path)
            if "original_mode" in metadata:
                os.chmod(temp_path, int(metadata["original_mode"]))
            if "original_mtime_ns" in metadata:
                atime_ns = int(metadata.get("original_atime_ns", metadata["original_mtime_ns"]))
                mtime_ns = int(metadata["original_mtime_ns"])
                os.utime(temp_path, ns=(atime_ns, mtime_ns))
            try:
                os.link(temp_path, target)
            except FileExistsError:
                raise FileExistsError(f"destination appeared during restore and was left untouched: {target}")
            restored += 1
        except Exception as exc:
            failures += 1
            log_error(args.log, rel.as_posix(), "restore", exc)
            print(f"No restaurado {rel}: {exc}", file=sys.stderr)
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except FileNotFoundError:
                    pass
    print(f"Restaurados: {restored}; fallidos/sin sobrescribir: {failures}.")
    return 0 if failures == 0 else 1


def view_command(args: argparse.Namespace) -> int:
    """Abre el visor de texturas TTPF sin modificar la copia del juego."""
    from texture_viewer import main as viewer_main

    argv = ["--game-folder", str(args.game_folder)]
    if args.list:
        argv.append("--list")
    if args.selftest:
        argv.append("--selftest")
    return viewer_main(argv)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Conversor reversible de texturas con backup verificado obligatorio.")
    commands = parser.add_subparsers(dest="command", required=True)

    scan = commands.add_parser("scan", help="Identifica formatos por contenido y crea inventario CSV.")
    scan.add_argument("--input", type=Path, default=BASE_DIR / "input")
    scan.add_argument("--report", type=Path, default=BASE_DIR / "reports" / "inventory.csv")
    scan.set_defaults(func=scan_command)

    convert = commands.add_parser("convert", help="Respalda y verifica todos los candidatos antes de decodificar.")
    convert.add_argument("--input", type=Path, default=BASE_DIR / "input")
    convert.add_argument("--backup", type=Path, default=BASE_DIR / "backups" / "original_high_resolution")
    convert.add_argument("--temporary", type=Path, default=BASE_DIR / "temporary_png")
    convert.add_argument("--output", type=Path, default=BASE_DIR / "output")
    convert.add_argument("--report", type=Path, default=BASE_DIR / "reports" / "inventory.csv")
    convert.add_argument("--manifest", type=Path, default=BASE_DIR / "reports" / "manifest.json")
    convert.add_argument("--log", type=Path, default=BASE_DIR / "logs" / "texture_optimizer.jsonl")
    convert.add_argument("--max-resolution", type=int, default=1024)
    convert.add_argument("--filter", choices=["lanczos"], default="lanczos")
    convert.add_argument("--dry-run", action="store_true")
    convert.set_defaults(func=convert_command)

    restore = commands.add_parser("restore", help="Restaura archivos desde el backup sin sobrescribir destinos.")
    restore.add_argument("--backup", type=Path, required=True)
    restore.add_argument("--output", type=Path, required=True)
    restore.add_argument("--manifest", type=Path)
    restore.add_argument("--log", type=Path, default=BASE_DIR / "logs" / "texture_optimizer.jsonl")
    restore.set_defaults(func=restore_command)

    view = commands.add_parser("view", help="Americas Textures Visualizer: visor RDS5/ETPF local (solo lectura).")
    view.add_argument("--game-folder", type=Path,
                      default=PROJECT_ROOT / "local-data",
                      help="carpeta de tu copia local (build Xbox Series)")
    view.add_argument("--list", action="store_true", help="listar packs/texturas sin abrir ventana")
    view.add_argument("--selftest", action="store_true", help="probar la decodificación sin ventana")
    view.set_defaults(func=view_command)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if getattr(args, "max_resolution", 1) < 1:
        parser.error("--max-resolution debe ser mayor que cero")
    try:
        return args.func(args)
    except Exception as exc:
        print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
