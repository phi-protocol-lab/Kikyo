# Security Policy — 『棋響 (Kikyo)』

## 想定利用モデルとスコープ
『棋響 (Kikyo)』は **ローカル PC（`127.0.0.1`）上の単一ユーザー専用デスクトップ Web アプリ** として設計されています。

- 外部ネットワークへの公開（`0.0.0.0` バインドやリバースプロキシ経由の公開、複数ユーザー共有サーバーとしての運用）は **非対応** です。
- 以下の多層防御を標準実装しています：
  - 起動ごとのワンタイム認証 URL（`/auth?token=...`）による `HttpOnly; SameSite=Strict` セッション Cookie ＋ `X-Kikyo-Token` CSRF 検証
  - `Host` / `Origin` / `Sec-Fetch-Site` / POST `Content-Type: application/json` の厳格検証
  - Windows `SO_EXCLUSIVEADDRUSE` によるローカルポート排他
  - 静的ファイル配信の起動時ホワイトリスト化（UNC パス・パストラバーサル・予約名遮断）
  - CSP / `X-Frame-Options: DENY` / `X-Content-Type-Options: nosniff` / `Referrer-Policy: no-referrer`
  - USI 実行ファイルパスの UNC・ネットワークドライブ・危険拡張子拒否（Windows `.exe` 限定）および Job Object による子プロセス確実終了
  - LLM 公式 4 プロバイダの固定 HTTPS エンドポイント化、`openai_compat` の SSRF・リダイレクト全面遮断、応答サイズ 4MB 上限
  - `parse_sfen` による 9×9 盤面・持駒・制御文字の厳格入力検証、および PyInstaller 凍結実行時の `sys.path` ロックダウン（未署名 `.py` サイドローディング遮断）

## ユーザーへの安全上の推奨事項
1. **信頼できない第三者製の実行ファイル**を USI エンジンとして指定しないでください。
2. API キーはブラウザ保存（`localStorage` 平文保持）より、**OS の環境変数**（`GEMINI_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `OPENROUTER_API_KEY`）での設定を推奨します。
3. 起動時にコンソールへ表示される認証 URL（`/auth?token=...`）を外部へ共有しないでください。
4. 配布バイナリ（`Kikyo-win64.zip`）を利用する際は、併記された `SHA256SUMS.txt` でハッシュ一致を確認してください。

## 脆弱性の報告方法
セキュリティ上の問題を発見された場合は、公開 Issue に攻撃手順を直接記載せず、リポジトリ管理者のプライベート連絡手段（GitHub Security Advisories 等）を通じてご報告ください。
