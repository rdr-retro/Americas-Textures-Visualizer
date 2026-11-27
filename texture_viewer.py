#!/usr/bin/env python3
"""Americas Textures Visualizer: visor local de texturas RDS5/ETPF.

Solo lectura: no escribe en la carpeta del juego, no extrae archivos y no copia
assets al workspace. La decodificación usa la documentación pública del formato
RDS5/ETPF y Pillow para los bloques BCn.
"""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
import io
import math
import struct
import sys
import zlib
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Optional

from PIL import Image, ImageTk
import tkinter as tk
from tkinter import ttk, filedialog

import bcpack

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
DEFAULT_GAME_FOLDER = PROJECT_ROOT / "local-data"

# DXGI_FORMAT -> (nombre, bytes por bloque/píxel). 0 means unsupported.
DXGI: dict[int, tuple[str, int]] = {
    10: ("RGBA16F", 8), 11: ("RGBA16_UNORM", 8),
    28: ("RGBA8", 4), 29: ("RGBA8_sRGB", 4),
    49: ("RG8", 2), 53: ("R16_UNORM", 2), 54: ("R16_FLOAT", 2),
    56: ("R16_UNORM", 2), 57: ("R16_SNORM", 2), 60: ("R8_TYPELESS", 1),
    61: ("R8_UNORM", 1), 62: ("R8_SNORM", 1), 65: ("A8", 1),
    87: ("BGRA8", 4), 88: ("BGRX8", 4), 91: ("BGRA8_sRGB", 4),
    70: ("BC1_TYPELESS", 8), 71: ("BC1_UNORM", 8), 72: ("BC1_sRGB", 8),
    73: ("BC2_TYPELESS", 16), 74: ("BC2_UNORM", 16), 75: ("BC2_sRGB", 16),
    76: ("BC3_TYPELESS", 16), 77: ("BC3_UNORM", 16), 78: ("BC3_sRGB", 16),
    79: ("BC4_TYPELESS", 8), 80: ("BC4_UNORM", 8), 81: ("BC4_SNORM", 8),
    82: ("BC5_TYPELESS", 16), 83: ("BC5_UNORM", 16), 84: ("BC5_SNORM", 16),
    94: ("BC6H_TYPELESS", 16), 95: ("BC6H_UF16", 16), 96: ("BC6H_SF16", 16),
    98: ("BC7_UNORM", 16), 99: ("BC7_UNORM_sRGB", 16),
}

# Pillow solo decodifica los alias UNORM/TYPELESS; mostramos los sRGB como
# valores crudos, sin aplicar gamma dos veces.
PILLOW_DXGI = {72: 71, 75: 74, 78: 77, 81: 80, 94: 95, 99: 98}

BC_FORMATS = set(range(70, 85)) | {94, 95, 96, 98, 99}

# Orden de bits dentro de un micro-tile, de menor a mayor dirección.
# False = SW_4KB_S (tile modes 1-3); True = SW_64KB_D (tile mode 0).
MICRO = {
    # SW_4KB_S (tile modes 1-3): bits de dirección de elemento, de menor a mayor.
    (1, False): "xxxxyyyyyxyx",
    (2, False): "xxxyyyxyxyx",
    (4, False): "xxyyyxyxyx",
    (8, False): "xyyxxyxyx",
    (16, False): "yyxxyxyx",
    # SW_64KB_D (tile mode 0).
    (1, True): "xxxyyyxyyxyxyxyx",
    (2, True): "xxxyyyxyxyxyxyx",
    (4, True): "xxyyxyyxyxyxyx",
    (8, True): "xyxxyyxyxyxyx",
    (16, True): "xyxyyxyxyxyx",
}

# Bit order (axis, bit) inside a 4 KiB brick of a 3D SW_4KB_S texture.
# Fuente: gfx10::equation_3d de la referencia pública SixNG.
EQ3D = {
    1: (("x", 0), ("x", 1), ("z", 0), ("y", 0), ("z", 1), ("y", 1),
        ("x", 2), ("z", 2), ("y", 2), ("x", 3), ("z", 3), ("y", 3)),
    2: (("x", 0), ("z", 0), ("y", 0), ("z", 1), ("y", 1), ("x", 1),
        ("z", 2), ("y", 2), ("x", 2), ("z", 3), ("y", 3)),
    4: (("x", 0), ("y", 0), ("z", 0), ("y", 1), ("x", 1), ("z", 1),
        ("y", 2), ("x", 2), ("z", 2), ("y", 3)),
    8: (("x", 0), ("z", 0), ("y", 0), ("x", 1), ("z", 1), ("y", 1),
        ("x", 2), ("z", 2), ("y", 2)),
    16: (("z", 0), ("y", 0), ("x", 0), ("z", 1), ("y", 1), ("x", 1),
         ("z", 2), ("y", 2)),
}


@dataclass(frozen=True)
class TextureInfo:
    store: str
    index: int
    order: int
    width: int
    height: int
    mips: int
    declared_mips: int
    fmt: int
    r_tile: bool
    page: int
    extra: int
    tile_mode: int
    slices: int
    resource: int
    cube_base: int = 0

    @property
    def format_name(self) -> str:
        return DXGI.get(self.fmt, (f"DXGI_{self.fmt}", 0))[0]

    @property
    def label(self) -> str:
        return f"{self.width}x{self.height} {self.format_name}"

    @property
    def element_size(self) -> int:
        return DXGI.get(self.fmt, ("", 0))[1]

    @property
    def is_block(self) -> bool:
        return self.fmt in BC_FORMATS

    def expected_size(self, level: int = 0) -> int:
        es = self.element_size
        w = max(1, self.width >> level)
        h = max(1, self.height >> level)
        if self.is_block:
            return math.ceil(w / 4) * math.ceil(h / 4) * es
        return w * h * es


