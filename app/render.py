import math
import re
from datetime import date

from .models import BoardConfig, DateElement, TextElement, ValueElement
from .state import Indicator

BOARD_W = 256
BOARD_H = 96

MIN_FONT = 6


def _with_brightness(color: str, brightness: int) -> str:
    if brightness >= 255:
        return color
    m = re.match(r'^0x[0-9a-fA-F]{2}([0-9a-fA-F]{6})$', color or '', re.IGNORECASE)
    return f'0x{brightness:02x}{m.group(1)}' if m else color

TEXT_PAD = 4
WIDTH_RATIO = 0.80
HEIGHT_RATIO = 1.44
STATIC_STUNT = 2


def _fit_font(size: int, area_h: int) -> int:
    max_fs = max(MIN_FONT, int((area_h - 2) / HEIGHT_RATIO))
    return max(MIN_FONT, min(size, max_fs))


def _char_w(ch: str, fontsize: int) -> float:
    if ch == " ":
        return fontsize * 0.45
    if ch in ".,:;!|'\"iIl1":
        return fontsize * 0.48
    if ch in "ШЩМЖЮФЫmMwW":
        return fontsize * 1.12
    if ch.isdigit():
        return fontsize * 0.86
    return fontsize * 0.85


def _text_w(msg: str, fontsize: int) -> int:
    if not msg:
        return 0
    return int(math.ceil(sum(_char_w(ch, fontsize) for ch in msg))) + TEXT_PAD


def _alert(th, val: int) -> bool:
    if th is None:
        return False
    t = th.value
    return {
        ">=": val >= t,
        ">": val > t,
        "<=": val <= t,
        "<": val < t,
        "==": val == t,
    }.get(th.op, False)


def _area(msg, x, y, w, h, fontname, fontsize, color, stunt, align="left") -> dict:
    return {
        "msg": msg, "x": x, "y": y, "w": w, "h": h,
        "fontname": fontname, "fontsize": fontsize, "fontcolor": color, "stunt": stunt,
        "align": align,
    }


def _effective_brightness(base: int, item: int) -> int:
    return min(255, int(base * item / 255))


