# 棋響 (Kikyo) — 対話型・将棋検討室 技術説明書

![棋響 (Kikyo) — 対話型・将棋検討室](docs/images/kikyo_title_banner_wafu_1280x670.png)

> **人間の気づき × LLM の言葉 × 将棋 AI の計算**  
> Python 標準ライブラリのみ（ゼロ依存・`pip install` 不要）で動作する、ローカル Web GUI ＆ CLI 将棋検討・感想戦コーチ。
>
> 📖 **はじめての方・画像付き解説**: [公式紹介記事・操作ガイド（note）](https://note.com/phi_protocol_lab/n/n7960f13a1af5) ／ [取扱説明書](docs/KIKYO_USER_GUIDE.md)

---

## 1. コンセプトとアーキテクチャ

汎用 LLM 単体は「5〜10手先の厳密な計算（算数の壁）」と「2次元盤面からの空間構造把握（射線・ピン・玉退路・移動方向の壁）」を苦手とします。  
『棋響 (Kikyo)』は **USI 将棋エンジン（計算）**・**1D トポロジー差分翻訳層（構造抽出）**・**LLM（因果翻訳と対話）** の 3 層分離でこの壁を突破します。

```mermaid
flowchart LR
    UI["ブラウザ UI (ES Modules 6ファイル)<br/>盤面 / 分岐ツリー / グラフ / チャット"] <-->|"127.0.0.1 + ワンタイム認証 + CSRF"| Server["coach_gui/server.py<br/>4層HTTP防御 / 静的ホワイトリスト"]
    Server --> Tree["coach_gui/game_tree.py<br/>不変分岐ツリー / 前後本譜文脈"]
    Server --> EngSvc["coach_gui/engine_service.py<br/>常駐USI管理 / LRUキャッシュ1024"]
    Server --> Agent["coach_gui/agent_loop.py<br/>自律USI検証(最大3回) / Layer2動的補完"]
    Agent --> Llm["coach_gui/llm_client.py<br/>5プロバイダ / SSRF・リダイレクト遮断"]
    EngSvc --> Core["coach_core/ (9モジュール + shogi/)<br/>1D差分 / 1手パス検証 / 2層プロンプトSSOT"]
    Core --> Shogi["coach_core/shogi/ (3モジュール)<br/>盤面状態・SFEN / ルール審判 / 1D幾何"]
    Core <-->|"USIプロトコル (Job Object保護)"| USI["任意のローカルUSIエンジン<br/>(やねうら王 / 水匠 / dlshogi 等)"]
```

### ディレクトリ構成

| パス | 役割 |
| :--- | :--- |
| `shogi_coach_gui.py` | GUI 起動エントリポイント（`127.0.0.1` 限定・ワンタイム認証 URL・Windows CP65001 ＆ 終了フック・frozen `sys.path` ロックダウン） |
| `shogi_coach.py` | CLI（`what-if` / `analyze` / `review`）および `coach_core` 後方互換ファサード |
| `coach_core/shogi/` | 純粋将棋盤面エンジン 3 モジュール：`state.py`（Result契約・SFEN・ASCII）, `rules.py`（合法手・王手・ピン）, `geometry.py`（玉退路・1D射線） |
| `coach_core/` | コア 9 モジュール：`models.py`, `prompts.py`（2層キャッシュ SSOT）, `runtime_paths.py`, `moves.py`（USI/KIF/曖昧手解決）, `evaluation.py`, `topology.py`, `usi_client.py`, `resonance.py`（Floodgate共鳴統合）, `usecases.py` |
| `coach_gui/` | GUI バックエンド：`game_tree.py`, `engine_service.py`, `llm_client.py`, `agent_loop.py`, `server.py` |
| `coach_gui/static/` | フロントエンド：`index.html`, `style.css`, `js/`（`api.js`, `board_view.js`, `analysis_view.js`, `markdown.js`, `chat_panel.js`, `main.js` — XSS ゼロ DOM 構築） |
| `packaging/kikyo.spec` | Windows PyInstaller (`--onedir`) ビルド定義 |
| `scripts/build_windows_exe.ps1` | `.exe` ビルド・機密非混入チェック・ZIP・`SHA256SUMS.txt` 生成スクリプト |
| `docs/KIKYO_USER_GUIDE.md` | 一般ユーザー向け「取扱説明書」（配布 ZIP 同梱） |

---

## 2. 主な技術機能

- **絶対主語（▲先手 / △後手）1D トポロジー差分**: 射線軸表記＋矢印動詞化（`─味方支え→` / `─敵狙い→`）、偽ピンを除外した真の絶対ピン判定、接触天秤の利き駒名明記（`▲利き2[48玉,58金]`）、途中手の大駒回避検出（`※大駒回避`）、大駒安全可動域、玉の懐（2手先安全空間 BFS・上部開拓度）。
- **1手パス検証（Null Move）**: 放置時の本命脅威を `【詰めろ】` / `【放置厳禁】` / `【継続の狙い】` / 空間連関分離 `【別方面の...】` / 互角帯ツークツワンク `【手待ち・間合い局面(手番渡し歓迎)】` へ自動分類。
- **2段階検証 1局感想戦**: 生 KIF 水平線突破の遡及検出（`augment_horizon_breakthrough_records`）、Stage 2 純粋 `Δ勝率 >= 5.0%` 本命ゲート、非決着帯の詰み逃し専用優先度（`🚨勝敗直結(詰み逃し)`）、`1手間挟み合流`＆`相手最善のとがめPV` の 0ms 自動出力。
- **2層キャッシュ最適化プロンプト (`coach_core/prompts.py`)**: Layer 1（固定必須コア：API プロンプトキャッシュ対象）と Layer 2（レポート出現要素連動の動的ルール選択）を分離。自律検証結果で初出したタグのルールも自動補完。
- **自律 USI 検証 (`coach_gui/agent_loop.py`)**: 現在局面および `@Mainline_Context`（前後本譜）の任意 `ply` に対し、LLM が最大 3 回まで読み取り専用の `what_if` / `analyze`（本譜指定手数終了局面そのものの `moves=""` 直接解析含む）を発行して反事実検証。
- **フル HD 3 ペイン UI・PV ステップバー・フラット分岐ツリー (`coach_gui/static/`)**: 幅 1360px 以上で左（盤面）・中（自動ピン留め MultiPV＆クリック可能 PV ステップバー＋研究タブ）・右（AI チャット／レポート独立スクロール）の 3 ペインへ展開。初回起動時の利用規約・免責事項モーダルも標準搭載。

---

## 3. 3 つの使い方（目的別の選び方）

『棋響 (Kikyo)』は用途に合わせて 3 段階のスタイルで活用できます。

| 使い方 | 対象ユーザー | 特徴 |
| :--- | :--- | :--- |
| **① 手軽・無料 (`Kikyo.exe` ＋ Web 版 AI)** | Python なし・一般ユーザー | GitHub の **Releases** から `Kikyo-win64.zip` を解凍して `Kikyo.exe` を起動。「解説依頼プロンプト付きコピー」で普段の Web 版 Gemini / ChatGPT / Claude へ貼り付け（API キー不要）。詳細は [取扱説明書](docs/KIKYO_USER_GUIDE.md) ／ [画像付き紹介記事（note）](https://note.com/phi_protocol_lab/n/n7960f13a1af5)。 |
| **② GUI 完結 (`Kikyo.exe` / `.py` ＋ API 自律検証)** | 画面内で対話したい方 | ブラウザ内チャットから API 直結で質問。自律検証 ON にすると、AI 自身が裏の USI を最大 3 回自動実行して反事実検証しながら回答します。 |
| **③ 最大パワー・研究モード (`.py` × AI エージェント)** | AI エージェント利用者・研究用途 | Antigravity 等のコーディング AI エージェント環境で本リポジトリ（`.py` 一式）を開き、人間と AI エージェントが共同作業しながら `shogi_coach.py`（`what-if` / `analyze` / `review`）を自在に回すことで、回数制限のない深掘り検証や仮想盤面の制御実験（神 AI の謎手解明）まで行えます。 |

### GUI 起動（Python 開発環境）
```powershell
# Python 3.10+ (標準ライブラリのみで動作・pip install 不要)
python shogi_coach_gui.py

# エンジンやポートを指定する場合
python shogi_coach_gui.py --port 8765 --engine "C:\Shogi\YaneuraOu.exe"
```

### CLI 起動（AI エージェント協働・バッチ検証向け）
```powershell
python shogi_coach.py analyze --kif sample.kif --ply 36 --multipv 3 --movetime 500
python shogi_coach.py what-if --kif sample.kif --ply 39 --ask "▲79玉" --vs "▲69玉" --movetime 500
python shogi_coach.py review --kif sample.kif --top 5 --movetime 500
```

### API 直結デフォルトモデル一覧（モデル名未入力時）

| プロバイダ (`provider`) | デフォルトモデル | 環境変数 |
| :--- | :--- | :--- |
| `gemini` | `gemini-helium` | `GEMINI_API_KEY` |
| `anthropic` | `claude-sonnet-5-6` | `ANTHROPIC_API_KEY` |
| `openai` | `gpt-6.2-sol` | `OPENAI_API_KEY` |
| `openrouter` | `openrouter/free` | `OPENROUTER_API_KEY` |
| `openai_compat` | `llama3.1` | `OPENAI_COMPAT_API_KEY`（任意） |

---

## 4. セキュリティ設計（ローカル専用・多層防御）

詳細は [SECURITY.md](SECURITY.md) を参照してください。

- **4 層 HTTP 境界防御**: `127.0.0.1` 限定バインド ＋ Windows `SO_EXCLUSIVEADDRUSE` ポート排他 ＋ 起動時ワンタイム URL（`/auth?token=...` → `HttpOnly; SameSite=Strict` Cookie ＋ `X-Kikyo-Token`）＋ `Host` / `Origin` / `Sec-Fetch-Site` / POST `Content-Type: application/json` 厳格検証。
- **静的配信＆XSS 対策**: 起動時ファイルホワイトリスト完全一致（Windows UNC 0-Click Net-NTLMv2 防止）、全レスポンスへ CSP / `X-Frame-Options: DENY` / `nosniff` / `Referrer-Policy` 付与、フロントエンド DOM は `innerHTML`/`eval` 完全不使用。
- **USI・LLM・入力境界保護**: USI パスは UNC・ネットワークドライブ・`.bat` 等を拒否し Windows `.exe` 限定 ＋ Win32 Job Object による子プロセス確実終了 ＋ 必須タイムアウト。LLM 公式 4 プロバイダは HTTPS URL 固定、`openai_compat` はリンクローカル・`file://`・HTTP リダイレクトを遮断し 4MB 応答上限を設定。さらに `parse_sfen` の厳格入力検証と PyInstaller 凍結実行時の `sys.path` ロックダウンを実装。

---

## 5. Windows `.exe` ビルド手順 ＆ テスト実行

### Windows `.exe`（PyInstaller `--onedir`）のビルド
```powershell
# 初回のみ PyInstaller を導入（開発環境 .venv 推奨）
pip install pyinstaller

# ビルド・機密非混入検査・ZIP・SHA256SUMS.txt を一括生成
powershell -ExecutionPolicy Bypass -File scripts\build_windows_exe.ps1
```
成果物は `dist\Kikyo\Kikyo.exe`、`dist\Kikyo-win64.zip`、`dist\SHA256SUMS.txt` に出力されます。

### 自動テスト実行
```powershell
# pytest がある場合
pytest -q

# Python 標準ライブラリのみで実行する場合
python -m unittest discover -s tests -p "test_*.py"
```

---

## 6. ライセンス

[MIT License](LICENSE) — Copyright (c) 2026 phi-protocol-lab