@dataclass
class Chunk:
    page: int       # página de 4 KiB tras la cabecera de 0x1000 bytes
    codec: int      # 0x20 = zlib; 0x04..0x1C = BCPack
    offset: int     # offset en el archivo
    length: int     # bytes almacenados, sin padding final
    virtual_size: int = 0

    @property
    def virtual_offset(self) -> int:
        return 0x1000 + self.page * 0x1000


@dataclass
class Store:
    path: Path
    rel: str
    textures: list[TextureInfo]
    pages: dict[int, int]
    next_offset: dict[int, int]
    chunks: list[Chunk]


def find_stores(game_folder: Path) -> list[Path]:
    if not game_folder.is_dir():
        raise FileNotFoundError(f"carpeta no encontrada: {game_folder}")
    found: list[Path] = []
    for path in game_folder.rglob("*.ttpf"):
        if path.is_symlink() or not path.is_file():
            continue
        found.append(path)
    return sorted(found, key=lambda p: p.relative_to(game_folder).as_posix())


def parse_store(path: Path, game_folder: Path, order_base: int) -> Store:
    rel = path.relative_to(game_folder).as_posix()
    pages: dict[int, int] = {}
    chunks: list[Chunk] = []
    with path.open("rb") as fh:
        head = fh.read(24)
        if len(head) < 24 or head[:4] != b"RDS5":
            raise ValueError(f"{rel}: no es un contenedor RDS5")
        count = struct.unpack_from("<I", head, 4)[0]
        index_start = 24
        fh.seek(index_start)
        # Algunos packs gigantes incluyen la marca ETPF dentro de la última
        # entrada del índice: el contador la incluye, pero no es un chunk.
        lookahead = fh.read(count * 8 + 16)
        if len(lookahead) < count * 8:
            raise ValueError(f"{rel}: índice truncado")
        hit = lookahead.find(b"ETPF")
        if 0 <= hit <= count * 8 and hit % 8 == 0:
            marker = index_start + hit
            entry_count = hit // 8
            index_bytes = lookahead[:entry_count * 8]
        else:
            entry_count = count
            index_bytes = lookahead[:count * 8]
            pos = index_start + count * 8
            marker = -1
            scanned = 0
            limit = 8 << 20  # la tabla va tras el índice; no escanear packs enteros
            while scanned < limit:
                fh.seek(pos + scanned)
                chunk = fh.read(min(1 << 20, limit - scanned))
                if not chunk:
                    break
                found = chunk.find(b"ETPF")
                if found >= 0:
                    marker = pos + scanned + found
                    break
                scanned += len(chunk)
            if marker < 0:
                raise ValueError(f"{rel}: tabla ETPF no encontrada")

        entries: list[tuple[int, int, int, int]] = []
        for i in range(entry_count):
            value = struct.unpack_from("<Q", index_bytes, i * 8)[0]
            if not value:
                continue
            a = value & 0xFFFFFFFF
            b = value >> 32
            offset = (a & 0xFFFFFF) * 256
            codec = (a >> 24) & 0x3F
            page = ((b & 0xFFFFF) << 2) | (a >> 30)
            entries.append((offset, page, codec, b >> 20))

        offsets = sorted({off for off, _, _, _ in entries})
        next_offset = {off: (offsets[i + 1] if i + 1 < len(offsets) else path.stat().st_size)
                       for i, off in enumerate(offsets)}
        for off, page, codec, pad in entries:
            end = next_offset[off]
            length = max(0, end - off - pad)
            chunks.append(Chunk(page, codec, off, length))
            if codec == 0x20:
                pages[page] = off

        ordered = sorted(chunks, key=lambda c: c.virtual_offset)
        for i, chunk in enumerate(ordered):
            next_virtual = (ordered[i + 1].virtual_offset if i + 1 < len(ordered)
                            else chunk.virtual_offset + max(chunk.length, 0x1000))
            chunk.virtual_size = max(0, next_virtual - chunk.virtual_offset)

        fh.seek(marker + 8)
        low = fh.read(8)
        if len(low) < 8:
            raise ValueError(f"{rel}: cabecera ETPF truncada")
        tcount, tsize = struct.unpack("<II", low)
        fh.seek(marker + 16)
        table = fh.read(tcount * 16)
        if len(table) != tcount * 16:
            raise ValueError(f"{rel}: tabla de texturas truncada")

    textures: list[TextureInfo] = []
    for i in range(tcount):
        a, c, d, e = struct.unpack_from("<IIII", table, i * 16)
        width = (a & 0x3FFF) + 1
        height = ((a >> 14) & 0x3FFF) + 1
        mips = (a >> 28) + 1
        fmt = (c & 0x3FF) >> 3
        tile_mode = (c >> 24) & 0xF
        slices = ((c >> 10) & 0x3FF) + 1
        resource = (c >> 20) & 0xF
        # `loc` bits 0..20 = primera página de 4 KiB (spec 05-ttpf.md).
        page = d & 0x1FFFFF
        textures.append(TextureInfo(rel, i, order_base + i, width, height,
                                    mips, mips, fmt, tile_mode == 0, page, e,
                                    tile_mode, slices, resource))
    # El campo de mips es incorrecto en ~44,9 K texturas: la longitud real se
    # recupera comparando el espacio virtual hasta la siguiente textura.
    ordered = sorted(chunks, key=lambda c: c.virtual_offset)
    virtuals = [c.virtual_offset for c in ordered]
    starts = sorted({(t.page, virtual_start(t)) for t in textures})
    pages = [page for page, _ in starts]
    resolved: list[TextureInfo] = []
    for i, info in enumerate(textures):
        info = replace(info, mips=infer_mip_count(textures, i, starts, pages, chunks))
        # Los volúmenes 3D del store solo tienen una copia completa; el campo
        # declara mips extra que no existen en el espacio virtual.
        if info.resource == 6:
            info = replace(info, mips=1)
        if 9 <= info.tile_mode <= 12:
            copies = info.tile_mode - 8
            at = bisect_left(virtuals, virtual_start(info))
            if at < len(virtuals) and virtuals[at] == virtual_start(info) \
                    and at + copies - 1 < len(virtuals):
                info = replace(info, cube_base=virtuals[at + copies - 1]
                               - virtual_start(info))
        resolved.append(info)
    return Store(path, rel, resolved, pages, next_offset, chunks)


