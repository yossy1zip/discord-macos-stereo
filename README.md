# Discord Stereo for macOS

macOS 版 Discord のボイスチャットで発生する **「MacBook Pro 内蔵スピーカーで右側からしか音が出ない問題」を解除し、左右ステレオで聴けるようにする** パッチャー＆ macOS スタイル Hub です。  
オプションで、[ProdHallow/Discord-Stereo-Windows-MacOS-Linux](https://github.com/ProdHallow/Discord-Stereo-Windows-MacOS-Linux) 相当の **送信側ステレオ化（2ch / 48kHz / フィルタバイパス）** も同じ UI / CLI から個別に ON/OFF できます。

- **Universal バイナリ対応**: Apple Silicon（`arm64`）と Intel Mac（`x86_64`）の両スライスを同時にパッチ
- **バージョン非依存**: オフセットのハードコードを行わず、Mach-O シンボル＋命令パターン解析で安全に検出
- **依存ライブラリゼロ**: Python 3 標準ライブラリのみで動作（Tk 8.5 を使わないネイティブ macOS WKWebView ウィンドウ＋ブラウザ自動フォールバック）
- **安全なバックアップ＆復元**: 純正 `discord_voice.node` と `Discord Helper (Renderer).app` を自動バックアップし、ワンクリックで元に戻せる
- **対応クライアント**: Discord (Stable) / Discord PTB / Discord Canary / Discord Development

---

## なぜ MacBook Pro で右スピーカーからしか音が出ないのか？

Discord が内部で使用している WebRTC（`modules/audio_device/mac/audio_device_mac.cc`）には、MacBook Pro の内蔵マイク（左スピーカー付近）へのハウリングを防ぐための以下の処理が組み込まれています：

1. `AudioDeviceMac::Init()` が `sysctlbyname("hw.model")` を調べ、`MacBookPro` で始まる機種で `_macBookPro = true` を設定
2. `InitPlayout()` / `HandleDataSourceChange()` が内蔵スピーカー（`'ispk'`）を検出すると `_macBookProPanRight = true` を設定
3. `RenderWorkerThread()` が**左チャンネルを `0`（無音）にし、左右を合成して右チャンネルだけに出力**

本ツールはこの 4 箇所（`arm64` + `x86_64` 計 8 サイト）を安全に無効化し、Discord 本来の 2ch ステレオ再生を左右スピーカーからそのまま鳴らせるようにします。

---

## 使い方

> **macOS 権限について**: 最近の macOS では `~/Library/Application Support/discord` が TCC で保護されているため、初回に **システム設定 ＞ プライバシーとセキュリティ ＞ フルディスクアクセス** で使用中のターミナル（Terminal / iTerm2 / Warp 等）を ON にし、ターミナルを再起動してください。GUI 上からもワンクリックで設定画面を開けます。

### 1. GUI（macOS スタイル Stereo Hub）で使う

Finder から **`Launch Stereo Hub.command`** をダブルクリックするか、ターミナルで以下を実行します：

```bash
python3 discord_stereo_hub.py
```

- **ステレオ再生修正（右スピーカー問題解除）**: デフォルト ON
- **ステレオ送信（2ch / 48kHz / フィルタ無効）**: 必要なときだけ ON（BlackHole / Loopback / 2ch I/F 利用時向け）
- 右上の `☀` / `☾` でライト／ダーク外観を切り替え可能（起動時は macOS のシステム外観に自動追従）

### 2. CLI で使う

```bash
# 現在の状態を確認
python3 discord_stereo_hub.py status

# 再生ステレオ修正のみ適用（既定）
python3 discord_stereo_hub.py install

# 再生ステレオ修正 ＋ 送信ステレオ化を両方適用
python3 discord_stereo_hub.py install --transmit

# バイナリ・署名・WebRTC ログを総合診断
python3 discord_stereo_hub.py verify

# 純正状態に復元
python3 discord_stereo_hub.py revert
```

複数クライアントが入っている場合は `--flavor PTB` / `--flavor Canary` 等で指定できます。  
任意の `discord_voice.node` をオフライン検証・パッチしたい場合は `--node /path/to/discord_voice.node` が使えます。

---

## 送信ステレオ化を使うときの Discord 側設定（任意）

「ステレオ送信」を ON にした場合、Discord 側の後段処理でモノラルに戻されないよう **ユーザー設定 ＞ 音声・ビデオ** を以下に設定してください：

- **ノイズ抑制**: なし（Krisp は別モジュールでモノラル処理のため）
- **エコー除去**: オフ
- **自動ゲイン調整**: オフ
- **入力デバイス**: 2ch 対応の仮想オーディオ（BlackHole 2ch / Loopback 等）または 2ch オーディオインターフェース（Mac 内蔵マイクは物理 1ch のためステレオになりません）

---

## 画面共有（画面収録権限）についての初回設定

macOS の Hardened Runtime の仕様上、パッチ済み `discord_voice.node` を読み込むために `Discord Helper (Renderer).app` へ `com.apple.security.cs.disable-library-validation` を付与して ad-hoc 再署名します。

この影響で画面共有を使う場合のみ、初回に 1 度だけ以下の手順が必要です（GUI の「画面共有の権限ガイド」からパスをワンクリックコピーできます）：

1. Discord を完全に終了する
2. **システム設定 ＞ プライバシーとセキュリティ ＞ 画面収録とシステムオーディオ録音** を開く
3. 左下の **`+`** をクリック → **`Cmd + Shift + G`** を押し、以下を貼り付けて追加する
   ```text
   /Applications/Discord.app/Contents/MacOS/Discord
   ```
4. 追加された項目のスイッチを ON にし、Finder または Dock から Discord を起動する

> **Note**: Discord が自動アップデートで `discord_voice.node` を上書きした場合は、もう一度本ツールから「パッチを適用」を実行してください（Renderer Helper の署名は維持されるため、画面共有の再設定は不要です）。

---

## テスト

```bash
# 合成 Universal Mach-O バイナリに対するユニットテスト
python3 -m unittest discover -s tests -v

# 手元の実 discord_voice.node に対するフル検証（24 サイト）
DISCORD_VOICE_NODE_PATH="/path/to/discord_voice.node" python3 -m unittest discover -s tests -v
```

---

## 注意事項 / Disclaimer

- 本リポジトリは研究・個人利用を目的としており、Discord Inc. とは一切関係ありません。
- クライアントバイナリの改変は Discord の利用規約（Terms of Service）に抵触する可能性があります。自己責任でご利用ください。
- 詳しい技術仕様は [docs/TECHNICAL.md](docs/TECHNICAL.md) を参照してください。
