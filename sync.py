# -*- coding: utf-8 -*-
"""
Dropbox の共有フォルダから画像を取ってきて、VRChat で読める番号付きの画像に置き直す。

folders.json に書いたフォルダごとに:
  site/<id>/001.jpg, 002.jpg, ...   (長辺 2048px 以下の JPEG)
  site/list.json                     {"updated": "...", "folders": {"<id>": 枚数, ...}}
  site/state.json                    前回の中身の目印（ファイル名は入れず、ハッシュだけ）

■ 増えたかどうかの確認（Dropbox の API を使う）
  GitHub の Secrets に DROPBOX_APP_KEY / DROPBOX_APP_SECRET / DROPBOX_REFRESH_TOKEN があれば、
  各フォルダの「一覧だけ」を取得して前回と比べる。写真はダウンロードしない。
  変わったフォルダだけ写真をダウンロードし、変わっていないフォルダは公開中のサイトから持ってくる。
  どこも変わっていなければ何もしない（GitHub Pages の更新もしない）。

■ Secrets がまだ無いとき
  定期実行では 3 時間に 1 回だけ全部ダウンロードする（友達の Dropbox に負担をかけないため）。
  「Run workflow」や folders.json の変更では、すぐに全部ダウンロードする。
"""
import hashlib
import io
import json
import os
import re
import shutil
import sys
import time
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
FULL_SYNC_HOURS = 3      # Secrets が無いときの、全部ダウンロードする間隔
UA = {"User-Agent": "Mozilla/5.0 signage-sync"}


# ---------------------------------------------------------------- 共通
def clean_link(url: str, dl=None) -> str:
    """共有リンクから dl/raw を外す（dl を指定したらその値を付ける）。rlkey などはそのまま残す。"""
    parts = urlsplit(url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ("dl", "raw")]
    if dl is not None:
        query.append(("dl", dl))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def split_sub(url: str):
    """「親フォルダのリンク#01」の形なら (親リンク, "01") を返す。# が無ければ (url, "")。"""
    url = url.strip()
    if "#" in url:
        base, sub = url.split("#", 1)
        return base.strip(), sub.strip()
    return url, ""


def natural_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def is_image(name: str) -> bool:
    p = Path(name)
    return p.suffix.lower() in IMAGE_EXT and not p.name.startswith(".")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def pages_base() -> str:
    if os.environ.get("PAGES_URL"):
        return os.environ["PAGES_URL"].rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return ""
    owner, name = repo.split("/", 1)
    owner = owner.lower()
    if name.lower() == f"{owner}.github.io":
        return f"https://{owner}.github.io"
    return f"https://{owner}.github.io/{name}"


def bust() -> str:
    """GitHub Pages のキャッシュで古いファイルを掴まないための目印。"""
    return f"v={os.environ.get('GITHUB_RUN_ID', '')}-{int(time.time())}"


def set_output(key: str, value: str):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


# ---------------------------------------------------------------- Dropbox API（一覧だけ）
def dropbox_token():
    key = os.environ.get("DROPBOX_APP_KEY", "").strip()
    secret = os.environ.get("DROPBOX_APP_SECRET", "").strip()
    refresh = os.environ.get("DROPBOX_REFRESH_TOKEN", "").strip()
    if not (key and secret and refresh):
        return None
    r = requests.post("https://api.dropboxapi.com/oauth2/token",
                      data={"grant_type": "refresh_token", "refresh_token": refresh},
                      auth=(key, secret), timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"Dropbox の鍵が使えません（{r.status_code}）。Secrets の値を確認してください: {r.text[:200]}")
    return r.json()["access_token"]


def list_signature(token: str, url: str) -> str:
    """共有フォルダの画像の一覧（名前・サイズ・中身のハッシュ）からフォルダの目印を作る。"""
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    body = {"path": "", "shared_link": {"url": clean_link(url)}, "limit": 2000}
    r = requests.post("https://api.dropboxapi.com/2/files/list_folder", headers=headers, json=body, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"一覧を取れませんでした（{r.status_code}）: {r.text[:200]}")
    data = r.json()
    entries = list(data.get("entries", []))
    while data.get("has_more"):
        r = requests.post("https://api.dropboxapi.com/2/files/list_folder/continue", headers=headers,
                          json={"cursor": data["cursor"]}, timeout=60)
        r.raise_for_status()
        data = r.json()
        entries += data.get("entries", [])
    rows = sorted(
        f"{e['name']}|{e.get('size', '')}|{e.get('content_hash', e.get('rev', ''))}"
        for e in entries if e.get(".tag") == "file" and is_image(e["name"]))
    return sha("\n".join(rows))