def load_catalog(game_folder: Path) -> tuple[list[Store], list[TextureInfo]]:
    stores: list[Store] = []
    flat: list[TextureInfo] = []
    order = 0
    for path in find_stores(game_folder):
        try:
            store = parse_store(path, game_folder, order)
        except (OSError, ValueError) as exc:
            print(f"Aviso: {path.name}: {exc}", file=sys.stderr)
            continue
        stores.append(store)
        flat.extend(store.textures)
        order += len(store.textures)
    return stores, flat


def decompress_stream(store: Store, page: int) -> Optional[bytes]:
    offset = store.pages.get(page)
    if offset is None:
        return None
    end = store.next_offset.get(offset, store.path.stat().st_size)
    if end <= offset:
        return None
    try:
        with store.path.open("rb") as fh:
            fh.seek(offset)
            blob = fh.read(end - offset)
        return zlib.decompressobj().decompress(blob)
    except (OSError, zlib.error):
        return None


def select_stream(store: Store, info: TextureInfo, limit: int = 512) -> tuple[bytes, int]:
    """Devuelve (bytes del mip legible más grande, nivel elegido)."""
    start = info.page
    end = start + limit
    candidates: list[tuple[int, int, int, int, bytes, int]] = []
    for page in sorted(store.pages):
        if not (start <= page < end):
            continue
        data = decompress_stream(store, page)
        if not data:
            continue
        level = level_for_size(info, len(data))
        expected = info.expected_size(level)
        candidates.append((0 if len(data) == expected else 1, level,
                           abs(len(data) - expected), page, data, level))
    if not candidates:
        raise ValueError("sin streams zlib en el rango de esta textura")
    candidates.sort(key=lambda item: item[:4])
    best = candidates[0]
    return best[4], best[5]


# DXGI -> identificador del codec BCPack en la tabla de chunks.
BC_CODEC = {
    70: 0x04, 71: 0x04, 72: 0x04,
    76: 0x0C, 77: 0x0C, 78: 0x0C,
    79: 0x10, 80: 0x10, 81: 0x10,
    82: 0x14, 83: 0x14, 84: 0x14,
    94: 0x18, 95: 0x18, 96: 0x18,
    98: 0x1C, 99: 0x1C,
}


def read_chunk(store: Store, chunk: Chunk) -> bytes:
    with store.path.open("rb") as fh:
        fh.seek(chunk.offset)
        return fh.read(chunk.length)


def level_for_size(info: TextureInfo, size: int) -> int:
    level = 0
    while level < 14 and info.expected_size(level) > size:
        level += 1
    return level


def select_bcpack(store: Store, info: TextureInfo, limit: int = 512) -> tuple[bytes, int]:
    """Devuelve el mip BCPack más grande de esta textura, ya descomprimido."""
    codec = BC_CODEC.get(info.fmt)
    if codec is None:
        raise ValueError(f"DXGI {info.fmt} no usa BCPack")
    start = info.page
    end = start + limit
    candidates = [c for c in store.chunks
                  if c.codec == codec and start <= c.page < end and c.virtual_size >= 8]
    if not candidates:
        raise ValueError("sin chunks BCPack en el rango de esta textura")
    candidates.sort(key=lambda c: c.virtual_size, reverse=True)
    errors = []
    for chunk in candidates:
        try:
            raw = read_chunk(store, chunk)
            data = bcpack.decode_chunk(raw, chunk.codec, chunk.virtual_size)
        except Exception as exc:  # probar el siguiente chunk del rango
            errors.append(f"{type(exc).__name__}: {exc}")
            continue
        return data, level_for_size(info, len(data))
    raise ValueError("BCPack no disponible: " + "; ".join(errors[:2]))


def chunk_data(store: Store, chunk: Chunk) -> Optional[bytes]:
    """Descomprime un chunk zlib, o desempaqueta un chunk BCPack BC1."""
    if chunk.codec == 0x20:
        return decompress_stream(store, chunk.page)
    if chunk.codec == 0x04:
        try:
            return bcpack.decode_chunk(read_chunk(store, chunk), 0x04, chunk.virtual_size)
        except Exception:
            return None
    return None


def select_containing(store: Store, info: TextureInfo, window: int = 32) -> tuple[bytes, int]:
    """Busca datos aunque el page de la textura caiga dentro de un chunk grande."""
    candidates: list[tuple[int, int, int, bytes, int]] = []
    for chunk in store.chunks:
        pages = max(1, math.ceil(chunk.virtual_size / 4096))
        if not (chunk.page - window <= info.page < chunk.page + pages + window):
            continue
        data = chunk_data(store, chunk)
        if not data:
            continue
        offset = max(0, (info.page - chunk.page) * 4096)
        if offset >= len(data):
            continue
        remaining = len(data) - offset
        level = level_for_size(info, remaining)
        exact = next((lv for lv in range(min(info.mips, 15))
                      if info.expected_size(lv) == remaining), None)
        if exact is not None:
            level = exact
        need = info.expected_size(level)
        candidates.append((0 if exact is not None else 1, level,
                           abs(chunk.page - info.page), data[offset:offset + need], level))
    if not candidates:
        raise ValueError("sin datos para esta textura en chunks cercanos")
    candidates.sort(key=lambda item: item[:3])
    return candidates[0][3], candidates[0][4]


