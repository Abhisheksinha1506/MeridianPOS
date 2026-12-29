"""QR code encoder (byte mode, error correction level M, versions 1 to 20) without dependencies."""

from __future__ import annotations

# Per version: error correction codewords in each block, and number of blocks (ISO/IEC 18004, level M).
_EC_PER_BLOCK = (10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26)
_BLOCKS = (1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16)
_FORMAT_LEVEL_M = 0
_QUIET_ZONE = 4
_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)


def _multiply(a: int, b: int) -> int:
    """Multiply in GF(2^8) with the QR polynomial 0x11D."""
    result = 0
    for bit in range(7, -1, -1):
        result = (result << 1) ^ (0x11D if result & 0x80 else 0)
        if b >> bit & 1:
            result ^= a
    return result


def _generator(degree: int) -> list[int]:
    coefficients = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for i in range(degree):
            coefficients[i] = _multiply(coefficients[i], root)
            if i + 1 < degree:
                coefficients[i] ^= coefficients[i + 1]
        root = _multiply(root, 2)
    return coefficients


def _error_correction(data: list[int], generator: list[int]) -> list[int]:
    remainder = [0] * len(generator)
    for value in data:
        factor = value ^ remainder.pop(0)
        remainder.append(0)
        remainder = [old ^ _multiply(coefficient, factor) for old, coefficient in zip(remainder, generator)]
    return remainder


def _alignment_positions(version: int) -> list[int]:
    if version == 1:
        return []
    count = version // 7 + 2
    step = (version * 8 + count * 3 + 5) // (count * 4 - 4) * 2
    return [6, *sorted(version * 4 + 10 - i * step for i in range(count - 1))]


def _raw_codewords(version: int) -> int:
    modules = (16 * version + 128) * version + 64
    if version >= 2:
        count = version // 7 + 2
        modules -= (25 * count - 10) * count - 55
        if version >= 7:
            modules -= 36
    return modules // 8


