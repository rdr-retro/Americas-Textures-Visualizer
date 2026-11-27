#!/usr/bin/env python3
"""Decodificador BCPack (BC1) para el visor de texturas TTPF.

Implementación propia a partir de tablas públicas de formatos BCn
(`formats/06-bcpack.md`, `06a-bcpack-tables.md` y sus JSON). No contiene
datos del juego: las tablas son ajustes publicados contra mips vecinos.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

BASE = Path(__file__).resolve().parent
MODEL_DATA = json.loads((BASE / "bcpack-tables.json").read_text())
FITTED = json.loads((BASE / "bcpack-fitted-tables.json").read_text())

L = 1 << 24
MASK32 = 0xFFFFFFFF

MODEL_CACHE: dict[tuple[int, int], list[dict]] = {}
for _m in MODEL_DATA["rans_models"]["models"]:
    MODEL_CACHE[(_m["eab"], _m["q"])] = _m["segments"]

BC1_PRESETS = FITTED["bc1"]["presets"] if "presets" in FITTED["bc1"] else None
if BC1_PRESETS is None:
    # El JSON separa los slots base y los reajustes (window_overrides).
    BC1_PRESETS = MODEL_DATA["bc1"]["presets"]["slots"]
    for _slot, _values in FITTED["bc1"]["window_overrides"].items():
        BC1_PRESETS[int(_slot)] = _values
BC1_CODEBOOK = MODEL_DATA["bc1"]["selector_codebook"]["entries"]


class Lane:
    """Estado de un lane rANS reloj a reloj, tal como lo alimenta el hardware."""

    __slots__ = ("index", "alphabet_bits", "target", "phase", "byte", "stalled",
                 "symbol", "symbol_ready", "in_remaining", "out_remaining",
                 "p0", "p1", "long_header", "flush", "q", "eab",
                 "done", "go", "symbols", "final")

    def __init__(self, index: int, width: int, total: int) -> None:
        self.index = index
        self.alphabet_bits = width - 1
        self.target = total
        self.phase = "idle"
        self.byte: Optional[int] = None
        self.stalled = False
        self.symbol = 0
        self.symbol_ready = False
        self.in_remaining = 0
        self.out_remaining = total
        self.p0 = 0
        self.p1 = 0
        self.long_header = False
        self.flush = False
        self.q = 0
        self.eab = 0
        self.done = False
        self.go = True
        self.symbols: list[int] = []
        self.final: Optional[int] = None

    def wants_byte(self) -> bool:
        if self.byte is not None:
            return False
        return (self.phase in ("header0", "header1", "header2")
                or (self.phase == "process" and self.in_remaining > 0))


def unzigzag_distance(value: int) -> int:
    return value >> 1 if value % 2 == 0 else 255 - (value >> 1)


def unzigzag_signed(value: int) -> int:
    return value >> 1 if value % 2 == 0 else -((value >> 1) + 1)


def decode_symbol(x: int, eab: int, q: int) -> tuple[int, int]:
    cf = x & 0xFFFF
    segments = MODEL_CACHE[(eab, q)]
    for seg in segments:
        first = seg["first_symbol"]
        count = seg["symbols"]
        base = seg["base"]
        freq = seg["freq"]
        # Los intervalos están módulo 65536: los cumulativos pueden envolver.
        step = ((cf - base) & 0xFFFF) // freq
        if step < count:
            symbol = first + step
            cum = (base + step * freq) & 0xFFFF
            if cum == 0:
                freq -= 1
                cum = 1
            return symbol, (freq * (x >> 16) + cf - cum) & MASK32
    raise ValueError(f"cf {cf} fuera del modelo eab={eab} q={q}")


def advance_state(lane: Lane, x: int, symbol: int) -> int:
    """Aplica la actualización rANS-forward para el símbolo ya entregado."""
    _, new_x = decode_symbol(x, lane.eab, lane.q)
    return new_x


def rANS_lanes(data: bytes, widths: list[int], total: int) -> list[list[int]]:
    """Decodifica un vector de símbolos por lane desde el stream compartido.

    El reloj sigue la especificación pública 06-bcpack.md: fase 0 actualiza
    estados, sirve hasta ocho bytes en orden de lane y entrega símbolos; fase 1
    analiza cabeceras, renormaliza y decodifica un símbolo por lane. Los
    símbolos salen en vectores sincronizados: todos los lanes activos deben
    tener uno preparado antes de liberar la fila.
    """
    lanes = [Lane(i, width, total) for i, width in enumerate(widths)]
    slots = [False] * len(lanes)
    stream_pos = 0
    cycle = 0
    max_cycles = 64 * (sum(total for _ in widths) + len(data)) + 1000
    last_progress: Optional[tuple] = None
    last_change = 0

    while cycle < max_cycles:
        # Fase 0: servir peticiones, actualizar estados y entregar símbolos.
        served = 0
        for lane in lanes:
            blocked = lane.symbol_ready and slots[lane.index]
            need = lane.wants_byte()
            request = need and not blocked
            valid = False
            if request and served < 8 and stream_pos < len(data):
                lane.byte = data[stream_pos]
                stream_pos += 1
                served += 1
                valid = True
            lane.stalled = (need and not valid) or blocked
            if lane.stalled:
                continue
            if lane.phase in ("process", "drain"):
                lane.p0 = advance_state(lane, lane.p1, lane.symbol) if lane.symbol_ready else lane.p1
            if lane.symbol_ready:
                slots[lane.index] = True
                lane.symbols.append(lane.symbol)
                lane.symbol_ready = False

        # Fase 1: cabecera de fragmento, renormalización y decodificación.
        for lane in lanes:
            if lane.stalled:
                continue
            phase = lane.phase
            if phase == "idle":
                if lane.go:
                    lane.go = False
                    lane.phase = "header0"
                    lane.out_remaining = lane.target
                    lane.p0 = lane.p1 = 0
            elif phase == "header0":
                if lane.byte is not None:
                    head = lane.byte
                    lane.byte = None
                    lane.q = head & 0x0F
                    lane.long_header = bool(head & 0x20)
                    lane.flush = bool(head & 0x10)
                    eab = lane.alphabet_bits - ((head >> 6) & 3)
                    if eab < 0:
                        eab &= 15
                    lane.eab = eab if eab < 10 else 9
                    if lane.eab > 8:
                        raise ValueError(f"lane {lane.index}: eab {lane.eab} fuera de rango")
                    lane.phase = "header1"
            elif phase == "header1":
                if lane.byte is not None:
                    low = lane.byte
                    lane.byte = None
                    lane.in_remaining = low
                    lane.phase = "header2" if lane.long_header else "process"
                    if not lane.long_header:
                        lane.in_remaining += 1
            elif phase == "header2":
                if lane.byte is not None:
                    high = lane.byte
                    lane.byte = None
                    lane.in_remaining = ((high << 8) | (lane.in_remaining & 0xFF)) + 257
                    lane.phase = "process"
            else:
                will_read = (phase == "process" and lane.p0 < L
                             and lane.in_remaining > 0 and lane.byte is not None)
                x = (((lane.p0 & 0xFFFFFF) << 8) | lane.byte) if will_read else lane.p0
                decodes = x > L and lane.out_remaining > 0
                new_out = lane.out_remaining - 1 if decodes else lane.out_remaining
                lane.p1 = x
                lane.out_remaining = new_out
                if decodes:
                    lane.symbol, _ = decode_symbol(x, lane.eab, lane.q)
                lane.symbol_ready = decodes
                if phase == "process":
                    if will_read:
                        lane.in_remaining -= 1
                        lane.byte = None
                    if lane.in_remaining == 0:
                        if new_out > 0:
                            if x == L:
                                lane.phase = "header0"
                                if lane.flush:
                                    lane.p1 = 0
                            else:
                                lane.phase = "drain"
                        else:
                            lane.done = True
                            lane.phase = "idle"
                            lane.final = advance_state(lane, x, lane.symbol) if decodes else x
                elif x <= L:
                    if new_out > 0:
                        lane.phase = "header0"
                        if lane.flush:
                            lane.p0 = lane.p1 = 0
                    else:
                        lane.done = True
                        lane.phase = "idle"
                        lane.final = advance_state(lane, x, lane.symbol) if decodes else x

        # Los símbolos salen juntos: se libera la fila cuando todos los lanes
        # que aún deben símbolos tienen el suyo preparado.
        active = [i for i, lane in enumerate(lanes)
                  if not (lane.done and not lane.symbol_ready and not slots[i])]
        if any(slots) and all(slots[i] for i in active):
            slots = [False] * len(lanes)

        cycle += 1
        if all(lane.done and not lane.symbol_ready for lane in lanes):
            legal = (L, L >> 8, L >> 16)
            bad = [lane.index for lane in lanes if lane.final not in legal]
            if bad:
                raise ValueError(f"estados rANS finales ilegales en lanes {bad}")
            if stream_pos != len(data):
                raise ValueError(f"stream rANS no consumido: {len(data) - stream_pos} bytes")
            return [lane.symbols for lane in lanes]

        progress = (stream_pos, sum(len(lane.symbols) for lane in lanes),
                    sum(1 for lane in lanes if lane.done))
        if progress != last_progress:
            last_progress, last_change = progress, cycle
        elif cycle - last_change > 64:
            raise ValueError(f"rANS sin progreso en el byte {stream_pos}")

    raise ValueError("rANS no converge")


def bc1_blocks(symbols: list[list[int]], blocks: int) -> bytes:
    presets = BC1_PRESETS
    codebook = BC1_CODEBOOK
    history: list[list[int]] = []
    out = bytearray(blocks * 8)
    widths = (5, 6, 5, 5, 6, 5)

    for i in range(blocks):
        distance = unzigzag_distance(symbols[0][i])
        base: list[int]
        if distance == 0:
            base = [0] * 6
        elif distance <= i:
            base = history[i - distance][:]
        else:
            preset = presets[(i - distance) % 256]
            if preset is None:
                raise ValueError(f"slot BC1 {(i - distance) % 256} sin valor")
            base = list(preset)
        fields = []
        for component in range(6):
            residual = unzigzag_signed(symbols[2 + component][i])
            fields.append((base[component] + residual) % (1 << widths[component]))
        history.append(fields)

        # Cada lane describe un cuadrante 2x2: sus cuatro códigos se reparten
        # entre dos filas de píxeles del bloque BC1.
        tl = codebook[symbols[8][i]]
        tr = codebook[symbols[9][i]]
        bl = codebook[symbols[10][i]]
        br = codebook[symbols[11][i]]
        selectors = bytearray((
            tl[0] | (tl[1] << 2) | (tr[0] << 4) | (tr[1] << 6),
            tl[2] | (tl[3] << 2) | (tr[2] << 4) | (tr[3] << 6),
            bl[0] | (bl[1] << 2) | (br[0] << 4) | (br[1] << 6),
            bl[2] | (bl[3] << 2) | (br[2] << 4) | (br[3] << 6),
        ))
        r0, g0, b0, r1, g1, b1 = fields
        c0 = (r0 << 11) | (g0 << 5) | b0
        c1 = (r1 << 11) | (g1 << 5) | b1
        out[i * 8:i * 8 + 8] = c0.to_bytes(2, "little") + c1.to_bytes(2, "little") + bytes(selectors)
    return bytes(out)


# ---------------------------------------------------------------------------
# Utilidades compartidas por el resto de codecs (tablas públicas, sin datos del juego)
# ---------------------------------------------------------------------------

ALPHA_CODE = (0, 2, 3, 4, 5, 6, 7, 1)
COLOUR_CODE = (0, 2, 3, 1)
CODE_TO_LINE = (0, 3, 1, 2)
LINE_TO_CODE = (0, 2, 3, 1)

BC3_PRESETS = FITTED["bc3"]["presets"]["slots"]
BC3_QUADS = FITTED["bc3"]["colour_codebook"]["entries"]
BC3_PAIRS = FITTED["bc3"]["alpha_pairs"]["entries"]
BC4_PRESETS = FITTED["bc4"]["presets"]["slots"]
BC4_PAIRS = FITTED["bc4"]["index_pairs"]["entries"]
BC5_PRESETS = FITTED["bc5"]["presets"]["slots"]
BC5_PAIRS = FITTED["bc5"]["index_pairs"]["entries"]
BC6H_ENDPOINTS = FITTED["bc6h"]["endpoint_presets"]["slots"]
BC6H_INDICES = FITTED["bc6h"]["index_presets"]["slots"]
BC7_HEADERS = FITTED["bc7"]["headers"]["entries"]
def flatten_bc7_endpoints(slots):
    """Mantiene el estado como [subset][endpoint][RGBA], 8 bits alineados."""
    return [[[list(endpoint) for endpoint in subset] for subset in slot]
            if slot is not None else None for slot in slots]


BC7_ENDPOINTS = flatten_bc7_endpoints(FITTED["bc7"]["endpoint_presets"]["slots"])
BC7_INDICES = FITTED["bc7"]["index_presets"]["slots"]

BC_CODECS = {
    0x04: ("bc1", 12, 8, (8, 8, 5, 6, 5, 5, 6, 5, 8, 8, 8, 8)),
    0x0C: ("bc3", 12, 16, (4, 4, 8, 6, 6, 6, 6, 5, 6, 5, 8, 8)),
    0x10: ("bc4", 12, 8, (8, 8, 8, 8, 6, 6, 6, 6, 6, 6, 6, 6)),
    0x14: ("bc5", 12, 16, (4, 4, 8, 8, 6, 6, 6, 6, 6, 6, 6, 6)),
    0x18: ("bc6h", 16, 16, (4, 4, 8, 8, 8, 5, 5, 5, 6, 6, 6, 8, 8, 8, 8, 5)),
    0x1C: ("bc7", 16, 16, (4, 4, 8, 8, 8, 8, 8, 7, 7, 5, 6, 8, 8, 8, 8, 5)),
}


def interleave(even: int, odd: int) -> int:
    out = 0
    for k in range(4):
        out |= ((even >> k) & 1) << (2 * k)
        out |= ((odd >> k) & 1) << (2 * k + 1)
    return out


def interleave8(even: int, odd: int) -> int:
    """Entrelazado de 8 bits por símbolo, usado por las distancias BC6H.

    BC1/BC7 solo entrelazan símbolos de 3 bits; los residuales BC6H de los
    lanes 2..4 llegan a 7 bits y necesitan los ocho pares del entrelazado.
    """
    out = 0
    for k in range(8):
        out |= ((even >> k) & 1) << (2 * k)
        out |= ((odd >> k) & 1) << (2 * k + 1)
    return out


def deinterleave(value: int) -> tuple[int, int]:
    even = odd = 0
    for k in range(4):
        even |= ((value >> (2 * k)) & 1) << k
        odd |= ((value >> (2 * k + 1)) & 1) << k
    return even, odd


def references(d: int, x: int) -> tuple[int, int]:
    return ((x + unzigzag_signed(d)) & 255, x & 255)


def bc3_back_distance(e: int, o: int) -> int:
    """Distancia BC3/BC5: O en pares y E>>1 en impares, con signo en E."""
    x = 0
    for k in range(4):
        x |= ((o >> k) & 1) << (2 * k)
    for k in range(3):
        x |= ((e >> (k + 1)) & 1) << (2 * k + 1)
    return (255 - x) if (e & 1) else x


def residual(value: int, bits: int) -> int:
    return unzigzag_signed(value) & ((1 << bits) - 1)


def reference_state(i: int, ref: int, history: list, presets: list, zero=None):
    if ref == 0:
        return list(zero) if zero is not None else None
    if ref <= i:
        # Las referencias recientes apuntan al bloque exacto i-ref; el
        # módulo 256 solo aplica a los slots preset del passado lejano.
        return history[i - ref]
    preset = presets[(i - ref) % 256]
    if preset is not None:
        return preset
    if zero is not None:
        return list(zero)
    return [0] * (len(history[0]) if history else 4)


def lines_from_word(word: int) -> int:
    out = 0
    for p in range(16):
        out |= CODE_TO_LINE[(word >> (2 * p)) & 3] << (2 * p)
    return out


def word_from_lines(lines: int) -> int:
    out = 0
    for p in range(16):
        out |= LINE_TO_CODE[(lines >> (2 * p)) & 3] << (2 * p)
    return out


def add_lines(a: int, b: int) -> int:
    out = 0
    for p in range(16):
        out |= (((a >> (2 * p)) & 3) + ((b >> (2 * p)) & 3)) << (2 * p)
    return out


def pack_alpha(e0: int, e1: int, positions: list[int]) -> bytes:
    # Los endpoints de BC3/BC4/BC5 se serializan crudos (la predicción 128 no
    # se xorea) y los índices de las tablas-fitting ya son valores de 3 bits.
    value = (e0 & 255) | ((e1 & 255) << 8)
    for p, pos in enumerate(positions[:16]):
        value |= (pos & 7) << (16 + 3 * p)
    return value.to_bytes(8, "little")


def pack_colour(fields: list[int], positions: list[int]) -> bytes:
    c0 = (fields[0] << 11) | (fields[1] << 5) | fields[2]
    c1 = (fields[3] << 11) | (fields[4] << 5) | fields[5]
    word = 0
    for p, pos in enumerate(positions[:16]):
        # El codebook de cuadrantes ya entrega índices de 2 bits directos.
        word |= (pos & 3) << (2 * p)
    return (c0.to_bytes(2, "little") + c1.to_bytes(2, "little")
            + word.to_bytes(4, "little"))


def _bc345_state(codec: int, symbols: list[list[int]], i: int):
    eo = lambda lane: (symbols[lane][2 * i], symbols[lane][2 * i + 1])
    if codec == 0x10:
        ep_ref = unzigzag_distance(symbols[0][i] & 255)
        ix_ref = 0
        ep = [residual(symbols[2][i], 8), residual(symbols[3][i], 8)]
        ix = [0] * 16
        for k in range(8):
            a, b = BC4_PAIRS[symbols[4 + k][i] & 63]
            ix[2 * k], ix[2 * k + 1] = a, b
        return ep_ref, ix_ref, ep, ix

    ep_ref = bc3_back_distance(*eo(0))
    ix_ref = 0
    ep = [0] * (8 if codec == 0x0C else 4 if codec == 0x14 else 2)
    if codec == 0x14:
        ix = [0] * 32
        for c in range(2):
            a, b = eo(2 + c)
            ep[2 * c], ep[2 * c + 1] = residual(a, 8), residual(b, 8)
            for lane in range(4):
                a, b = eo(4 + 4 * c + lane)
                for half, sym in enumerate((a, b)):
                    pair = BC5_PAIRS[sym & 63]
                    base = 16 * c + 4 * lane + 2 * half
                    ix[base], ix[base + 1] = pair
    else:
        ix = [0] * 32
        a, b = eo(2)
        ep[0], ep[1] = residual(a, 8), residual(b, 8)
        for lane in range(4):
            a, b = eo(3 + lane)
            for half, sym in enumerate((a, b)):
                pair = BC3_PAIRS[sym & 63]
                base = 4 * lane + 2 * half
                ix[base], ix[base + 1] = pair
        widths = (5, 6, 5, 5, 6, 5)
        for c in range(3):
            a, b = eo(7 + c)
            ep[2 + c] = residual(a, widths[c])
            ep[5 + c] = residual(b, widths[3 + c])
        for q, sym in enumerate(eo(10) + eo(11)):
            ox, oy = (q & 1) * 2, (q >> 1) * 2
            for k, (dx, dy) in enumerate(((0, 0), (1, 0), (0, 1), (1, 1))):
                ix[16 + 4 * (oy + dy) + ox + dx] = BC3_QUADS[sym & 255][k]
    return ep_ref, ix_ref, ep, ix


def bc345_blocks(codec: int, symbols: list[list[int]], blocks: int) -> bytes:
    if codec == 0x0C:
        presets = [[p[1][0], p[1][1], p[0][0], p[0][1], p[0][2],
                    p[0][3], p[0][4], p[0][5]] if p else None for p in BC3_PRESETS]
        widths = (8, 8, 5, 6, 5, 5, 6, 5)
        alpha_count = 16
        bb = 16
    elif codec == 0x10:
        presets = BC4_PRESETS
        widths = (8, 8)
        alpha_count = 16
        bb = 8
    else:
        presets = [[p[0][0], p[0][1], p[1][0], p[1][1]] if p else None
                   for p in BC5_PRESETS]
        widths = (8, 8, 8, 8)
        alpha_count = 32
        bb = 16

    # Distancia 0: alpha a 128 en BC3/4/5, color a 0; BC5 tiene dos canales
    # alpha, por lo que los cuatro endpoints parten de 128.
    zero_ep = ([128, 128] + [0] * 6 if codec == 0x0C else
               [128, 128] if codec == 0x10 else [128] * 4)
    zero_ix = [0] * (32 if codec != 0x10 else 16)
    history_ep: list[list[int]] = []
    history_ix: list[list[int]] = []
    out = bytearray(blocks * bb)
    for i in range(blocks):
        er, xr, ep, ix = _bc345_state(codec, symbols, i)
        ebase = reference_state(i, er, history_ep, presets) or zero_ep
        xbase = reference_state(i, xr, history_ix, presets) or zero_ix
        ep = [((ep[k] + ebase[k]) % (1 << widths[k])) for k in range(len(widths))]
        ix = [((ix[p] + xbase[p]) % (8 if p < alpha_count else 4))
              for p in range(len(ix))]
        if codec == 0x10:
            out[i * 8:i * 8 + 8] = pack_alpha(ep[0], ep[1], ix)
        elif codec == 0x14:
            out[i * 16:i * 16 + 8] = pack_alpha(ep[0], ep[1], ix[:16])
            out[i * 16 + 8:i * 16 + 16] = pack_alpha(ep[2], ep[3], ix[16:])
        else:
            out[i * 16:i * 16 + 8] = pack_alpha(ep[0], ep[1], ix[:16])
            out[i * 16 + 8:i * 16 + 16] = pack_colour(ep[2:], ix[16:])
        history_ep.append(ep)
        history_ix.append(ix)
    return bytes(out)


# ---------------------------------------------------------------------------
# BC7
# ---------------------------------------------------------------------------

BC7_SUBSETS = (3, 2, 3, 2, 1, 1, 1, 2)
BC7_CHANNEL_BITS = ((4, 4, 4, 0), (6, 6, 6, 0), (5, 5, 5, 0), (7, 7, 7, 0),
                    (5, 5, 5, 6), (7, 7, 7, 8), (7, 7, 7, 7), (5, 5, 5, 5))
BC7_INDEX_BITS = ((3, 0), (3, 0), (2, 0), (2, 0), (3, 2), (2, 2), (4, 0), (2, 0))
BC7_PARTITION_BITS = (4, 6, 6, 6, 0, 0, 0, 6)
BC7_ANCHOR2 = (15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15,
               2, 8, 2, 2, 8, 8, 15, 2, 8, 2, 2, 8, 8, 2, 2, 15, 15, 6, 8, 2, 8,
               15, 15, 2, 8, 2, 2, 2, 15, 15, 6, 6, 2, 6, 8, 15, 15, 2, 2, 15, 15,
               15, 15, 15, 2, 2, 15)
BC7_ANCHOR3A = (3, 3, 15, 15, 8, 3, 15, 15, 8, 8, 6, 6, 6, 5, 3, 3, 3, 3, 8, 15,
                3, 3, 6, 10, 5, 8, 8, 6, 8, 5, 15, 15, 8, 15, 3, 5, 6, 10, 8, 15,
                15, 3, 15, 5, 15, 15, 15, 15, 3, 15, 5, 5, 5, 8, 5, 10, 5, 10, 8,
                13, 15, 12, 3, 3)
BC7_ANCHOR3B = (15, 8, 8, 3, 15, 15, 3, 8, 15, 15, 15, 15, 15, 15, 15, 8, 15, 8,
                15, 3, 15, 8, 15, 8, 3, 15, 6, 10, 15, 15, 10, 8, 15, 3, 15, 10,
                10, 8, 9, 10, 6, 15, 8, 15, 3, 6, 6, 8, 15, 3, 15, 15, 15, 15, 15,
                15, 15, 15, 15, 15, 15, 15, 3, 15, 15, 8)
BC7_INDEX_LANES = ((11, 12, 13, 14), (6, 7, 8, 10))
# (subsets, partición, rotación, selector, bits color, bits alfa, p-bits,
#  bits de índice al empaquetar el primer/segundo conjunto).
BC7_MODES = (
    (3, 4, 0, 0, 4, 0, 1, 3, 0),
    (2, 6, 0, 0, 6, 0, 2, 3, 0),
    (3, 6, 0, 0, 5, 0, 0, 2, 0),
    (2, 6, 0, 0, 7, 0, 1, 2, 0),
    (1, 0, 2, 1, 5, 6, 0, 2, 3),
    (1, 0, 2, 0, 7, 8, 0, 2, 2),
    (1, 0, 0, 0, 7, 7, 1, 4, 0),
    (2, 6, 0, 0, 5, 5, 1, 2, 0),
)
BC7_PART2 = (
    0x50505050, 0x40404040, 0x54545454, 0x54505040, 0x50404000, 0x55545450, 0x55545040, 0x54504000,
    0x50400000, 0x55555450, 0x55544000, 0x54400000, 0x55555440, 0x55550000, 0x55555500, 0x55000000,
    0x55150100, 0x4054, 0x15010000, 0x405054, 0x4050, 0x15050100, 0x5010000, 0x40505054,
    0x404050, 0x5010100, 0x14141414, 0x5141450, 0x1155440, 0x555500, 0x15014054, 0x5414150,
    0x44444444, 0x55005500, 0x11441144, 0x5055050, 0x5500550, 0x11114444, 0x41144114, 0x44111144,
    0x15055054, 0x1055040, 0x5041050, 0x5455150, 0x14414114, 0x50050550, 0x41411414, 0x141400,
    0x41504, 0x105410, 0x10541000, 0x4150400, 0x50410514, 0x41051450, 0x5415014, 0x14054150,
    0x41050514, 0x41505014, 0x40011554, 0x54150140, 0x50505500, 0x555050, 0x15151010, 0x54540404,
)
BC7_PART3 = (
    0xaa685050, 0x6a5a5040, 0x5a5a4200, 0x5450a0a8, 0xa5a50000, 0xa0a05050, 0x5555a0a0, 0x5a5a5050,
    0xaa550000, 0xaa555500, 0xaaaa5500, 0x90909090, 0x94949494, 0xa4a4a4a4, 0xa9a59450, 0x2a0a4250,
    0xa5945040, 0xa425054, 0xa5a5a500, 0x55a0a0a0, 0xa8a85454, 0x6a6a4040, 0xa4a45000, 0x1a1a0500,
    0x50a4a4, 0xaaa59090, 0x14696914, 0x69691400, 0xa08585a0, 0xaa821414, 0x50a4a450, 0x6a5a0200,
    0xa9a58000, 0x5090a0a8, 0xa8a09050, 0x24242424, 0xaa5500, 0x24924924, 0x24499224, 0x50a50a50,
    0x500aa550, 0xaaaa4444, 0x66660000, 0xa5a0a5a0, 0x50a050a0, 0x69286928, 0x44aaaa44, 0x66666600,
    0xaa444444, 0x54a854a8, 0x95809580, 0x96969600, 0xa85454a8, 0x80959580, 0xaa141414, 0x96960000,
    0xaaaa1414, 0xa05050a0, 0xa0a5a5a0, 0x96000000, 0x40804080, 0xa9a8a9a8, 0xaaaaaa44, 0x2a4a5254,
)
BC7_HEADERS_BY_CODE = {((e & 15) << 5 | (o & 31)): h
                       for o, e, *_ in [] for h in []}  # se rellena abajo
BC7_HEADERS_BY_CODE = {}
for _h in BC7_HEADERS:
    _e, _o, _mode, _rot, _sel, _part = _h
    BC7_HEADERS_BY_CODE[(_o & 15) << 5 | (_e & 31)] = _h


def bc7_endpoint_lane(subsets: int, row: int, ch: int) -> Optional[int]:
    if ch == 3 and row < 2 and subsets == 3:
        return None
    if row == 0:
        return 2 + ch
    if row == 1:
        return 6 + ch
    if row == 2 and ch == 0:
        return 10
    if row == 2 and ch == 1 and subsets == 3:
        return 5
    if row == 2 and ch == 2 and subsets == 3:
        return 9
    return None


def bc7_rot_channel(rot: int) -> int:
    return (3, 0, 1, 2)[rot & 3]


def bc7_widths(mode: int, rot: int) -> tuple[int, int, int, int]:
    if mode <= 3:
        # El bit p cuenta dentro del canal 0 de los modos 0, 1 y 3.
        w = list(BC7_CHANNEL_BITS[mode])
        if mode in (0, 1, 3):
            w[0] += 1
        return tuple(w)
    if mode == 6:
        return (8, 7, 7, 7)
    if mode == 7:
        return (6, 5, 5, 5)
    w = [7 if mode == 5 else 5] * 4
    w[bc7_rot_channel(rot)] = 8 if mode == 5 else 6
    return tuple(w)


def bc7_ep_lane(subsets: int, s: int, ch: int) -> int:
    if subsets == 3 and s == 2:
        return (10, 5, 9)[ch]
    return 2 + ch if s == 0 else 6 + ch


def bc7_anchors_list(ns: int, part: int) -> list[int]:
    part &= 63
    if ns == 1:
        return [0]
    if ns == 2:
        return [0, BC7_ANCHOR2[part]]
    return [0, BC7_ANCHOR3A[part], BC7_ANCHOR3B[part]]


def bc7_subset_of(ns: int, part: int, p: int) -> int:
    if ns == 1:
        return 0
    table = BC7_PART2 if ns == 2 else BC7_PART3
    return (table[part & 63] >> (2 * p)) & 3


def bc7_empty_ep():
    return [[[0] * 4 for _ in range(2)] for _ in range(3)]


def bc7_empty_ix():
    return [[0] * 16 for _ in range(2)]


def bc7_state(symbols, i: int, mode: int, rot: int, pe, pq):
    """Estado de endpoints e índices del bloque, como en la referencia pública."""
    ns, _, _, _, _, _, _, _, _ = BC7_MODES[mode]
    nc = 3 if mode <= 3 else 4
    w = bc7_widths(mode, rot)
    st = bc7_empty_ep()
    for s in range(ns):
        for ch in range(nc):
            lane = bc7_ep_lane(ns, s, ch)
            for e in range(2):
                m = 1 << w[ch]
                base = pe[s][e][ch] >> (8 - w[ch])
                delta = unzigzag_signed(symbols[lane][2 * i + e])
                st[s][e][ch] = ((base + delta) % m) << (8 - w[ch])
    if nc == 3:
        for s in range(3):
            for e in range(2):
                st[s][e][3] = 0
    for s in range(ns, 3):
        st[s] = [fila[:] for fila in st[0]]

    b1, b2 = BC7_INDEX_BITS[mode]
    q = bc7_empty_ix()
    for set_id, lanes, b in ((0, (11, 12, 13, 14), b1), (1, (6, 7, 8, 10), b2)):
        if not b:
            continue
        for k, lane in enumerate(lanes):
            for h in range(2):
                sym = symbols[lane][2 * i + h]
                a = c = 0
                for j in range(b):
                    a |= ((sym >> (2 * j)) & 1) << j
                    c |= ((sym >> (2 * j + 1)) & 1) << j
                left, right = (c, a) if k < 3 else (a, c)
                for px, delta in ((4 * k + 2 * h, left), (4 * k + 2 * h + 1, right)):
                    m = 1 << b
                    base = pq[set_id][px] >> (4 - b)
                    q[set_id][px] = ((base + unzigzag_signed(delta)) % m) << (4 - b)
    return st, q


def bc7_normalize(f) -> None:
    """Deja el índice ancla con el bit alto a 0 sin cambiar los píxeles."""
    mode = f["mode"]
    ns, _, _, _, _, _, pbit, ib, ib2 = BC7_MODES[mode]
    if ib2:
        for s in (0, 1):
            b = ib if s == 0 else ib2
            top = 1 << (b - 1)
            if not f["idx"][s][0] & top:
                continue
            alfa = (s == 0) == (f["isel"] == 1)
            for c in ((3,) if alfa else (0, 1, 2)):
                f["ep"][0][0][c], f["ep"][0][1][c] = f["ep"][0][1][c], f["ep"][0][0][c]
            for p in range(16):
                f["idx"][s][p] = ((1 << b) - 1) - f["idx"][s][p]
        return
    anc = bc7_anchors_list(ns, f["part"])
    top = 1 << (ib - 1)
    for s in range(ns):
        if not f["idx"][0][anc[s]] & top:
            continue
        f["ep"][s][0], f["ep"][s][1] = f["ep"][s][1], f["ep"][s][0]
        if pbit == 1:
            f["p"][s][0], f["p"][s][1] = f["p"][s][1], f["p"][s][0]
        for p in range(16):
            if bc7_subset_of(ns, f["part"], p) == s:
                f["idx"][0][p] = ((1 << ib) - 1) - f["idx"][0][p]


def bc7_pack_fields(f):
    mode = f["mode"]
    ns, pb, rb, isb, cb, ab, pbit, ib, ib2 = BC7_MODES[mode]
    v = at = 0

    def put(x, bits):
        nonlocal v, at
        if bits:
            v |= (x & ((1 << bits) - 1)) << at
            at += bits

    put(1 << mode, mode + 1)
    put(f["part"], pb)
    put(f["rot"], rb)
    put(f["isel"], isb)
    for ch in range(3):
        for s in range(ns):
            for e in range(2):
                put(f["ep"][s][e][ch], cb)
    if ab:
        for s in range(ns):
            for e in range(2):
                put(f["ep"][s][e][3], ab)
    if pbit == 1:
        for s in range(ns):
            for e in range(2):
                put(f["p"][s][e], 1)
    elif pbit == 2:
        for s in range(ns):
            put(f["p"][s][0], 1)
    anc = bc7_anchors_list(ns, f["part"])
    for set_id, bits in ((0, ib), (1, ib2)):
        if not bits:
            continue
        for p in range(16):
            val = f["idx"][set_id][p]
            if (p in anc) if set_id == 0 else (p == 0):
                if val >> (bits - 1):
                    return None
                put(val, bits - 1)
            else:
                put(val, bits)
    if at > 128:
        return None
    return v.to_bytes(16, "little")


def bc7_blocks(symbols: list[list[int]], blocks: int) -> bytes:
    zero_ep = bc7_empty_ep()
    zero_ix = bc7_empty_ix()
    hist_ep: list = []
    hist_ix: list = []
    taint_ep: list[bool] = []
    taint_ix: list[bool] = []
    out = bytearray(blocks * 16)
    for i in range(blocks):
        di = interleave(symbols[1][2 * i], symbols[1][2 * i + 1])
        de = (di + unzigzag_signed(
            interleave(symbols[0][2 * i], symbols[0][2 * i + 1]))) & 255
        code = ((symbols[15][2 * i + 1] & 15) << 5) | (symbols[15][2 * i] & 31)
        header = BC7_HEADERS_BY_CODE.get(code)
        if de == 0:
            pe, te = zero_ep, False
        elif de <= i:
            pe, te = hist_ep[i - de], taint_ep[i - de]
        else:
            preset = BC7_ENDPOINTS[(i - de) % 256]
            pe, te = (preset or zero_ep), preset is None
        if di == 0:
            pq, ti = zero_ix, False
        elif di <= i:
            pq, ti = hist_ix[i - di], taint_ix[i - di]
        else:
            preset = BC7_INDICES[(i - di) % 256]
            pq, ti = (preset or zero_ix), preset is None
        if header is None:
            ep, ix = pe, pq
            te = ti = True
        else:
            _, _, mode, rot, sel, part = header
            ep, ix = bc7_state(symbols, i, mode, rot, pe, pq)
            b1, b2 = BC7_INDEX_BITS[mode]
            ns, _, _, _, _, _, pbit, ib, ib2 = BC7_MODES[mode]
            rc = bc7_rot_channel(rot)
            nc = 3 if mode <= 3 else 4
            w = bc7_widths(mode, rot)
            f = {"mode": mode, "part": part & 63, "rot": rot, "isel": sel,
                 "ep": bc7_empty_ep(), "p": [[0, 0] for _ in range(3)],
                 "idx": bc7_empty_ix()}
            for s in range(ns):
                for e in range(2):
                    vals = [0] * 4
                    for ch in range(nc):
                        vals[ch] = ep[s][e][ch] >> (8 - w[ch])
                    if pbit:
                        f["p"][s][e] = vals[0] & 1
                        vals[0] >>= 1
                    if mode in (4, 5) and rc != 3:
                        vals[rc], vals[3] = vals[3], vals[rc]
                    f["ep"][s][e] = vals
            if mode == 4:
                for p in range(16):
                    f["idx"][0][p] = ix[1][p] >> 2
                    f["idx"][1][p] = ix[0][p] >> 1
            else:
                for p in range(16):
                    f["idx"][0][p] = ix[0][p] >> (4 - b1)
                    if b2:
                        f["idx"][1][p] = ix[1][p] >> (4 - b2)
            bc7_normalize(f)
            block = bc7_pack_fields(f)
            if block is None:
                for p in bc7_anchors_list(ns, f["part"]):
                    f["idx"][0][p] &= (1 << (ib - 1)) - 1
                if ib2:
                    f["idx"][1][0] &= (1 << (ib2 - 1)) - 1
                block = bc7_pack_fields(f) or bytes(16)
            out[i * 16:i * 16 + 16] = block
        hist_ep.append(ep)
        hist_ix.append(ix)
        taint_ep.append(te)
        taint_ix.append(ti)
    return bytes(out)


# ---------------------------------------------------------------------------
# BC6H: tablas públicas de la DFS Khronos 1.3.1 (modos, runs y anclas)
# ---------------------------------------------------------------------------

BC6H_MODES = (
    (0, True, True, 10, (5, 5, 5)),
    (1, True, True, 7, (6, 6, 6)),
    (2, True, True, 11, (5, 4, 4)),
    (6, True, True, 11, (4, 5, 4)),
    (10, True, True, 11, (4, 4, 5)),
    (14, True, True, 9, (5, 5, 5)),
    (18, True, True, 8, (6, 5, 5)),
    (22, True, True, 8, (5, 6, 5)),
    (26, True, True, 8, (5, 5, 6)),
    (30, False, True, 6, (0, 0, 0)),
    (3, False, False, 10, (0, 0, 0)),
    (7, True, False, 11, (9, 9, 9)),
    (11, True, False, 12, (8, 8, 8)),
    (15, True, False, 16, (4, 4, 4)),
)

# (bits, canal, endpoint, desplazamiento), en orden LSB first tal como el
# bloque BC6H serializa los campos después del modo y la partición.
BC6H_LAYOUTS = (
    ((1, 1, 2, 4), (1, 2, 2, 4), (1, 2, 3, 4), (10, 0, 0, 0), (10, 1, 0, 0),
     (10, 2, 0, 0), (5, 0, 1, 0), (1, 1, 3, 4), (4, 1, 2, 0), (5, 1, 1, 0),
     (1, 2, 3, 0), (4, 1, 3, 0), (5, 2, 1, 0), (1, 2, 3, 1), (4, 2, 2, 0),
     (5, 0, 2, 0), (1, 2, 3, 2), (5, 0, 3, 0), (1, 2, 3, 3)),
    ((1, 1, 2, 5), (1, 1, 3, 4), (1, 1, 3, 5), (7, 0, 0, 0), (1, 2, 3, 0),
     (1, 2, 3, 1), (1, 2, 2, 4), (7, 1, 0, 0), (1, 2, 2, 5), (1, 2, 3, 2),
     (1, 1, 2, 4), (7, 2, 0, 0), (1, 2, 3, 3), (1, 2, 3, 5), (1, 2, 3, 4),
     (6, 0, 1, 0), (4, 1, 2, 0), (6, 1, 1, 0), (4, 1, 3, 0), (6, 2, 1, 0),
     (4, 2, 2, 0), (6, 0, 2, 0), (6, 0, 3, 0)),
    ((10, 0, 0, 0), (10, 1, 0, 0), (10, 2, 0, 0), (5, 0, 1, 0), (1, 0, 0, 10),
     (4, 1, 2, 0), (4, 1, 1, 0), (1, 1, 0, 10), (1, 2, 3, 0), (4, 1, 3, 0),
     (4, 2, 1, 0), (1, 2, 0, 10), (1, 2, 3, 1), (4, 2, 2, 0), (5, 0, 2, 0),
     (1, 2, 3, 2), (5, 0, 3, 0), (1, 2, 3, 3)),
    ((10, 0, 0, 0), (10, 1, 0, 0), (10, 2, 0, 0), (4, 0, 1, 0), (1, 0, 0, 10),
     (1, 1, 3, 4), (4, 1, 2, 0), (5, 1, 1, 0), (1, 1, 0, 10), (4, 1, 3, 0),
     (4, 2, 1, 0), (1, 2, 0, 10), (1, 2, 3, 1), (4, 2, 2, 0), (4, 0, 2, 0),
     (1, 2, 3, 0), (1, 2, 3, 2), (4, 0, 3, 0), (1, 1, 2, 4), (1, 2, 3, 3)),
    ((10, 0, 0, 0), (10, 1, 0, 0), (10, 2, 0, 0), (4, 0, 1, 0), (1, 0, 0, 10),
     (1, 2, 2, 4), (4, 1, 2, 0), (4, 1, 1, 0), (1, 1, 0, 10), (1, 2, 3, 0),
     (4, 1, 3, 0), (5, 2, 1, 0), (1, 2, 0, 10), (4, 2, 2, 0), (4, 0, 2, 0),
     (1, 2, 3, 1), (1, 2, 3, 2), (4, 0, 3, 0), (1, 2, 3, 4), (1, 2, 3, 3)),
    ((9, 0, 0, 0), (1, 2, 2, 4), (9, 1, 0, 0), (1, 1, 2, 4), (9, 2, 0, 0),
     (1, 2, 3, 4), (5, 0, 1, 0), (1, 1, 3, 4), (4, 1, 2, 0), (5, 1, 1, 0),
     (1, 2, 3, 0), (4, 1, 3, 0), (5, 2, 1, 0), (1, 2, 3, 1), (4, 2, 2, 0),
     (5, 0, 2, 0), (1, 2, 3, 2), (5, 0, 3, 0), (1, 2, 3, 3)),
    ((8, 0, 0, 0), (1, 1, 3, 4), (1, 2, 2, 4), (8, 1, 0, 0), (1, 2, 3, 2),
     (1, 1, 2, 4), (8, 2, 0, 0), (1, 2, 3, 3), (1, 2, 3, 4), (6, 0, 1, 0),
     (4, 1, 2, 0), (5, 1, 1, 0), (1, 2, 3, 0), (4, 1, 3, 0), (5, 2, 1, 0),
     (1, 2, 3, 1), (4, 2, 2, 0), (6, 0, 2, 0), (6, 0, 3, 0)),
    ((8, 0, 0, 0), (1, 2, 3, 0), (1, 2, 2, 4), (8, 1, 0, 0), (1, 1, 2, 5),
     (1, 1, 2, 4), (8, 2, 0, 0), (1, 1, 3, 5), (1, 2, 3, 4), (5, 0, 1, 0),
     (1, 1, 3, 4), (4, 1, 2, 0), (6, 1, 1, 0), (4, 1, 3, 0), (5, 2, 1, 0),
     (1, 2, 3, 1), (4, 2, 2, 0), (5, 0, 2, 0), (1, 2, 3, 2), (5, 0, 3, 0),
     (1, 2, 3, 3)),
    ((8, 0, 0, 0), (1, 2, 3, 1), (1, 2, 2, 4), (8, 1, 0, 0), (1, 2, 2, 5),
     (1, 1, 2, 4), (8, 2, 0, 0), (1, 2, 3, 5), (1, 2, 3, 4), (5, 0, 1, 0),
     (1, 1, 3, 4), (4, 1, 2, 0), (5, 1, 1, 0), (1, 2, 3, 0), (4, 1, 3, 0),
     (6, 2, 1, 0), (4, 2, 2, 0), (5, 0, 2, 0), (1, 2, 3, 2), (5, 0, 3, 0),
     (1, 2, 3, 3)),
    ((6, 0, 0, 0), (1, 1, 3, 4), (1, 2, 3, 0), (1, 2, 3, 1), (1, 2, 2, 4),
     (6, 1, 0, 0), (1, 1, 2, 5), (1, 2, 2, 5), (1, 2, 3, 2), (1, 1, 2, 4),
     (6, 2, 0, 0), (1, 1, 3, 5), (1, 2, 3, 3), (1, 2, 3, 5), (1, 2, 3, 4),
     (6, 0, 1, 0), (4, 1, 2, 0), (6, 1, 1, 0), (4, 1, 3, 0), (6, 2, 1, 0),
     (4, 2, 2, 0), (6, 0, 2, 0), (6, 0, 3, 0)),
    ((10, 0, 0, 0), (10, 1, 0, 0), (10, 2, 0, 0), (10, 0, 1, 0), (10, 1, 1, 0),
     (10, 2, 1, 0)),
    ((10, 0, 0, 0), (10, 1, 0, 0), (10, 2, 0, 0), (9, 0, 1, 0), (1, 0, 0, 10),
     (9, 1, 1, 0), (1, 1, 0, 10), (9, 2, 1, 0), (1, 2, 0, 10)),
    ((10, 0, 0, 0), (10, 1, 0, 0), (10, 2, 0, 0), (8, 0, 1, 0), (1, 0, 0, 11),
     (1, 0, 0, 10), (8, 1, 1, 0), (1, 1, 0, 11), (1, 1, 0, 10), (8, 2, 1, 0),
     (1, 2, 0, 11), (1, 2, 0, 10)),
    ((10, 0, 0, 0), (10, 1, 0, 0), (10, 2, 0, 0), (4, 0, 1, 0), (1, 0, 0, 15),
     (1, 0, 0, 14), (1, 0, 0, 13), (1, 0, 0, 12), (1, 0, 0, 11), (1, 0, 0, 10),
     (4, 1, 1, 0), (1, 1, 0, 15), (1, 1, 0, 14), (1, 1, 0, 13), (1, 1, 0, 12),
     (1, 1, 0, 11), (1, 1, 0, 10), (4, 2, 1, 0), (1, 2, 0, 15), (1, 2, 0, 14),
     (1, 2, 0, 13), (1, 2, 0, 12), (1, 2, 0, 11), (1, 2, 0, 10)),
)

BC6H_ANCHOR2 = BC7_ANCHOR2


def reverse_high_bits(value: int, bits: int) -> int:
    if bits <= 11:
        return value
    extra = bits - 10
    low = value & 0x3FF
    high = value >> 10
    rev = int(f"{high:0{extra}b}"[::-1], 2)
    return low | (rev << 10)


def sign_extend(value: int, bits: int) -> int:
    return ((value << (32 - bits)) & 0xFFFFFFFF) - (1 << 32) if value & (1 << (bits - 1)) else value


def bc6h_field(state: int, bits: int, sym: int) -> int:
    return ((state >> (16 - bits)) + unzigzag_signed(sym)) & ((1 << bits) - 1)


def bc6h_block_state(symbols: list[list[int]], i: int, ebase, xbase):
    mode_idx = symbols[15][2 * i] & 0x0F
    if mode_idx >= len(BC6H_MODES):
        raise ValueError(f"modo BC6H desconocido: {mode_idx}")
    mode_num, transformed, two_region, epb, deltas = BC6H_MODES[mode_idx]
    partition = symbols[15][2 * i + 1] & 31 if two_region else 0
    # `state` conserva los campos alineados a MSB que consume la cadena;
    # `fields` son los valores ya listos para serializar en el bloque.
    state = [[0, 0, 0] for _ in range(4)]
    fields = [[0, 0, 0] for _ in range(4)]
    for ch in range(3):
        raw = interleave8(symbols[2 + ch][2 * i],
                          symbols[2 + ch][2 * i + 1])
        v = bc6h_field(ebase[0][ch], epb, raw)
        state[0][ch] = (v << (16 - epb)) & 0xFFFF
        fields[0][ch] = reverse_high_bits(v, epb)
    # e=1 lee los lanes 5+ch intercalados; e=2/3 lee E/O de los lanes 8+ch.
    for e in ((1, 2, 3) if two_region else (1,)):
        for ch in range(3):
            if e == 1:
                raw = interleave8(symbols[5 + ch][2 * i],
                                  symbols[5 + ch][2 * i + 1])
            else:
                raw = symbols[8 + ch][2 * i + e - 2]
            bits = deltas[ch] if transformed else epb
            v = bc6h_field(ebase[e][ch], bits, raw)
            fields[e][ch] = v & ((1 << bits) - 1)
            state[e][ch] = (v << (16 - bits)) & 0xFFFF
    if not two_region:
        state[3] = list(state[1])
        for ch in range(3):
            if transformed:
                v0 = state[0][ch] >> (16 - epb)
                state[2][ch] = ((v0 << (16 - deltas[ch])) & 0xFFFF) ^ 0x8000
            else:
                state[2][ch] = state[0][ch]
    indices = [0] * 16
    ib = 3 if two_region else 4
    for row, lane in enumerate((11, 12, 13, 14)):
        for half in range(2):
            even, odd = deinterleave(symbols[lane][2 * i + half] & 255)
            pair = (odd, even) if row < 3 else (even, odd)
            for h, code in enumerate(pair):
                p = 4 * row + 2 * half + h
                base = xbase[p] >> (4 - ib)
                indices[p] = ((base + residual(code, ib)) & ((1 << ib) - 1)) << (4 - ib)
    return mode_idx, partition, fields, state, indices


def bc6h_pack(mode_idx: int, partition: int, fields, indices: list[int]) -> bytes:
    mode_num, _, two_region, _, _ = BC6H_MODES[mode_idx]
    value = 0
    mode_bits = 2 if mode_num in (0, 1) else 5
    value |= mode_num & ((1 << mode_bits) - 1)
    src = 2 if mode_bits == 2 else 5
    for bits, ch, e, shift in BC6H_LAYOUTS[mode_idx]:
        value |= ((fields[e][ch] >> shift) & ((1 << bits) - 1)) << src
        src += bits
    if two_region:
        value |= partition << src
        src += 5
    index_bits = 3 if two_region else 4
    pos = 82 if two_region else 65
    anchor = BC6H_ANCHOR2[partition & 31] if two_region else -1
    for p in range(16):
        bits = index_bits - int(p == 0 or p == anchor)
        value |= ((indices[p] >> (4 - index_bits)) & ((1 << bits) - 1)) << pos
        pos += bits
    return value.to_bytes(16, "little")


def bc6h_blocks(symbols: list[list[int]], blocks: int) -> bytes:
    zero_ep = [[0x8000, 0x8000, 0x8000] for _ in range(4)]
    zero_ix = [8] * 16
    history_ep: list[list[list[int]]] = []
    history_ix: list[list[int]] = []
    out = bytearray(blocks * 16)
    for i in range(blocks):
        er = interleave8(symbols[0][2 * i], symbols[0][2 * i + 1])
        xr = interleave8(symbols[1][2 * i], symbols[1][2 * i + 1])
        ep_ref, ix_ref = references(er, xr)
        ebase = reference_state(i, ep_ref, history_ep, BC6H_ENDPOINTS, zero_ep)
        xbase = reference_state(i, ix_ref, history_ix, BC6H_INDICES, zero_ix)
        mode_idx, partition, fields, state, indices = bc6h_block_state(
            symbols, i, ebase, xbase)
        out[i * 16:i * 16 + 16] = bc6h_pack(mode_idx, partition, fields, indices)
        history_ep.append(state)
        history_ix.append(indices)
    return bytes(out)


def decode_chunk(data: bytes, codec: int, output_size: int) -> bytes:
    info = BC_CODECS.get(codec)
    if info is None:
        raise NotImplementedError(f"BCPack codec 0x{codec:02X} aún no soportado")
    name, lanes, block_bytes, widths = info
    if output_size % block_bytes:
        raise ValueError(f"tamaño {name} no múltiplo de {block_bytes}")
    blocks = output_size // block_bytes
    per = block_bytes // 8
    symbols = rANS_lanes(data, list(widths), blocks * per)
    for lane in symbols:
        if len(lane) != blocks * per:
            raise ValueError("número de símbolos incorrecto")
    if codec == 0x04:
        result = bc1_blocks(symbols, blocks)
    elif codec in (0x0C, 0x10, 0x14):
        result = bc345_blocks(codec, symbols, blocks)
    elif codec == 0x18:
        result = bc6h_blocks(symbols, blocks)
    else:
        result = bc7_blocks(symbols, blocks)
    if len(result) != output_size:
        raise ValueError(f"tamaño de salida incorrecto: {len(result)} != {output_size}")
    return result