def select_texture_data(store: Store, info: TextureInfo) -> tuple[bytes, int, "MipPlace", str]:
    """Devuelve el mip más grande legible con su posición dentro del tile."""
    layout = mip_chain(info)
    if layout is None:
        raise ValueError(" distribución de mips no soportada")
    places, _total = layout
    errors: list[str] = []
    for level in range(len(places)):
        place = places[level]
        data = read_virtual(store, info, place.off, place.length)
        if data is None or len(data) != place.length:
            errors.append(f"mip {level}: rango ilegible")
            continue
        return data, level, place, "virtual"
    raise ValueError("; ".join(errors[:3]) or "sin mips legibles")


def swizzle_index(tx: int, ty: int, pattern: str, total_bits: int) -> int:
    idx = 0
    xb = yb = 0
    for i, axis in enumerate(pattern):
        bit = ((tx >> xb) & 1) if axis == "x" else ((ty >> yb) & 1)
        idx |= bit << i
        if axis == "x":
            xb += 1
        else:
            yb += 1
    axis = "y"
    for i in range(len(pattern), total_bits):
        bit = ((tx >> xb) & 1) if axis == "x" else ((ty >> yb) & 1)
        idx |= bit << i
        if axis == "x":
            xb += 1
        else:
            yb += 1
        axis = "y" if axis == "x" else "x"
    return idx


@lru_cache(maxsize=64)
def tile_dimensions(es: int, r_tile: bool, tile_size: int) -> tuple[int, int, int, list[int]]:
    pattern = MICRO.get((es, r_tile))
    if pattern is None:
        raise ValueError(f"elemento de {es} bytes no soportado")
    elements = tile_size // es
    total_bits = elements.bit_length() - 1
    if len(pattern) != total_bits:
        raise ValueError(
            f"patrón de {es} bytes con {len(pattern)} bits; se esperaban {total_bits}")
    xbits = pattern.count("x")
    ybits = pattern.count("y")
    tw, th = 1 << xbits, 1 << ybits
    lookup = [swizzle_index(x, y, pattern, total_bits)
              for y in range(th) for x in range(tw)]
    return tw, th, elements, lookup


@dataclass(frozen=True)
class MipPlace:
    """Posición de un mip dentro de la cadena Gfx10."""

    w: int          # elementos (bloques BCn) del mip recortado
    h: int
    off: int        # byte offset dentro de la textura
    length: int     # bytes que ocupa en la cadena
    pw: int         # anchura de la región alineada a tiles
    ph: int
    ox: int = 0     # origen dentro de la región (solo mip tail)
    oy: int = 0
    eq3d: Optional[tuple[tuple[str, int], ...]] = None
    bd: int = 1


def virtual_start(info: TextureInfo) -> int:
    return 0x1000 + info.page * 0x1000


@lru_cache(maxsize=8192)
def mip_chain(info: TextureInfo, mips: Optional[int] = None
              ) -> Optional[tuple[list[MipPlace], int]]:
    """Cadena de mips Gfx10, smallest-first, con mip tail y padding."""
    es = info.element_size
    if es not in (1, 2, 4, 8, 16):
        return None
    tile_size = 65536 if info.r_tile else 4096
    if info.resource == 6:
        # Volumen 3D: una sola copia completa, ladrillos x*y*z y orden S3.
        eq = EQ3D.get(es)
        if eq is None or info.r_tile:
            return None
        nx = sum(1 for axis, _ in eq if axis == "x")
        ny = sum(1 for axis, _ in eq if axis == "y")
        nz = sum(1 for axis, _ in eq if axis == "z")
        brick_w, brick_h, brick_d = 1 << nx, 1 << ny, 1 << nz
        if brick_w * brick_h * brick_d != tile_size // es:
            return None
        pw = math.ceil(info.width / brick_w) * brick_w
        ph = math.ceil(info.height / brick_h) * brick_h
        layer = math.ceil(info.width / brick_w) * math.ceil(info.height / brick_h) * tile_size
        total = layer * math.ceil(max(1, info.slices) / brick_d)
        place = MipPlace(info.width, info.height, 0, total, pw, ph, 0, 0,
                         eq, brick_d)
        return [place], total
    bw, bh, _elements, _lookup = tile_dimensions(es, info.r_tile, tile_size)
    max_tail = 12 if tile_size == 65536 else 8
    nm = max(1, min(32, info.mips if mips is None else mips))
    div = 4 if info.is_block else 1
    # addrlib divide primero por el tamaño de bloque BCn y luego desplaza:
    # ceil(w / 4) >> i, no ceil((w >> i) / 4).
    base_w, base_h = math.ceil(info.width / div), math.ceil(info.height / div)
    dims = [(max(1, base_w >> i), max(1, base_h >> i))
            for i in range(nm)]

    if nm == 1:
        first = 1
    else:
        first = nm
        for i, (ew, eh) in enumerate(dims):
            if ew <= bw // 2 and eh <= bh and nm - i <= max_tail:
                first = i
                break

    places: list[Optional[MipPlace]] = [None] * nm
    pos = tile_size if first < nm else 0
    for i in range(first - 1, -1, -1):
        ew, eh = dims[i]
        pw = math.ceil(ew / bw) * bw
        ph = math.ceil(eh / bh) * bh
        length = pw * ph * es
        places[i] = MipPlace(ew, eh, pos, length, pw, ph)
        pos += length

    unit = {16: (4, 4), 8: (8, 4), 4: (8, 8), 2: (16, 8), 1: (16, 16)}[es]
    for k in range(first, nm):
        m = max_tail - 1 - (k - first)
        at = (16 << m) if m > 6 else (m << 8)
        morton = at >> 8
        mx = my = 0
        for bit in range(8):
            my |= ((morton >> (2 * bit)) & 1) << bit
            mx |= ((morton >> (2 * bit + 1)) & 1) << bit
        ew, eh = dims[k]
        places[k] = MipPlace(ew, eh, 0, tile_size, bw, bh,
                             mx * unit[0], my * unit[1])

    # Cubemaps (tile modes 9-12): cada copia guarda las 6 caras completas
    # (slice-major), así que la cara 0 de cada mip está en base + off, sin
    # multiplicar por el número de caras. `cube_base` es el inicio de la
    # última copia, que es la que contiene la cadena completa.
    if 9 <= info.tile_mode <= 12:
        copies = info.tile_mode - 8
        first = 1 if nm == 1 else next(
            (i for i, p in enumerate(places) if p.off == 0), nm)
        tail = first < nm
        units = first + int(tail)
        if copies > units:
            return None
        slices = max(1, info.slices)
        if info.cube_base:
            base = info.cube_base
        else:
            def chain_bytes(j: int) -> int:
                if tail and j == 0:
                    return tile_size
                m = first - (j + 1 - int(tail))
                p = places[m]
                return p.off + p.length

            base = 0
            for c in range(copies - 1):
                size = slices * chain_bytes(units - copies + c)
                if size > 128 << 10:
                    size = math.ceil(size / 65536) * 65536
                base += size
        places = [replace(p, off=base + p.off) for p in places]
        return places, base + pos * slices

    # Los arrays guardan todos los slices de cada mip seguidos: el offset del
    # mip se multiplica por el número de slices; el slice 0 queda en off 0.
    slices = info.slices if info.resource == 10 else 1
    slices = max(1, slices)
    if slices > 1:
        places = [replace(p, off=p.off * slices) for p in places if p is not None]
        pos *= slices
    return [p for p in places if p is not None], pos