def _list_all(token: str, url: str, path: str):
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    body = {"path": path, "shared_link": {"url": clean_link(url)}, "limit": 2000}
    r = requests.post("https://api.dropboxapi.com/2/files/list_folder", headers=headers, json=body, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"一覧を取れませんでした（{r.status_code}）: {r.text[:200]}")
    data = r.json()
    entries = list(data.get("entries", []))
    while data.get("has_more"):
        r = requests.post("https://api.dropboxapi.com/2/files/list_folder/continue", headers=headers,
                          json={"cursor": data["cursor"]}, timeout=60)
        r.raise_for_status()
        data = r.json()
        entries += data.get("entries", [])
    return entries


_parent_cache = {}


def _name_parts(name: str):
    m = re.match(r"^(\D*?)(\d+)(\D*)$", name.strip())
    if not m:
        return None
    return m.group(1).strip(), int(m.group(2)), m.group(3).strip()


def find_subfolder(token: str, parent_url: str, sub: str) -> str:
    """親フォルダの中からフォルダを探して "/フォルダ名" を返す。
    ・「#サイネージ01」→ 名前が「サイネージ01」のフォルダ（「サイネージ1」も同じ扱い）
    ・「#01」（数字だけ）→ 名前が「01_」で始まるフォルダ"""
    key = clean_link(parent_url)
    if key not in _parent_cache:
        _parent_cache[key] = [e for e in _list_all(token, parent_url, "") if e.get(".tag") == "folder"]
    folders = [e["name"] for e in _parent_cache[key]]
    hits = [n for n in folders if n == sub]
    if not hits:
        want = _name_parts(sub)
        if want and want[0] == "" and want[2] == "":
            # 数字だけ：先頭の数字で比べる
            for n in folders:
                m = re.match(r"(\d+)", n)
                if m and int(m.group(1)) == want[1]:
                    hits.append(n)
        elif want:
            hits = [n for n in folders if _name_parts(n) == want]
    if not hits:
        raise SubfolderMissing(f"親フォルダの中に「{sub}」のフォルダが見つかりません")
    if len(hits) > 1:
        raise RuntimeError(f"「{sub}」に当てはまるフォルダが複数あります: {hits}")
    return "/" + hits[0]


class SubfolderMissing(RuntimeError):
    pass


def sub_signature(token: str, parent_url: str, sub: str):
    try:
        path = find_subfolder(token, parent_url, sub)
    except SubfolderMissing as e:
        print(f"[{sub}] {e}（0 枚として扱います）")
        return sha("missing:" + sub), "", []
    entries = _list_all(token, parent_url, path)
    files = [e for e in entries if e.get(".tag") == "file" and is_image(e["name"])]
    rows = sorted(f"{e['name']}|{e.get('size', '')}|{e.get('content_hash', e.get('rev', ''))}" for e in files)
    return sha(path + "\n" + "\n".join(rows)), path, sorted((e["name"] for e in files), key=natural_key)


def build_from_subfolder(token: str, fid: str, parent_url: str, path: str, names, out: Path, max_side: int) -> int:
    """親フォルダの共有リンク経由で、サブフォルダの画像を1枚ずつダウンロードする。"""
    out.mkdir(parents=True)
    n = 0
    for name in names:
        arg = json.dumps({"url": clean_link(parent_url), "path": f"{path}/{name}"}, ensure_ascii=True)
        r = requests.post("https://content.dropboxapi.com/2/sharing/get_shared_link_file",
                          headers={"Authorization": f"Bearer {token}", "Dropbox-API-Arg": arg}, timeout=300)
        if r.status_code != 200:
            raise RuntimeError(f"{name} をダウンロードできませんでした（{r.status_code}）: {r.text[:200]}")
        try:
            convert(r.content, out / f"{n + 1:03d}.jpg", max_side)
            n += 1
        except Exception as e:
            print(f"[{fid}] 読めない画像を飛ばしました: {name} ({e})")
    return n


