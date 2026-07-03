"""Deterministic renderer for the pinyin/hanzi/English study card.

Takes the structured JSON produced by papergen.py's OpenAI vision step
(title + per-line hanzi/pinyin/english) and draws a clean, print-like
card with Pillow -- no image-generation model involved, so the text is
always exactly what was transcribed and the layout never hallucinates
extra lines, borders, or watermarks.

Fonts: a single Noto Sans SC family (Regular + Bold, bundled under
fonts/) covers both the CJK hanzi and the Latin pinyin/English text,
including pinyin's tone-mark diacritics. There's no true CJK italic, so
the English translation line uses a sheared-text effect for a light
italic look.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONTS_DIR = Path(__file__).resolve().parent / "fonts"
REGULAR_FONT_PATH = FONTS_DIR / "NotoSansSC-Regular.otf"
BOLD_FONT_PATH = FONTS_DIR / "NotoSansSC-Bold.otf"

# ----- palette (warm cream card, like the reference screenshot) -----
BG = (247, 241, 230)
CARD_BG = (250, 245, 235)
INK = (35, 32, 28)
PINYIN_GREY = (146, 138, 122)
ENGLISH_GREY = (120, 112, 98)

# ----- layout constants -----
CARD_WIDTH = 1080
PAD_X = 96
PAD_TOP = 84
PAD_BOTTOM = 96
CORNER_RADIUS = 28

TITLE_PINYIN_SIZE = 30
TITLE_HANZI_SIZE = 68
LINE_PINYIN_SIZE = 24
LINE_HANZI_SIZE = 50
ENGLISH_SIZE = 25

GAP_PINYIN_HANZI = 8
GAP_HANZI_ENGLISH = 18
GAP_BETWEEN_BLOCKS = 44
GAP_TITLE_TO_BODY = 60
CHAR_COL_GAP = 16          # horizontal gap between adjacent hanzi columns
ENGLISH_LINE_HEIGHT = 1.3

_font_cache: dict[tuple[str, int], "ImageFont.FreeTypeFont"] = {}


def _font(weight: str, size: int) -> "ImageFont.FreeTypeFont":
    key = (weight, size)
    if key not in _font_cache:
        path = BOLD_FONT_PATH if weight == "bold" else REGULAR_FONT_PATH
        _font_cache[key] = ImageFont.truetype(str(path), size)
    return _font_cache[key]


def _measure(draw: "ImageDraw.ImageDraw", text: str, font) -> tuple[int, int]:
    l, t, r, b = draw.textbbox((0, 0), text, font=font)
    return r - l, b - t


def _italic_text_layer(text: str, font, fill) -> Image.Image:
    """Render `text` then shear it for a lightweight italic look."""
    tmp = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    d = ImageDraw.Draw(tmp)
    l, t, r, b = d.textbbox((0, 0), text, font=font)
    pad = 4
    w, h = r - l + pad * 2, b - t + pad * 2
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.text((pad - l, pad - t), text, font=font, fill=fill)

    shear = 0.22
    xshift = int(shear * h)
    new_w = w + xshift
    # output_x = a*input_x + b*input_y + c  (PIL AFFINE maps OUTPUT->INPUT,
    # so to skew the glyphs to the right we shift input left as y decreases)
    coeffs = (1, shear, -xshift, 0, 1, 0)
    return layer.transform((new_w, h), Image.AFFINE, coeffs, resample=Image.BICUBIC)


def _wrap_text(draw, text: str, font, max_width: int) -> list[str]:
    words = text.split()
    if not words:
        return [""]
    lines: list[str] = []
    cur = words[0]
    for word in words[1:]:
        trial = f"{cur} {word}"
        w, _ = _measure(draw, trial, font)
        if w <= max_width:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    lines.append(cur)
    return lines


def _tokenize(hanzi: str, pinyin: str) -> list[tuple[str, str]]:
    """Pair each hanzi character with its pinyin syllable.

    Falls back to grouping the raw pinyin string as one token per
    character position if the counts line up; otherwise degrades to a
    single combined column so nothing is silently dropped.
    """
    chars = [c for c in hanzi if c.strip()]
    syllables = [s for s in pinyin.replace("　", " ").split() if s]
    if len(syllables) == len(chars) and chars:
        return list(zip(syllables, chars))
    if chars:
        return [(pinyin.strip(), "".join(chars))]
    return [(pinyin.strip(), hanzi.strip())]


class _Block:
    """Pre-measured layout for one title/line block."""

    def __init__(self, draw, pinyin: str, hanzi: str, pinyin_size: int,
                 hanzi_size: int, english: str | None = None):
        self.pairs = _tokenize(hanzi, pinyin)
        self.pinyin_font = _font("regular", pinyin_size)
        self.hanzi_font = _font("bold", hanzi_size)
        self.english = english
        self.english_font = _font("regular", ENGLISH_SIZE)

        self.cols: list[tuple[str, str, int]] = []  # (syll, char, col_width)
        self.row_width = 0
        for syll, char in self.pairs:
            pw, _ = _measure(draw, syll, self.pinyin_font)
            hw, _ = _measure(draw, char, self.hanzi_font)
            col_w = max(pw, hw)
            self.cols.append((syll, char, col_w))
            self.row_width += col_w
        if len(self.cols) > 1:
            self.row_width += CHAR_COL_GAP * (len(self.cols) - 1)

        _, self.pinyin_h = _measure(draw, "Ay望", self.pinyin_font)
        _, self.hanzi_h = _measure(draw, "望Ay", self.hanzi_font)

        self.english_lines: list[str] = []
        self.english_line_h = 0
        if english:
            max_w = CARD_WIDTH - 2 * PAD_X
            self.english_lines = _wrap_text(draw, english, self.english_font, max_w)
            _, self.english_line_h = _measure(draw, "Ay", self.english_font)

    @property
    def height(self) -> int:
        h = self.pinyin_h + GAP_PINYIN_HANZI + self.hanzi_h
        if self.english_lines:
            h += GAP_HANZI_ENGLISH
            h += int(self.english_line_h * ENGLISH_LINE_HEIGHT) * len(self.english_lines)
        return h

    def draw(self, img: Image.Image, draw: "ImageDraw.ImageDraw",
             canvas_width: int, y: int) -> int:
        x = (canvas_width - self.row_width) // 2
        for syll, char, col_w in self.cols:
            pw, _ = _measure(draw, syll, self.pinyin_font)
            hw, _ = _measure(draw, char, self.hanzi_font)
            draw.text((x + (col_w - pw) // 2, y), syll,
                      font=self.pinyin_font, fill=PINYIN_GREY)
            draw.text((x + (col_w - hw) // 2, y + self.pinyin_h + GAP_PINYIN_HANZI),
                      char, font=self.hanzi_font, fill=INK)
            x += col_w + CHAR_COL_GAP
        y += self.pinyin_h + GAP_PINYIN_HANZI + self.hanzi_h

        if self.english_lines:
            y += GAP_HANZI_ENGLISH
            line_step = int(self.english_line_h * ENGLISH_LINE_HEIGHT)
            for line in self.english_lines:
                layer = _italic_text_layer(line, self.english_font, ENGLISH_GREY)
                lx = (canvas_width - layer.width) // 2
                img.paste(layer, (lx, y), layer)
                y += line_step
        return y


def _rounded_rect(draw: "ImageDraw.ImageDraw", box, radius: int, fill) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill)


def render_paper(data: dict) -> bytes:
    """Render the extracted lyric/poem data into a PNG. Returns PNG bytes."""
    # Measuring pass on a throwaway canvas to compute the final height.
    probe = Image.new("RGB", (CARD_WIDTH, 10), BG)
    probe_draw = ImageDraw.Draw(probe)

    title_block = _Block(
        probe_draw, data.get("title_pinyin", ""), data.get("title_hanzi", ""),
        TITLE_PINYIN_SIZE, TITLE_HANZI_SIZE,
    )
    line_blocks = [
        _Block(probe_draw, ln.get("pinyin", ""), ln.get("hanzi", ""),
               LINE_PINYIN_SIZE, LINE_HANZI_SIZE, ln.get("english", ""))
        for ln in data.get("lines", [])
    ]

    content_h = title_block.height + GAP_TITLE_TO_BODY
    for i, block in enumerate(line_blocks):
        content_h += block.height
        if i < len(line_blocks) - 1:
            content_h += GAP_BETWEEN_BLOCKS

    total_h = PAD_TOP + content_h + PAD_BOTTOM

    img = Image.new("RGBA", (CARD_WIDTH, total_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    _rounded_rect(draw, (0, 0, CARD_WIDTH, total_h), CORNER_RADIUS, CARD_BG)

    y = PAD_TOP
    y = title_block.draw(img, draw, CARD_WIDTH, y)
    y += GAP_TITLE_TO_BODY
    for i, block in enumerate(line_blocks):
        y = block.draw(img, draw, CARD_WIDTH, y)
        if i < len(line_blocks) - 1:
            y += GAP_BETWEEN_BLOCKS

    out = Image.new("RGB", img.size, BG)
    out.paste(img, (0, 0), img)

    from io import BytesIO
    buf = BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()