def infer_mip_count(textures: list[TextureInfo], index: int,
                    starts: Optional[list[tuple[int, int]]] = None,
                    pages: Optional[list[int]] = None,
                    chunks: Optional[list[Chunk]] = None) -> int:
    """Corrige el campo de mips solo cuando el hueco encaja sin ambigüedad."""
    info = textures[index]
    declared = max(1, info.declared_mips)
    full = max(1, max(info.width, info.height).bit_length())
    # Regla pública de ttpf.rs: los cubemaps suman copias − 1 al campo y los
    # volúmenes 3D y los tiles 1 con campo 1 tienen una sola mip.
    if info.resource == 6:
        return declared
    if 9 <= info.tile_mode <= 12:
        return max(1, min(full, declared + info.tile_mode - 9))
    if info.tile_mode == 1 and declared == 2:
        declared = 1
    if starts is None:
        starts = sorted({(t.page, virtual_start(t)) for t in textures})
    if pages is None:
        pages = [page for page, _ in starts]
    own = mip_chain(info, declared)
    pos = bisect_right(pages, info.page)
    next_start = starts[pos][1] if pos < len(starts) else None
    if next_start is None:
        # La última textura no tiene vecina: el tamaño del chunk que la
        # contiene es la única cota fiable (los chunks vacíos no cuentan).
        if chunks:
            vs = virtual_start(info)
            coverage = max((c.virtual_size for c in chunks
                            if c.virtual_offset == vs and c.virtual_size > 0),
                           default=0)
            if coverage:
                fits = [m for m in range(1, full + 1)
                        if (lay := mip_chain(info, m)) and lay[1] == coverage]
                # Varios recuentos pueden dar el mismo tamaño cuando los
                # últimos mips ya son 1x1: el primero es el que empieza la cola.
                if fits:
                    return fits[0]
        return declared
    gap = next_start - virtual_start(info)
    if gap <= 0 or (own and own[1] == gap):
        return declared
    fits = [m for m in range(1, full + 1)
            if (lay := mip_chain(info, m)) and lay[1] == gap]
    # Añadir mips por debajo de 1x1 no cambia el tamaño: varios recuentos
    # explican el mismo hueco, pero el menor es el que coloca la cola y los
    # mips grandes en su sitio.
    return fits[0] if fits else declared


def chunk_payload(store: Store, chunk: Chunk) -> Optional[bytes]:
    with store.path.open("rb") as fh:
        fh.seek(chunk.offset)
        raw = fh.read(chunk.length)
    if chunk.codec == 0x20:
        try:
            return zlib.decompressobj().decompress(raw)
        except zlib.error:
            return None
    if chunk.codec == 0x00:
        return raw
    if chunk.codec in bcpack.BC_CODECS:
        try:
            return bcpack.decode_chunk(raw, chunk.codec, chunk.virtual_size)
        except Exception:
            return None
    return None


def read_virtual(store: Store, info: TextureInfo, offset: int,
                 length: int) -> Optional[bytes]:
    """Recoge un rango de bytes virtuales de la textura desde sus chunks."""
    if length <= 0:
        return b""
    start = virtual_start(info) + offset
    end = start + length
    out = bytearray()
    pos = start
    for chunk in sorted(store.chunks, key=lambda c: c.virtual_offset):
        if chunk.virtual_offset >= end:
            break
        if chunk.virtual_offset + chunk.virtual_size <= pos:
            continue
        if chunk.virtual_offset > pos:
            return None  # hueco: este mip no está completamente legible
        data = chunk_payload(store, chunk)
        if data is None:
            return None
        lo = max(pos, chunk.virtual_offset)
        hi = min(end, chunk.virtual_offset + len(data))
        if hi <= lo:
            continue
        out.extend(data[lo - chunk.virtual_offset:hi - chunk.virtual_offset])
        pos = hi
        if pos >= end:
            break
    return bytes(out) if pos == end else None


def eq3d_index(x: int, y: int, z: int,
               eq: tuple[tuple[str, int], ...]) -> int:
    index = 0
    for bit, (axis, shift) in enumerate(eq):
        coord = x if axis == "x" else y if axis == "y" else z
        index |= ((coord >> shift) & 1) << bit
    return index


