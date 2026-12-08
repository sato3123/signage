# デジタルサイネージ（管理PCで生成 → NAS → 表示PCで表示）

```
[管理PC] admin/manager.py                         [NAS] \\NAS\signage              [表示PC] display/launcher.pyw
 ・チャンネル（サイネージの種類）を作成            ├ app/            プレーヤー本体 ──自動更新──▶ app/player.py
 ・ソースフォルダ（複数・サブフォルダ込み）        ├ displays.json   PC名→チャンネル
   と Power BI を PNG に変換                       └ channels/<ID>/  manifest.json + images/ ──定期コピー──▶ cache/（オフライン時も表示）
 ・30分ごとに自動で生成・公開
```

- **変換はすべて管理PC**（PowerPoint あり）。表示PCは出来上がった画像を表示するだけなので、PowerPoint は不要
- 表示PCのプログラムは、管理ツールの「表示PCへプレーヤーを配信」で NAS に置くと、各表示PCが自動で更新・再起動する

---

## 0. Python なしで動かす（exe 版）

管理PC・表示PCとも **Python のインストールは不要** です。実行ファイル（exe）を1回だけ作って配ります。

### exe の作り方（どちらか）
- **A. Python がある PC で1回だけビルド**：`build\build_exe.bat` を実行する。作業用 PC でかまわない（10分ほどかかる）。
  `build\release\SignageAdmin` と `build\release\SignageDisplay` ができる
- **B. GitHub Actions（このリポジトリで設定済み）**：push するたびに `.github/workflows/ci.yml` が、次の3つを順に自動で行う
  1. テスト（Windows と Linux）
  2. Windows 用 exe のビルド
  3. 作った exe を Python なしで実際に動かす確認
  
  結果は GitHub の「Actions」タブで見られる。成功した実行の画面下部の Artifacts から `SignageAdmin` と `SignageDisplay` をダウンロードする

### 配置
| フォルダ | コピー先 | 初回にすること |
|---|---|---|
| `SignageAdmin` | 管理PC（例：`C:\SignageAdmin`） | `install.bat` を実行する（デスクトップへのショートカット作成と、30分ごとの自動生成タスク登録）→「Signage Admin」を起動し、「設定」タブで NAS を指定 |
| `SignageDisplay` | 各表示PC（例：`C:\Signage`） | `display.json` の `nas_root` を書き換えてから `install.bat` を実行する（スタートアップへ登録） |

- 最初に管理ツールで「表示PCへプレーヤーを配信」を1回押す。表示PCはこれを NAS から取り込んで表示を始める
- プレーヤー（表示側プログラム）を改良したときは、再ビルドしてできた `SignageAdmin\player` フォルダを管理PCの同じ場所に上書きし、「表示PCへプレーヤーを配信」を押す。各表示PCが自動で更新される
- 初めて exe を起動したとき、Windows SmartScreen の警告が出ることがある（署名のない exe のため）。「詳細情報」→「実行」で起動できる。社内配布の場合は、フォルダをウイルス対策ソフトの除外に入れておくと安心
- 管理PCには PowerPoint と Edge が必要（Power BI の取得に Edge を使う）。表示PCには何も必要ない

以下の「1. 管理PC」「2. 表示PC」は Python で直接動かす場合（開発用）の手順です。使い方の説明は exe 版も同じです。

---

## 1. 管理PC（`admin` フォルダ）

### 必要なもの（Python 版）
Windows 10/11、Python 3.10 以上、PowerPoint、Microsoft Edge（Power BI 用）

### セットアップ
1. `admin` フォルダを例えば `C:\SignageAdmin` に置く
2. `settings.json` の `nas_root`（公開先）を NAS のフォルダに書き換える。管理ツールの「設定」タブからも変更できる
3. `setup.bat` を実行する。パッケージのインストール、デスクトップへのショートカット作成、30分ごとの自動生成タスク登録までを行う
4. デスクトップの「Signage Admin」から管理ツールを起動する

### 管理ツールの使い方
**サイネージ（チャンネル）タブ**
- 「追加」でチャンネルを作る。ID は半角英数字で、例：`lobby`、`factory`
- チャンネルごとに解像度と1枚の表示秒数を設定する。縦型モニターなら 1080×1920
- 「フォルダ追加」でソースフォルダを何個でも登録できる。サブフォルダの中まで全部読み込む
- 「Power BI 追加」でレポートの URL を登録する
- 表示順は次のとおり
  1. 登録したソースの順（↑↓ で並べ替え）
  2. 各フォルダの中は「サブフォルダ/ファイル名」の自然順。`2` は `10` より前になる
  3. ファイルの中はページ順