def _codewords(data: bytes, version: int) -> list[int]:
    """Return the data and error correction codewords in the order in which they are drawn."""
    blocks, ec_length = _BLOCKS[version - 1], _EC_PER_BLOCK[version - 1]
    raw = _raw_codewords(version)
    capacity = raw - blocks * ec_length
    bits = f"0100{len(data):0{8 if version < 10 else 16}b}" + "".join(f"{byte:08b}" for byte in data)
    bits += "0" * min(4, capacity * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    values = [int(bits[i : i + 8], 2) for i in range(0, len(bits), 8)]
    values += [0xEC if i % 2 == 0 else 0x11 for i in range(capacity - len(values))]

    generator = _generator(ec_length)
    short_blocks = blocks - raw % blocks
    data_length = raw // blocks - ec_length
    data_parts, ec_parts, start = [], [], 0
    for number in range(blocks):
        end = start + data_length + (number >= short_blocks)
        data_parts.append(values[start:end])
        ec_parts.append(_error_correction(values[start:end], generator))
        start = end
    ordered = [part[i] for i in range(data_length + 1) for part in data_parts if i < len(part)]
    return ordered + [part[i] for i in range(ec_length) for part in ec_parts]


class _Matrix:
    def __init__(self, version: int) -> None:
        self.version = version
        self.size = version * 4 + 17
        self.dark = [[False] * self.size for _ in range(self.size)]
        self.fixed = [[False] * self.size for _ in range(self.size)]
        self._draw_patterns()

    def _set(self, x: int, y: int, dark: bool) -> None:
        self.dark[y][x] = dark
        self.fixed[y][x] = True

    def _draw_patterns(self) -> None:
        for i in range(self.size):
            self._set(6, i, i % 2 == 0)
            self._set(i, 6, i % 2 == 0)
        for center_x, center_y in ((3, 3), (self.size - 4, 3), (3, self.size - 4)):
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    x, y = center_x + dx, center_y + dy
                    if 0 <= x < self.size and 0 <= y < self.size:
                        self._set(x, y, max(abs(dx), abs(dy)) not in (2, 4))
        positions = _alignment_positions(self.version)
        for i, center_x in enumerate(positions):
            for j, center_y in enumerate(positions):
                if (i, j) in ((0, 0), (0, len(positions) - 1), (len(positions) - 1, 0)):
                    continue  # Finder patterns are here.
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self._set(center_x + dx, center_y + dy, max(abs(dx), abs(dy)) != 1)
        self.draw_format(0)
        if self.version >= 7:
            remainder = self.version
            for _ in range(12):
                remainder = (remainder << 1) ^ ((remainder >> 11) * 0x1F25)
            bits = self.version << 12 | remainder
            for i in range(18):
                a, b = self.size - 11 + i % 3, i // 3
                self._set(a, b, bool(bits >> i & 1))
                self._set(b, a, bool(bits >> i & 1))

    def draw_format(self, mask: int) -> None:
        data = _FORMAT_LEVEL_M << 3 | mask
        remainder = data
        for _ in range(10):
            remainder = (remainder << 1) ^ ((remainder >> 9) * 0x537)
        bits = (data << 10 | remainder) ^ 0x5412
        first = [(8, i) for i in range(6)] + [(8, 7), (8, 8), (7, 8)] + [(14 - i, 8) for i in range(9, 15)]
        second = [(self.size - 1 - i, 8) for i in range(8)] + [(8, self.size - 15 + i) for i in range(8, 15)]
        for places in (first, second):
            for i, (x, y) in enumerate(places):
                self._set(x, y, bool(bits >> i & 1))
        self._set(8, self.size - 8, True)

    def draw_codewords(self, codewords: list[int]) -> None:
        bits = [bool(value >> bit & 1) for value in codewords for bit in range(7, -1, -1)]
        index = 0
        for right in range(self.size - 1, 0, -2):
            column = right - 1 if right <= 6 else right  # Column 6 is the timing pattern.
            upward = (column + 1) & 2 == 0
            for step in range(self.size):
                y = self.size - 1 - step if upward else step
                for x in (column, column - 1):
                    if not self.fixed[y][x] and index < len(bits):
                        self.dark[y][x] = bits[index]
                        index += 1

    def masked(self, mask: int) -> list[list[bool]]:
        self.draw_format(mask)
        flip = _MASKS[mask]
        return [
            [self.dark[y][x] ^ (not self.fixed[y][x] and flip(x, y)) for x in range(self.size)]
            for y in range(self.size)
        ]


def _penalty(rows: list[list[bool]]) -> int:
    """Score how hard a masked symbol is to scan; lower is better."""
    size, score = len(rows), 0
    for lines in (rows, list(zip(*rows))):
        for line in lines:
            text = "".join("1" if dark else "0" for dark in line)
            run, previous = 0, ""
            for module in text + "x":
                if module == previous:
                    run += 1
                    continue
                if run >= 5:
                    score += run - 2
                run, previous = 1, module
            padded = f"0000{text}0000"
            for pattern in ("00001011101", "10111010000"):
                score += 40 * sum(padded.startswith(pattern, i) for i in range(len(padded)))
    for y in range(size - 1):
        for x in range(size - 1):
            if rows[y][x] == rows[y][x + 1] == rows[y + 1][x] == rows[y + 1][x + 1]:
                score += 3
    dark = sum(map(sum, rows))
    return score + abs(dark * 20 - size * size * 10) // (size * size) * 10


def encode_qr(text: str) -> list[str]:
    """Return a QR code as rows of "1" (dark) and "0" (light), without the empty border it needs.

    Raises ValueError if the text is longer than 666 bytes in UTF-8.
    """
    data = text.encode("utf-8")
    for version in range(1, len(_BLOCKS) + 1):
        capacity = _raw_codewords(version) - _BLOCKS[version - 1] * _EC_PER_BLOCK[version - 1]
        if 4 + (8 if version < 10 else 16) + 8 * len(data) <= 8 * capacity:
            break
    else:
        raise ValueError("The text is too long for a QR code.")
    matrix = _Matrix(version)
    matrix.draw_codewords(_codewords(data, version))
    best = min((matrix.masked(mask) for mask in range(len(_MASKS))), key=_penalty)
    return ["".join("1" if dark else "0" for dark in row) for row in best]


def qr_as_text(rows: list[str]) -> str:
    """Draw a QR code with half-block characters, for a terminal with light text on a dark background."""
    width = len(rows) + 2 * _QUIET_ZONE
    empty = ["0" * width] * _QUIET_ZONE
    side = "0" * _QUIET_ZONE
    full = [*empty, *(side + row + side for row in rows), *empty]
    if len(full) % 2:
        full.append("0" * width)
    blocks = {("0", "0"): "█", ("0", "1"): "▀", ("1", "0"): "▄", ("1", "1"): " "}
    return "\n".join("".join(blocks[pair] for pair in zip(top, bottom)) for top, bottom in zip(full[::2], full[1::2]))