def detile(data: bytes, bw: int, bh: int, es: int, r_tile: bool,
           tile_size: int, ox: int = 0, oy: int = 0,
           out_w: Optional[int] = None, out_h: Optional[int] = None,
           eq3d: Optional[tuple[tuple[str, int], ...]] = None) -> bytes:
    """Desenreda una región alineada y recorta el mip en (ox, oy)."""
    if es not in (1, 2, 4, 8, 16):
        raise ValueError(f"formato no soportado ({es} bytes)")
    if eq3d is not None:
        tw = sum(1 for axis, _ in eq3d if axis == "x")
        th = sum(1 for axis, _ in eq3d if axis == "y")
        tw, th = 1 << tw, 1 << th
        elements = tile_size // es
        lookup = [eq3d_index(x, y, 0, eq3d)
                  for y in range(th) for x in range(tw)]
    else:
        tw, th, elements, lookup = tile_dimensions(es, r_tile, tile_size)
    tiles_per_row = max(1, math.ceil(bw / tw))
    needed = tiles_per_row * math.ceil(bh / th) * tile_size
    if len(data) < needed:
        data = data + bytes(needed - len(data))
    ow = bw if out_w is None else out_w
    oh = bh if out_h is None else out_h
    out = bytearray(ow * oh * es)
    for iy in range(oh):
        sy = oy + iy
        ty, tile_y = sy % th, sy // th
        row = iy * ow * es
        base_tile = tile_y * tiles_per_row
        for ix in range(ow):
            sx = ox + ix
            tx, tile_x = sx % tw, sx // tw
            src = ((base_tile + tile_x) * elements + lookup[ty * tw + tx]) * es
            dst = row + ix * es
            out[dst:dst + es] = data[src:src + es]
    return bytes(out)


def make_dds(width: int, height: int, dxgi: int, pixels: bytes) -> bytes:
    header = bytearray(128)
    struct.pack_into("<4sI", header, 0, b"DDS ", 124)
    struct.pack_into("<I", header, 8, 0x1 | 0x2 | 0x4 | 0x1000)
    struct.pack_into("<II", header, 12, height, width)
    struct.pack_into("<I", header, 28, 1)
    struct.pack_into("<I", header, 76, 32)
    struct.pack_into("<I", header, 80, 0x4)  # DDPF_FOURCC
    struct.pack_into("<4s", header, 84, b"DX10")
    struct.pack_into("<I", header, 108, 0x1000)
    dx10 = struct.pack("<IIIII", dxgi, 3, 0, 1, 0)
    return bytes(header) + dx10 + pixels


def decode_uncompressed(data: bytes, width: int, height: int, fmt: int) -> Image.Image:
    count = width * height
    if fmt in (28, 29):
        return Image.frombytes("RGBA", (width, height), data[:count * 4])
    if fmt in (87, 91):
        raw = bytearray(data[:count * 4])
        for i in range(0, len(raw), 4):
            raw[i], raw[i + 2] = raw[i + 2], raw[i]
        return Image.frombytes("RGBA", (width, height), bytes(raw))
    if fmt == 88:
        src = data[:count * 4]
        raw = bytearray(count * 4)
        for i in range(count):
            j = i * 4
            raw[j:j + 4] = bytes((src[j + 2], src[j + 1], src[j], 255))
        return Image.frombytes("RGBA", (width, height), bytes(raw))
    if fmt == 10:
        raw = bytearray(count * 4)
        for i in range(count):
            for c in range(4):
                value = struct.unpack_from("<e", data, i * 8 + c * 2)[0]
                raw[i * 4 + c] = max(0, min(255, int(value * 255 + 0.5)))
        return Image.frombytes("RGBA", (width, height), bytes(raw))
    if fmt == 11:
        raw = bytearray(count * 4)
        for i in range(count):
            for c in range(4):
                raw[i * 4 + c] = struct.unpack_from("<H", data, i * 8 + c * 2)[0] >> 8
        return Image.frombytes("RGBA", (width, height), bytes(raw))
    if fmt in (53, 54, 56, 57):
        raw = bytearray(count * 4)
        for i in range(count):
            if fmt == 54:
                value = struct.unpack_from("<e", data, i * 2)[0]
                gray = max(0, min(255, int(value * 255 + 0.5)))
            elif fmt == 57:
                gray = (struct.unpack_from("<h", data, i * 2)[0] + 32768) >> 8
            else:
                gray = struct.unpack_from("<H", data, i * 2)[0] >> 8
            raw[i * 4:i * 4 + 4] = bytes((gray, gray, gray, 255))
        return Image.frombytes("RGBA", (width, height), bytes(raw))
    if fmt == 49:
        raw = bytearray(count * 4)
        for i in range(count):
            raw[i * 4:i * 4 + 4] = bytes((data[i * 2], data[i * 2 + 1], 0, 255))
        return Image.frombytes("RGBA", (width, height), bytes(raw))
    if fmt in (60, 61, 62):
        raw = bytearray(count * 4)
        for i in range(count):
            value = data[i]
            if fmt == 62:
                value = (struct.unpack_from("<b", data, i)[0] + 128) & 0xFF
            raw[i * 4:i * 4 + 4] = bytes((value, value, value, 255))
        return Image.frombytes("RGBA", (width, height), bytes(raw))
    if fmt == 65:
        raw = bytearray(count * 4)
        for i in range(count):
            a = data[i]
            # A8_UNORM: el byte es alpha; RGB debe quedar opaco en blanco.
            raw[i * 4:i * 4 + 4] = bytes((255, 255, 255, a))
        return Image.frombytes("RGBA", (width, height), bytes(raw))
    raise ValueError(f"DXGI {fmt} sin decodificador directo")