- ソースをダブルクリックすると、そのソースだけ表示秒数を変えられる
- 対象のファイル：PPTX・PPT・PDF・PNG・JPG・BMP・GIF・TIFF
- 読み込まないもの：`~$`・`.` で始まるファイル、`_` で始まるフォルダ。下書きは `_下書き` のような名前のフォルダに入れておくとよい
- PowerPoint の非表示スライドは表示しない

**表示PCの割り当てタブ**
- 表示PCのコンピューター名とチャンネルの対応を登録して「NASへ保存」を押す。表示PCは次の同期で切り替わる
- 登録していないPCは、表示PC側の `display.json` の `channel` を表示する

**下部のボタン**
- **すべて生成・公開 / 選択中だけ生成・公開**：その場で変換して NAS に公開する。普段は30分ごとに自動で実行される
- **表示PCへプレーヤーを配信**：`admin\player` の内容を NAS に配信する。表示PCは自動で更新される
- **Power BI サインイン**：ブラウザが開くのでサインインし、レポートが表示されたらブラウザを閉じる。最初に1回と、サインインが切れたときに使う

### Power BI の URL
Power BI でレポートを開き、「ファイル」→「埋め込みレポート」→「Web サイトまたはポータル」で表示される URL（`reportEmbed?...&autoAuth=true`）を使う。メニューの無いレポート画面だけを撮れる。
ページを指定するときは `&pageName=ReportSectionXXXX` を付ける（値は、通常のレポート URL の末尾にある）。
取得に失敗したとき（サインイン切れなど）は、前回取得した画像をそのまま使う。

### 安全のための動き
- ソースフォルダに一時的にアクセスできないときは、そのチャンネルを公開しない。表示PCは前回の内容を表示し続ける
- 更新されてから30秒以内のファイルは、コピー途中の可能性があるため次回に回す
- ログ：`admin\logs\build.log`

---

## 2. 表示PC（`display` フォルダ）

### 必要なもの（Python 版）
Windows 10/11、Python 3.10 以上。PowerPoint は不要

### セットアップ
1. `display` フォルダを例えば `C:\Signage` に置く
2. `display.json` の `nas_root` を NAS のフォルダに書き換える
3. `setup.bat` を実行する。最後にこのPCのコンピューター名が表示されるので、管理ツールでチャンネルを割り当てる
4. 初回だけ、管理ツールで「表示PCへプレーヤーを配信」を1回実行しておく
5. サインインし直すか再起動すると、全画面表示が始まる

### display.json
| 項目 | 内容 |
|---|---|
| `nas_root` | NAS のフォルダ（`\\\\NAS\\signage` のように `\` を2つ重ねる） |
| `channel` | 管理ツールで割り当てていない場合に表示するチャンネル |
| `sync_interval_min` | NAS を確認する間隔（分） |
| `screen_index` | 表示するモニター（0 から数える） |
| `allow_exit_key` | Esc / Ctrl+Q で終了できるか。本番では `false` を推奨 |
| `keep_display_on` | 画面OFFやスリープを抑止する |

### 動作
- NAS につながらないときは、ローカルのキャッシュ（`cache` フォルダ）で表示を続ける
- 新しい内容の画像がそろってから表示を切り替える。コピーの途中で切り替わることはない
- **自動更新**：NAS の `app\version.txt` が変わると、プレーヤーが終了する。`launcher.pyw` が新しい版を取り込んで再起動する。`requirements.txt` が変わった場合は、パッケージも自動でインストールする
- **自動で前の版に戻す**：新しい版が起動直後に3回続けて落ちたら前の版に戻し、その版はスキップする。次に新しい版を配信すれば、また更新される
- 異常終了したときは5秒後に再起動する
- ログ：`cache\launcher.log`、`cache\player.log`

### 安定運用のために
- `netplwiz` で自動サインインを設定する（停電などで再起動したあとも自動で表示するため）
- Windows Update の再起動時刻、通知、スクリーンセーバーを無効にしておく
- 自動更新されるのは `app` フォルダ（player.exe / player.py）だけ。ランチャー（SignageLauncher.exe / launcher.pyw）自体を変えたいときは、各PCで手動で入れ替える

---

## 開発者向け：テスト

```
pip install -r admin/requirements.txt -r requirements-dev.txt
python -m pytest -v tests          # 単体テスト・結合テスト
python build/build_release.py      # exe をビルド
python tests/smoke_exe.py          # ビルドした exe を実際に動かして確認
```