# ---------------------------------------------------------------- 画像を作る
def download_zip(url: str) -> zipfile.ZipFile:
    r = requests.get(clean_link(url, "1"), timeout=600, headers=UA)
    r.raise_for_status()
    data = r.content
    if not data.startswith(b"PK"):
        raise RuntimeError("zip ではないデータが返ってきました（リンクが正しいか、公開設定を確認してください）")
    return zipfile.ZipFile(io.BytesIO(data))


def convert(raw: bytes, dest: Path, max_side: int = MAX_SIDE):
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "L"):
            bg = Image.new("RGB", im.size, (0, 0, 0))
            rgba = im.convert("RGBA")
            bg.paste(rgba, mask=rgba.split()[3])
            im = bg
        elif im.mode == "L":
            im = im.convert("RGB")
        im.thumbnail((max_side, max_side), Image.LANCZOS)
        im.save(dest, "JPEG", quality=JPEG_QUALITY, optimize=False)


def build_from_dropbox(fid: str, url: str, out: Path, max_side: int = MAX_SIDE) -> int:
    z = download_zip(url)
    files = sorted((n for n in z.namelist() if not n.endswith("/") and is_image(n)), key=natural_key)
    out.mkdir(parents=True)
    n = 0
    for name in files:
        try:
            convert(z.read(name), out / f"{n + 1:03d}.jpg", max_side)
            n += 1
        except Exception as e:  # 壊れた画像は飛ばす
            print(f"[{fid}] 読めない画像を飛ばしました: {name} ({e})")
    return n


def copy_from_pages(base: str, fid: str, count: int, out: Path):
    """変わっていないフォルダは、公開中のサイトから同じ画像を持ってくる（Dropbox は使わない）。"""
    out.mkdir(parents=True)
    q = bust()
    for i in range(1, count + 1):
        r = requests.get(f"{base}/{fid}/{i:03d}.jpg?{q}", timeout=120, headers=UA)
        r.raise_for_status()
        (out / f"{i:03d}.jpg").write_bytes(r.content)


def load_prev_state(base: str) -> dict:
    if not base:
        return {}
    try:
        r = requests.get(f"{base}/state.json?{bust()}", timeout=60, headers=UA)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        print("前回の状態を読めませんでした（全部作り直します）:", e)
    return {}


# ---------------------------------------------------------------- 本体
def max_side_of(entry) -> int:
    """folders.json の "max_side"（長辺の最大px）。書いていなければ 2048。"""
    try:
        v = int(entry.get("max_side", MAX_SIDE))
    except (TypeError, ValueError):
        v = MAX_SIDE
    return max(64, min(MAX_SIDE, v))