@lru_cache(maxsize=1)
def bc5_z_table() -> list[list[int]]:
    """Z reconstruida para BC5, igual que la referencia pública."""
    table: list[list[int]] = []
    for r in range(256):
        x = r * (2.0 / 255.0) - 1.0
        row: list[int] = []
        for g in range(256):
            y = g * (2.0 / 255.0) - 1.0
            z = math.sqrt(max(0.0, 1.0 - x * x - y * y))
            row.append(min(255, int(z * 127.5 + 127.5 + 0.5)))
        table.append(row)
    return table


def decode_texture(store: Store, info: TextureInfo) -> tuple[Image.Image, int]:
    data, level, place, _source = select_texture_data(store, info)
    es = info.element_size
    if not es:
        raise ValueError(f"DXGI {info.fmt} no soportado por el visor")
    tile_size = 65536 if info.r_tile else 4096
    linear = detile(data, place.pw, place.ph, es, info.r_tile, tile_size,
                    place.ox, place.oy, place.w, place.h, place.eq3d)
    expected = place.w * place.h * es
    if not info.is_block:
        image = decode_uncompressed(linear[:expected], place.w, place.h, info.fmt)
    else:
        width = max(1, info.width >> level)
        height = max(1, info.height >> level)
        dxgi = PILLOW_DXGI.get(info.fmt, info.fmt)
        image = Image.open(io.BytesIO(make_dds(width, height, dxgi, linear[:expected])))
        image.load()
    image = image.convert("RGBA")
    if info.fmt in (82, 83, 84):
        # Pillow deja B=0 en BC5; la referencia reconstruye Z desde R/G.
        table = bc5_z_table()
        raw = bytearray(image.tobytes())
        for i in range(0, len(raw), 4):
            raw[i + 2] = table[raw[i]][raw[i + 1]]
        image = Image.frombytes("RGBA", image.size, bytes(raw))
    return image, level