def _line_areas(ind, val, ln, slot_x, col_w, board, fs, y, line_h,
                base_brightness: int = 255, threshold_since=None) -> list[dict]:
    th = ln.threshold
    label = f"{ind.display_name}:"
    value = str(val)

    eff = _effective_brightness(base_brightness, ln.brightness)
    label_color = value_color = _with_brightness(ln.color, eff)

    if th is not None:
        since = (threshold_since or {}).get(ind.key)
        if since is not None:
            value_color = _with_brightness(th.color, eff)
            if th.target == "line":
                label_color = value_color

    pad = board.padding
    gap = max(2, fs // 4)
    vw = min(_text_w(value, fs), col_w - 2 * pad)
    vx = slot_x + col_w - pad - vw

    space = max(1, vx - gap - slot_x - pad)
    lw = min(_text_w(label, fs), space)
    lx = slot_x + pad

    return [
        _area(label, lx, y, lw, line_h, board.fontname, fs, label_color, board.stunt, "left"),
        _area(value, vx, y, vw, line_h, board.fontname, fs, value_color, board.stunt, "right"),
    ]


def _extract_pairs(row, values: dict[str, int], day: date) -> list[tuple[str, str]] | None:
    """Extract (label, value) pairs from a row when it contains ValueElements and no DateElement.
    Works for any number of pairs per row (1, 2, 3...) without changing user UX."""
    if any(isinstance(el, DateElement) for el in row):
        return None
    if not any(isinstance(el, ValueElement) for el in row):
        return None
    pairs: list[tuple[str, str]] = []
    buf: list[str] = []
    for el in row:
        if isinstance(el, TextElement):
            buf.append(el.value)
        elif isinstance(el, ValueElement):
            label = "".join(buf).strip()
            buf = []
            pairs.append((label, str(values.get(el.field, "—"))))
    if buf and pairs:
        tail = "".join(buf).strip()
        if tail:
            lbl, val = pairs[-1]
            pairs[-1] = (lbl, f"{val} {tail}".strip())
    return pairs if pairs else None


def _custom_rows(board: BoardConfig, values: dict[str, int], width: int, height: int, day: date):
    color = _with_brightness("0xffffffff", board.screen_brightness)
    n_rows = len(board.rows)

    raw_texts = []
    row_heights = []
    for index, row in enumerate(board.rows):
        parts = []
        for element in row:
            if isinstance(element, TextElement):
                parts.append(element.value)
            elif isinstance(element, DateElement):
                parts.append(day.strftime(element.format))
            else:
                parts.append(str(values.get(element.field, "—")))
        raw_texts.append("".join(parts))
        y0 = index * height // n_rows
        y1 = (index + 1) * height // n_rows
        row_heights.append(y1 - y0)

    # Plan resolution-independent grid slots per row: list of (x, w, text)
    use_grid = board.align == "justify"
    parsed_pairs = [_extract_pairs(row, values, day) if use_grid else None for row in board.rows]

    # For each column-count group (e.g. rows with 2 pairs or 1 pair), compute proportional
    # column shares and value-column shares from actual text lengths (resolution-independent).
    col_shares: dict[int, list[float]] = {}
    col_val_frac: dict[tuple[int, int], float] = {}
    if use_grid:
        by_k: dict[int, list[list[tuple[str, str]]]] = {}
        for p in parsed_pairs:
            if p:
                by_k.setdefault(len(p), []).append(p)
        min_val_ref = _text_w("99", 10)
        for k, group in by_k.items():
            totals = []
            for ci in range(k):
                max_lbl = max((_text_w(r[ci][0], 10) for r in group), default=10)
                max_val = max(min_val_ref, max((_text_w(r[ci][1], 10) for r in group), default=0))
                totals.append(max_lbl + max_val)
                frac = max_val / max(1, max_lbl + max_val)
                col_val_frac[(k, ci)] = min(0.34, max(0.16, frac + 0.02))
            sum_t = sum(totals) or 1
            col_shares[k] = [t / sum_t for t in totals]

    row_plans: list[list[tuple[int, int, str]]] = []
    col_bounds_by_k: dict[int, list[tuple[int, int]]] = {}
    for k, shares in col_shares.items():
        bounds = []
        acc = 0.0
        for ci, sh in enumerate(shares):
            x0 = int(round(acc * width))
            acc += sh
            x1 = width if ci == k - 1 else int(round(acc * width))
            bounds.append((x0, x1))
        col_bounds_by_k[k] = bounds

    for index, (row, text) in enumerate(zip(board.rows, raw_texts)):
        if not text.strip():
            row_plans.append([(0, width, " ")])
            continue
        pairs = parsed_pairs[index]
        if pairs:
            k = len(pairs)
            bounds = col_bounds_by_k[k]
            slots: list[tuple[int, int, str]] = []
            for ci, (lbl, val) in enumerate(pairs):
                cx0, cx1 = bounds[ci]
                col_w = cx1 - cx0
                if lbl:
                    val_w = max(1, int(round(col_w * col_val_frac[(k, ci)])))
                    lbl_w = max(1, col_w - val_w)
                    slots.append((cx0, lbl_w, lbl))
                    slots.append((cx0 + lbl_w, val_w, val))
                else:
                    slots.append((cx0, col_w, val))
            row_plans.append(slots)
        else:
            row_plans.append([(0, width, text.strip())])

    # Single uniform font size across ALL rows, labels, values, and dates
    min_row_h = min(row_heights) if row_heights else height
    common_fs = _fit_font(board.fontsize, min_row_h)
    margin = max(1, round(width * 0.008))
    if board.stunt == STATIC_STUNT:
        for index, slots in enumerate(row_plans):
            pairs = parsed_pairs[index]
            for si, (_, slot_w, slot_text) in enumerate(slots):
                if not slot_text.strip():
                    continue
                # Reserve width for at least 2-digit numbers in value slots so font size never jumps
                is_val_slot = bool(pairs) and (si % 2 == 1)
                probe = slot_text if (not is_val_slot or len(slot_text) > 2) else "99"
                usable_w = max(1, slot_w - margin)
                while common_fs > MIN_FONT and _text_w(probe, common_fs) > usable_w:
                    common_fs -= 1

    areas = []
    col_gap = max(2, round(width * 0.01))
    for index, slots in enumerate(row_plans):
        y = index * height // n_rows
        row_height = row_heights[index]
        # For paired (label, value) columns, size each label box to its measured text width
        # anchored at the column's left edge (x=0 for first column to prevent "Document" peek).
        pairs = parsed_pairs[index]
        if pairs:
            si = 0
            k = len(pairs)
            bounds = col_bounds_by_k[k]
            for ci, (lbl, val) in enumerate(pairs):
                cx0, _ = bounds[ci]
                if lbl:
                    _, lbl_w, lbl_text = slots[si]
                    vx, val_w, val_text = slots[si + 1]
                    si += 2
                    pad = 0 if ci == 0 else col_gap
                    lx = cx0 + pad
                    max_lw = max(1, lbl_w - pad)
                    box_w = min(max_lw, _text_w(lbl_text, common_fs))
                    areas.append(_area(lbl_text, lx, y, box_w, row_height,
                                       board.fontname, common_fs, color, board.stunt, "center"))
                    areas.append(_area(val_text, vx, y, val_w, row_height,
                                       board.fontname, common_fs, color, board.stunt, "center"))
                else:
                    vx, val_w, val_text = slots[si]
                    si += 1
                    areas.append(_area(val_text, vx, y, val_w, row_height,
                                       board.fontname, common_fs, color, board.stunt, "center"))
        else:
            for x, w, slot_text in slots:
                areas.append(_area(slot_text, x, y, w, row_height,
                                   board.fontname, common_fs, color, board.stunt, "center"))
    return areas


def render_areas(
    indicators: list[Indicator],
    values: dict[str, int],
    board: BoardConfig,
    width: int = BOARD_W,
    height: int = BOARD_H,
    threshold_since: dict | None = None,
    *,
    day: date,
) -> list[dict]:
    if board.rows is not None:
        areas = _custom_rows(board, values, width, height, day)
    else:
        areas = _indicator_areas(indicators, values, board, width, height, threshold_since)
    return [
        {"id": str(index), **{key: str(value) for key, value in area.items()}}
        for index, area in enumerate(areas)
    ]


def _indicator_areas(indicators, values, board, width, height, threshold_since):
    areas = []

    ind_by_key = {ind.key: ind for ind in indicators}
    ordered_keys = [ln.key for ln in board.lines if ln.key in ind_by_key]
    seen = set(ordered_keys)
    ordered_keys += [ind.key for ind in indicators if ind.key not in seen]
    visible = [ind_by_key[k] for k in ordered_keys if board.line(k).enabled]
    n = len(visible)
    if n:
        cols = max(1, min(2, board.columns))
        rows = math.ceil(n / cols)
        line_h = height // rows
        col_w = width // cols
        fs = _fit_font(board.fontsize, line_h)

        def _widest_line(size: int) -> int:
            g = max(2, size // 4)
            return 2 * board.padding + max(
                _text_w(f"{ind.display_name}:", size) + g + _text_w(str(values.get(ind.key, 0)), size)
                for ind in visible
            )

        while fs > MIN_FONT and _widest_line(fs) > col_w:
            fs -= 1
        for i, ind in enumerate(visible):
            r, c = divmod(i, cols)
            ln = board.line(ind.key)
            val = values.get(ind.key, 0)
            areas.extend(
                _line_areas(ind, val, ln, c * col_w, col_w, board, fs,
                            r * line_h, line_h,
                            base_brightness=board.screen_brightness,
                            threshold_since=threshold_since)
            )

    return areas
