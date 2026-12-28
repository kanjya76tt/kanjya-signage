# サイネージ画像の自動更新

Dropbox のフォルダに入れた画像を、VRChat で読める番号付きの画像（001.jpg, 002.jpg …）にして
GitHub Pages に置き直します。3時間ごとに自動で更新されます。

## 最初の準備（1回だけ）

1. GitHub で新しいリポジトリを作る（例: `kanjya-signage`、**Public**）
2. このフォルダの中身（`sync.py` `folders.json` `README.md` `.github` フォルダ）をアップロード
   - リポジトリの「Add file → Upload files」にドラッグ＆ドロップ
   - `.github` が入らなかったときは「Add file → Create new file」で名前に
     `.github/workflows/sync.yml` と入力し、中身を貼り付けて保存
3. 「Settings → Pages → Build and deployment → Source」を **GitHub Actions** にする
4. 「Actions」タブ →「サイネージ画像の更新」→「Run workflow」
5. 緑のチェックになったら `https://ユーザー名.github.io/kanjya-signage/` に枚数の一覧が出ます

## フォルダのリンクを変えるとき

`folders.json` を編集して保存すると、すぐに更新が走ります。
Unity の「Tools → Kanjya → サイネージ自動更新」で入力したリンクから作ることもできます。

```json
[
  {"id": "01", "name": "出会い", "url": "Dropbox のフォルダの共有リンク"},
  {"id": "02", "name": "運動会2026", "url": "..."}
]
```

- `id` は Unity 側のサイネージの番号と合わせます
- リンクは Dropbox でフォルダの「リンクをコピー」で取れるもの（`?dl=0` のままで大丈夫）

## 画像を増やすとき

Dropbox のフォルダに画像を入れるだけです。3時間以内（急ぐときは Run workflow）に反映され、
ワールドでは次に入ったとき、または30分ごとの確認で表示が増えます。
画像はファイル名の順に並びます。
