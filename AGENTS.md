# 事前集客LINEハーネス

クラウドファンディング公開前の LINE 準備をするハーネス。

## 事前集客を頼まれたら

「事前集客を手伝って」「事前集客を準備して」「公開前の LINE を作って」などと頼まれたら、最初に `.claude/skills/prelaunch-harness/SKILL.md` を読み、その手順どおりに進める。Claude Code 以外の AI のツールでも同じ。

## 守ること

- 配信の送信・予約、メニューの全員表示、削除を、プログラムに足さない(`harness.py` の `ALLOWED` が受付口の一覧)
- 文や見た目の直しは `templates/` で行う。プログラムを直すのは、仕組みを変える時だけ
- 鍵を、このフォルダの中・会話・表示に出さない
- 顧客や取引先の名前、実際の案件のデータを入れない(見本は架空の内容)
- 直したら試験を通す: `python -m unittest discover -s tests`

## 置き場所

- `templates/` 利用者が直す文と色 / `harness.py` 本体 / `tests/` 試験 / `docs/kata.md` 型 / `.claude/skills/prelaunch-harness/` 利用者を案内する手順(AI のツール共通)
