# Shared Stocks - 2人共有版

ログイン名・パスワード入力なしの共有ポートフォリオです。

## 動作
- 日本株を銘柄コードで登録
- 株数 / 取得単価を保存
- 起動時に株価更新
- 下スワイプ / 更新ボタンで株価更新
- 2人とも同じDBを見るので追加・削除・価格が共有される
- `DATABASE_URL` がないローカル環境ではSQLiteを使用
- 公開環境ではSupabase PostgreSQLを使用

## ローカル起動
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 app.py
```

## Supabase
Supabase Dashboardの `Connect` から **Session pooler** の接続文字列をコピーして `DATABASE_URL` に設定してください。
RenderはIPv4環境のため、SupabaseのDirect connectionではなくSession poolerが安全です。

## Render
このリポジトリには `render.yaml` が入っています。
RenderでBlueprintとしてGitHubリポジトリを選び、`DATABASE_URL` だけ入力すれば起動できます。
`SHARE_KEY` と `FLASK_SECRET_KEY` は自動生成されます。

デプロイ後、RenderのEnvironment画面で `SHARE_KEY` を確認して、最初だけ以下のURLを2人で開きます。

`https://あなたのアプリ.onrender.com/?key=SHARE_KEY`

一度開けばCookieに保存され、以後は通常URLだけで開けます。

## 注意
`yfinance` は非公式データ取得です。個人・少人数の試作向けです。株価データの提供条件や安定性が変わる可能性があります。
