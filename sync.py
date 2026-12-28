# -*- coding: utf-8 -*-
"""
Dropbox の共有フォルダから画像を取ってきて、VRChat で読める番号付きの画像に置き直す。

folders.json に書いたフォルダごとに:
  site/<id>/001.jpg, 002.jpg, ...   (長辺 2048px 以下の JPEG)
  site/list.json                     {"updated": "...", "folders": {"<id>": 枚数, ...}}

どれか1つでもダウンロードに失敗したら、エラーで止まる（公開中のサイトはそのまま残る）。
"""
import io
import json
import re
import shutil
import sys
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import requests
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
MAX_SIDE = 2048          # VRChat Image Loading の上限
JPEG_QUALITY = 90
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def to_download_url(url: str) -> str:
    """Dropbox の共有リンクを、フォルダを zip でダウンロードする形 (dl=1) にする。"""
    parts = urlsplit(url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ("dl", "raw")]
    query.append(("dl", "1"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def natural_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def download_zip(url: str) -> zipfile.ZipFile:
    r = requests.get(to_download_url(url), timeout=600, headers={"User-Agent": "Mozilla/5.0 signage-sync"})
    r.raise_for_status()
    data = r.content
    if not data.startswith(b"PK"):
        raise RuntimeError("zip ではないデータが返ってきました（リンクが正しいか、公開設定を確認してください）")
    return zipfile.ZipFile(io.BytesIO(data))


def convert(raw: bytes, dest: Path):
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "L"):
            bg = Image.new("RGB", im.size, (0, 0, 0))
            rgba = im.convert("RGBA")
            bg.paste(rgba, mask=rgba.split()[3])
            im = bg
        elif im.mode == "L":
            im = im.convert("RGB")
        im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        im.save(dest, "JPEG", quality=JPEG_QUALITY, optimize=False)


def main():
    folders = json.loads((ROOT / "folders.json").read_text(encoding="utf-8"))
    if SITE.exists():
        shutil.rmtree(SITE)
    SITE.mkdir()
    counts, names, errors = {}, {}, []

    for entry in folders:
        fid = str(entry["id"]).strip()
        url = str(entry.get("url", "")).strip()
        names[fid] = entry.get("name", "")
        if not url:
            print(f"[{fid}] リンクが空なのでスキップ")
            counts[fid] = 0
            continue
        try:
            z = download_zip(url)
            files = [n for n in z.namelist()
                     if not n.endswith("/") and Path(n).suffix.lower() in IMAGE_EXT
                     and not Path(n).name.startswith(".")]
            files.sort(key=natural_key)
            out = SITE / fid
            out.mkdir(parents=True)
            n = 0
            for name in files:
                try:
                    convert(z.read(name), out / f"{n + 1:03d}.jpg")
                    n += 1
                except Exception as e:  # 壊れた画像は飛ばす
                    print(f"[{fid}] 読めない画像を飛ばしました: {name} ({e})")
            counts[fid] = n
            print(f"[{fid}] {entry.get('name', '')}: {n} 枚")
        except Exception as e:
            errors.append(f"[{fid}] {e}")
            print(f"[{fid}] 失敗: {e}")

    if errors:
        print("\n失敗したフォルダがあるので公開を中止します:\n" + "\n".join(errors))
        sys.exit(1)

    jst = timezone(timedelta(hours=9))
    listing = {"updated": datetime.now(jst).strftime("%Y-%m-%d %H:%M"), "folders": counts}
    (SITE / "list.json").write_text(json.dumps(listing, ensure_ascii=False), encoding="utf-8")

    rows = "".join(f"<li>{fid} {names.get(fid, '')}: {c} 枚</li>" for fid, c in counts.items())
    (SITE / "index.html").write_text(
        f"<!doctype html><meta charset='utf-8'><title>Signage</title>"
        f"<p>更新: {listing['updated']}</p><ul>{rows}</ul>", encoding="utf-8")
    (SITE / ".nojekyll").write_text("", encoding="utf-8")
    print("\n完了:", listing)


if __name__ == "__main__":
    main()