def main():
    folders = json.loads((ROOT / "folders.json").read_text(encoding="utf-8"))
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    force = os.environ.get("FORCE", "").lower() in ("1", "true", "yes")
    base = pages_base()
    prev = load_prev_state(base)
    prev_folders = prev.get("folders", {})
    now = time.time()

    token = dropbox_token()
    if token:
        print("Dropbox の API で一覧を確認します")
        full = force
    else:
        last_full = float(prev.get("full_at", 0) or 0)
        due = (now - last_full) >= FULL_SYNC_HOURS * 3600
        full = force or event != "schedule" or due or not prev_folders
        print("Dropbox の鍵が未設定です。", "全部ダウンロードします" if full else
              f"前回の全体更新から {FULL_SYNC_HOURS} 時間たっていないので何もしません")
        if not full:
            set_output("changed", "false")
            return

    # ---- どのフォルダが変わったか調べる
    plan = []   # (fid, name, url, url_key, sig, changed)
    sides = {str(e["id"]).strip(): max_side_of(e) for e in folders}
    subinfo = {}   # fid -> (親リンク, サブフォルダのパス, 画像の名前一覧)
    any_change = force or sorted(prev_folders) != sorted(str(e["id"]).strip() for e in folders)
    for entry in folders:
        fid = str(entry["id"]).strip()
        raw_url = str(entry.get("url", "")).strip()
        url, sub = split_sub(raw_url)
        name = entry.get("name", "")
        old = prev_folders.get(fid, {})
        side = max_side_of(entry)
        url_key = sha(clean_link(url) + (f"#sub{sub}" if sub else "") + ("" if side == MAX_SIDE else f"#max{side}")) if url else ""
        if not url:
            changed = old.get("count", 0) != 0 or old.get("url") != ""
            plan.append((fid, name, url, url_key, "", changed))
            any_change |= changed
            continue
        sig = ""
        if sub and not token:
            raise RuntimeError(f"[{fid}] 親フォルダ＋番号（#{sub}）の指定は、Dropbox の鍵（Secrets）が必要です")
        if token:
            try:
                if sub:
                    sig, spath, snames = sub_signature(token, url, sub)
                    subinfo[fid] = (url, spath, snames)
                else:
                    sig = list_signature(token, url)
            except Exception as e:
                # 一覧が取れない（リンクが消えた等）→ 公開中の画像をそのまま残す
                print(f"[{fid}] {e}")
                if old:
                    print(f"[{fid}] 前回の画像をそのまま使います")
                    plan.append((fid, name, url, old.get("url", ""), old.get("sig", ""), False))
                    continue
                raise
        changed = full or not old or old.get("url") != url_key or old.get("sig") != sig
        plan.append((fid, name, url, url_key, sig, changed))
        any_change |= changed

    if not any_change:
        print("どのフォルダも変わっていないので、更新しません")
        set_output("changed", "false")
        return

    # ---- 作る
    if SITE.exists():
        shutil.rmtree(SITE)
    SITE.mkdir()
    counts, state, errors = {}, {}, []

    def build_any(fid, url, out):
        if fid in subinfo:
            purl, spath, snames = subinfo[fid]
            return build_from_subfolder(token, fid, purl, spath, snames, out, sides[fid])
        return build_from_dropbox(fid, url, out, sides[fid])

    for fid, name, url, url_key, sig, changed in plan:
        out = SITE / fid
        old = prev_folders.get(fid, {})
        try:
            if not url:
                n = 0
                print(f"[{fid}] リンクが空なので 0 枚")
            elif not changed:
                try:
                    copy_from_pages(base, fid, int(old.get("count", 0)), out)
                    n = int(old.get("count", 0))
                    print(f"[{fid}] {name}: 変わっていないので前回の {n} 枚を使います")
                except Exception as e:
                    print(f"[{fid}] 前回の画像を持ってこられなかったので Dropbox から取り直します: {e}")
                    shutil.rmtree(out, ignore_errors=True)
                    n = build_any(fid, url, out)
            else:
                n = build_any(fid, url, out)
                print(f"[{fid}] {name}: Dropbox から {n} 枚（長辺 {sides[fid]}px 以下）")
            counts[fid] = n
            state[fid] = {"count": n, "url": url_key, "sig": sig}
        except Exception as e:
            errors.append(f"[{fid}] {e}")
            print(f"[{fid}] 失敗: {e}")

    if errors:
        print("\n失敗したフォルダがあるので公開を中止します（公開中のサイトはそのまま残ります）:\n" + "\n".join(errors))
        sys.exit(1)

    jst = timezone(timedelta(hours=9))
    updated = datetime.now(jst).strftime("%Y-%m-%d %H:%M")
    (SITE / "list.json").write_text(json.dumps({"updated": updated, "folders": counts}, ensure_ascii=False),
                                    encoding="utf-8")
    full_at = now if (full or not token) else prev.get("full_at", now)
    (SITE / "state.json").write_text(json.dumps({"full_at": full_at, "folders": state}), encoding="utf-8")

    names = {str(e["id"]).strip(): e.get("name", "") for e in folders}
    rows = "".join(f"<li>{fid} {names.get(fid, '')}: {c} 枚</li>" for fid, c in counts.items())
    (SITE / "index.html").write_text(
        f"<!doctype html><meta charset='utf-8'><title>Signage</title>"
        f"<p>更新: {updated}</p><ul>{rows}</ul>", encoding="utf-8")
    (SITE / ".nojekyll").write_text("", encoding="utf-8")
    set_output("changed", "true")
    print("\n完了:", counts)


if __name__ == "__main__":
    main()
