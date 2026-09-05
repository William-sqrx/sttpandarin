"""Export the HSK word audio bank (MongoDB `words`) to per-level MP3 zips.

    python3 export_hsk_audio.py [outdir]

One zip per HSK level plus a manifest.csv inside each. Filenames are the hanzi;
when a level holds two entries with the same hanzi (长 zhǎng / cháng) the pinyin
is appended so neither is lost. Same layout the /api/hsk/pack endpoint serves —
this is the offline copy, for handing the pack over as files.
"""

import csv
import io
import sys
import zipfile
from pathlib import Path

import db

LEVELS = ["1", "2", "3", "4", "5", "6"]


def export_level(level: str, outdir: Path) -> tuple[int, int]:
    rows = list(db.iter_level_audio(level))
    used: set[str] = set()
    manifest = io.StringIO()
    w = csv.writer(manifest)
    w.writerow(["level", "chinese", "pinyin", "english", "indonesian", "file"])

    zpath = outdir / f"HSK{level}-mp3.zip"
    missing = 0
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as zf:
        for r in rows:
            if not r["audio"]:
                missing += 1
                continue
            name = db.audio_filename(r["chinese"], r["pinyin"], used)
            zf.writestr(name, r["audio"])
            w.writerow([level, r["chinese"], r["pinyin"], r["english"], r["indonesian"], name])
        zf.writestr("manifest.csv", manifest.getvalue())
    return len(rows) - missing, missing


def main() -> None:
    outdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.home() / "Desktop" / "pandarin-hsk-audio"
    outdir.mkdir(parents=True, exist_ok=True)
    total = 0
    for level in LEVELS:
        n, missing = export_level(level, outdir)
        total += n
        size = (outdir / f"HSK{level}-mp3.zip").stat().st_size / 1e6
        print(f"HSK{level}: {n} mp3s ({size:.1f} MB)" + (f" — {missing} without audio" if missing else ""))
    print(f"total {total} mp3s → {outdir}")


if __name__ == "__main__":
    main()