class ViewerApp:
    def __init__(self, root: tk.Tk, game_folder: Path, catalog: list[TextureInfo],
                 stores: list[Store]) -> None:
        self.root = root
        self.game_folder = game_folder
        self.catalog = catalog
        self.stores = {s.rel: s for s in stores}
        self.by_id: dict[str, TextureInfo] = {}
        self.current: Optional[TextureInfo] = None
        self.base_image: Optional[Image.Image] = None
        self.photo: Optional[ImageTk.PhotoImage] = None
        self.zoom = 1.0
        self.root.title(f"Americas Textures Visualizer — {game_folder.name}")
        self.root.geometry("1180x760")
        self._build_ui()
        self._populate()

    def _build_ui(self) -> None:
        top = ttk.Frame(self.root, padding=6)
        top.pack(side=tk.TOP, fill=tk.X)
        ttk.Button(top, text="Carpeta de datos…", command=self.choose_folder).pack(side=tk.LEFT)
        ttk.Label(top, textvariable=tk.StringVar(value=str(self.game_folder))).pack(
            side=tk.LEFT, padx=8)
        self.count_var = tk.StringVar(value="")
        ttk.Label(top, textvariable=self.count_var).pack(side=tk.RIGHT)

        filt = ttk.Frame(self.root, padding=(6, 0))
        filt.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(filt, text="Filtrar:").pack(side=tk.LEFT)
        self.filter_var = tk.StringVar()
        entry = ttk.Entry(filt, textvariable=self.filter_var, width=50)
        entry.pack(side=tk.LEFT, padx=6)
        entry.bind("<KeyRelease>", lambda _e: self._populate())
        ttk.Button(filt, text="Limpiar", command=lambda: (self.filter_var.set(""),
                                                          self._populate())).pack(side=tk.LEFT)

        pane = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        pane.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        left = ttk.Frame(pane, width=430)
        columns = ("order", "label", "fmt", "mips", "page")
        self.tree = ttk.Treeview(left, columns=columns, show="headings", selectmode="browse")
        for key, text, width in (("order", "#", 64), ("label", "Textura", 190),
                                 ("fmt", "Formato", 80), ("mips", "Mips", 45),
                                 ("page", "Pág", 55)):
            self.tree.heading(key, text=text)
            self.tree.column(key, width=width, anchor=tk.W)
        scroll = ttk.Scrollbar(left, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        pane.add(left, weight=1)

        right = ttk.Frame(pane)
        tools = ttk.Frame(right, padding=4)
        tools.pack(side=tk.TOP, fill=tk.X)
        for text, cmd in (("Ajustar", self.fit), ("100%", self.actual),
                          ("+", self.zoom_in), ("-", self.zoom_out)):
            ttk.Button(tools, text=text, command=cmd).pack(side=tk.LEFT, padx=3)
        self.zoom_var = tk.StringVar(value="—")
        ttk.Label(tools, textvariable=self.zoom_var).pack(side=tk.LEFT, padx=8)

        area = ttk.Frame(right)
        area.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.canvas = tk.Canvas(area, bg="#202124", highlightthickness=0)
        hscroll = ttk.Scrollbar(area, orient=tk.HORIZONTAL, command=self.canvas.xview)
        vscroll = ttk.Scrollbar(area, orient=tk.VERTICAL, command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=hscroll.set, yscrollcommand=vscroll.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vscroll.grid(row=0, column=1, sticky="ns")
        hscroll.grid(row=1, column=0, sticky="ew")
        area.rowconfigure(0, weight=1)
        area.columnconfigure(0, weight=1)
        self.canvas.bind("<Control-MouseWheel>", self.on_wheel_zoom)
        pane.add(right, weight=3)

        self.status_var = tk.StringVar(value="Elige una textura para verla.")
        ttk.Label(self.root, textvariable=self.status_var, padding=(6, 4),
                  anchor=tk.W).pack(side=tk.BOTTOM, fill=tk.X)

    def _populate(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.by_id.clear()
        needle = self.filter_var.get().strip().lower()
        shown = 0
        for info in self.catalog:
            if needle and needle not in f"{info.store} {info.label}".lower():
                continue
            iid = f"t{info.order}"
            self.by_id[iid] = info
            self.tree.insert("", tk.END, iid=iid,
                             values=(info.order + 1, info.label, info.format_name,
                                     info.mips, info.page))
            shown += 1
        self.count_var.set(f"{shown} / {len(self.catalog)} texturas")

    def choose_folder(self) -> None:
        folder = filedialog.askdirectory(initialdir=str(self.game_folder),
                                         title="Carpeta de datos de tu copia local")
        if not folder:
            return
        try:
            stores, catalog = load_catalog(Path(folder))
        except Exception as exc:
            self.status_var.set(f"Error al leer la carpeta: {exc}")
            return
        self.game_folder = Path(folder)
        self.stores = {s.rel: s for s in stores}
        self.catalog = catalog
        self.current = None
        self.base_image = None
        self.canvas.delete("all")
        self._populate()
        self.status_var.set(f"Carpeta cargada: {len(stores)} packs, {len(catalog)} texturas")

    def on_select(self, _event: tk.Event) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        info = self.by_id.get(selected[0])
        if info is None:
            return
        self.current = info
        store = self.stores.get(info.store)
        self.status_var.set(f"Decodificando {info.store} #{info.index}…")
        self.root.update_idletasks()
        if store is None:
            self.status_var.set("Pack no disponible")
            return
        try:
            image, level = decode_texture(store, info)
        except Exception as exc:
            self.status_var.set(f"No se pudo decodificar: {type(exc).__name__}: {exc}")
            return
        self.base_image = image
        self.zoom = 1.0
        suffix = f" (mip {level}, {max(1, info.width >> level)}x{max(1, info.height >> level)})" if level else ""
        self.status_var.set(f"{info.store}  #{info.index}  {info.label}  "
                            f"{info.mips} mips  página {info.page}{suffix}")
        self.fit()

    def _render(self) -> None:
        self.canvas.delete("all")
        if self.base_image is None:
            self.zoom_var.set("—")
            return
        w = max(1, int(self.base_image.width * self.zoom))
        h = max(1, int(self.base_image.height * self.zoom))
        # Al ampliar texturas pequeñas, LANCZOS interpola alfa y color y
        # inventa tonos que no están en el original (halos en máscaras 0/239).
        # Vecino más cercano conserva los píxeles exactos; para reducir se
        # mantiene LANCZOS.
        resample = (Image.Resampling.NEAREST if self.zoom > 1.0
                    else Image.Resampling.LANCZOS)
        img = self.base_image if self.zoom == 1.0 else self.base_image.resize(
            (w, h), resample)
        self.photo = ImageTk.PhotoImage(img)
        self.canvas.create_image(0, 0, anchor=tk.NW, image=self.photo)
        self.canvas.configure(scrollregion=(0, 0, w, h))
        self.zoom_var.set(f"{self.zoom * 100:.0f}%")

    def fit(self) -> None:
        if self.base_image is None:
            return
        self.canvas.update_idletasks()
        rw = max(1, self.canvas.winfo_width() - 4)
        rh = max(1, self.canvas.winfo_height() - 4)
        self.zoom = min(rw / self.base_image.width, rh / self.base_image.height)
        self._render()

    def actual(self) -> None:
        self.zoom = 1.0
        self._render()

    def zoom_in(self) -> None:
        self.zoom = min(8.0, self.zoom * 1.25)
        self._render()

    def zoom_out(self) -> None:
        self.zoom = max(0.02, self.zoom / 1.25)
        self._render()

    def on_wheel_zoom(self, event: tk.Event) -> None:
        self.zoom = max(0.02, min(8.0, self.zoom * (1.25 if event.delta > 0 else 0.8)))
        self._render()


def list_mode(game_folder: Path) -> int:
    stores, catalog = load_catalog(game_folder)
    print(f"Carpeta: {game_folder}")
    print(f"Packs: {len(stores)}; texturas: {len(catalog)}")
    for store in stores:
        print(f"  {store.rel}: {len(store.textures)}")
    print("Primeras 10 en orden:")
    for info in catalog[:10]:
        print(f"  {info.order + 1:6d}  {info.store}  #{info.index:<4d}  {info.label}")
    return 0


def selftest(game_folder: Path) -> int:
    stores, catalog = load_catalog(game_folder)
    if not catalog:
        raise RuntimeError("no se encontraron texturas")
    store = next(s for s in stores if s.textures)
    info = store.textures[0]
    image, level = decode_texture(store, info)
    root = tk.Tk()
    root.withdraw()
    photo = ImageTk.PhotoImage(image)
    root.destroy()
    print(f"OK: {len(stores)} packs, {len(catalog)} texturas; "
          f"primera={info.store} #{info.index} {info.label} "
          f"mip={level} imagen={image.size} photo={photo.width()}x{photo.height()}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Americas Textures Visualizer: visor RDS5/ETPF (solo lectura).")
    parser.add_argument("--game-folder", type=Path, default=DEFAULT_GAME_FOLDER,
                        help="carpeta de tu copia local")
    parser.add_argument("--list", action="store_true", help="listar sin abrir ventana")
    parser.add_argument("--selftest", action="store_true", help="probar decodificación sin ventana")
    args = parser.parse_args(argv)
    if args.list:
        return list_mode(args.game_folder)
    if args.selftest:
        return selftest(args.game_folder)
    stores, catalog = load_catalog(args.game_folder)
    if not catalog:
        print("No se encontraron texturas .ttpf en esa carpeta.", file=sys.stderr)
        return 1
    root = tk.Tk()
    app = ViewerApp(root, args.game_folder, catalog, stores)
    app.root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
