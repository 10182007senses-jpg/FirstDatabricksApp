# タスクの一覧: KUMIT 常駐 AI エージェント（デモ版）

計画: `tasks/plan-ai-agent.md` ／ 設計書: `spec/SPEC-ai-agent.md`
テストの実行: `.venv/bin/python -m pytest -q`

## 第0段階：確かめることと、ユーザー作業

- [x] **T0 危ないところの確認**（結果は `tasks/plan-ai-agent.md`）（XS、コードは捨ててよい）
  - 内容：
    - llama 3.3 70B に、ツールを3つ渡して頼み方を5パターン試す。正しいツールと引数を選べるかを見る
    - 今の `solver` の部品で、1つの枠だけ代わりの先生と教室を探せるかを、手元のデータで試す
  - 受け入れ条件：両方について、できる・できないと、だめなときの代わりの方法をユーザーに報告する
  - 確認：スクラッチのスクリプトの出力
  - 依存：なし

- [ ] **U1 鍵の作り直し**（ユーザー作業）
  - 内容：`fetch_refresh_token.py` のスコープに `https://www.googleapis.com/auth/spreadsheets.readonly` を足して実行する。Secrets の `kumit-gmail/refresh_token` を上書きする
  - 受け入れ条件：Job から回答シートの1行目を読める（T5 で確かめる）

- [ ] **U2 デモ用フォームを作る**（ユーザー作業、質問の一覧は Claude が書く）
  - 内容：テスト用 Google アカウントでフォームを作る。並びは本番と同じにする
    - メールアドレス
    - 講師名
    - 1/10・1/17・1/24・1/31 の日付の列
    - 臨時の相談の列（1つ）
  - 受け入れ条件：回答シートの ID を Claude に渡す

## 第1段階：土台

- [x] **T1 デモ用のデータ**（S）
  - 内容：`tools/seed_demo.py` を作る
    - 架空の先生12人、今の授業と教室の構成、2027-01 の開催枠（8枠）を入れる
    - どの枠にも、割り当てに入らない空いている先生を1〜2人残す
    - 先生役2人と事務役のアドレスは、引数で受け取る
    - 架空の先生10人分の回答を CSV で書き出す
    - `--reset` を付けると、その月のデータと提案を消して元に戻す
  - 受け入れ条件：
    - SQLite に入れて KUMIT を起動すると、マスターと開催枠が見える
    - 2回実行しても同じ状態になる
    - リポジトリに本物のアドレスが入らない
  - 確認：pytest（seed を2回実行して件数が同じになる）。手元で起動して見る
  - ファイル：`tools/seed_demo.py`、`tests/test_seed_demo.py`
  - 依存：なし

- [x] **T2 提案の受け箱の中身**（M）
  - 内容：
    - `agent_proposal` / `agent_item` / `agent_run` のテーブルを足す
    - `scheduler/proposal.py` を作る。中身は次のとおり
      - 提案の作成（変更を仮に当てて `rules.check_must` をかける。指紋を保存する）
      - 承認（指紋を比べてから当て、承認の直前の状態を保存する）
      - 却下
      - 取り消し（最後の1件だけ）
      - 古い早見表の案を「置き換え済み」にする
    - 変更の種類は5つ：`replace_plan`、`set_assignment`、`add_room_block`、`remove_availability`、`add_master_row`
  - 受け入れ条件：
    - 承認するまで、どのテーブルも変わらない
    - 承認して取り消すと、元と同じになる
    - 指紋が違う提案は反映せず、「古い」になる
  - 確認：pytest（`tests/test_proposal.py`）
  - ファイル：`scheduler/schema.py`、`scheduler/proposal.py`、`scheduler/data_access.py`、`tests/test_proposal.py`
  - 依存：なし

- [x] **T3 代わりの先生・教室を探す**（M）
  - 内容：`scheduler/repair.py` を作る
    - `substitute_teacher`：その枠以外の割り当てを固定し、同じ授業を受け持てる、空いている先生を、案を作るときと同じ優先順位で選ぶ
    - `relocate_room`：使えなくなった教室の授業を、ほかの教室へ移す
    - 見つからなければ「外す」を返す
  - 受け入れ条件：
    - ルール違反（`check_must`）を新しく作らない
    - 優先順位の高い先生から選ぶ
    - 見つからないときは「外す」になる
  - 確認：pytest（`tests/test_repair.py`）
  - ファイル：`scheduler/repair.py`、`tests/test_repair.py`
  - 依存：T0

### チェックポイント A
- [x] pytest がすべて通る（既存の78件＋新しいテスト）
- [ ] ユーザーに途中の報告をする

## 第2段階：フォーム → 早見表の提案

- [x] **T4 チャット欄と提案カード**（M、AI はまだ使わない）
  - 内容：
    - `dmc.AppShellAside` で右側にチャット欄を置く。たためる
    - 開いたときに、決まった文で話しかける（未処理の提案と、要確認の件数）
    - 提案カードに載せるもの：変わるところ、理由、ルール違反、承認・却下・取り消しのボタン、Excel のダウンロード
    - 違反があるときは、2回押さないと承認できない
  - 受け入れ条件：手元で、提案を承認・却下・取り消しでき、割り当ての画面にすぐ反映される
  - 確認：pytest（画面の描画テスト）。手元で起動して操作する
  - ファイル：`ui_chat.py`、`app.py`、`tests/test_app_smoke.py`
  - 依存：T2

- [x] **T5 フォームの見張りと、早見表の新しい案**（M）
  - 内容：
    - `agent/google_api.py`：OAuth と Sheets の `values.get`
    - `agent/form_watch.py`：
      - 「アドレス＋行の中身のハッシュ」で、新しい行と直された行を見分ける
      - 先生1人分を入れ直す入口を `manager` に足す
      - `replace_plan` の提案を作る（Excel・依頼メールの見本付き）
      - 確定した月には案を出さない
      - 臨時の相談の列は「要確認」にする
    - `agent/run.py`：Job の入口。`agent_run` に記録する
  - 受け入れ条件：
    - 偽物の回答シートで、提案が1件できる
    - 同じシートでもう一度動かしても、何も増えない
    - 1人の答えを直すと、その先生だけ入れ直される
  - 確認：pytest（`tests/test_agent.py`）。手元で `agent/run.py` を SQLite と偽物のシートで動かし、T4 の画面に提案が出る
  - ファイル：`agent/google_api.py`、`agent/form_watch.py`、`agent/run.py`、`scheduler/manager.py`、`tests/test_agent.py`
  - 依存：T1、T2、T4

- [x] **T6 Databricks に載せる**（M、作る前にユーザーに確認する）
  - 2026-12-17 済：スキーマ kumit_demo（seed 済み）、アプリ kumit-demo（tools/deploy_demo.sh でワークスペースのコピーから。main へのマージは不要）、ジョブ kumit-demo-agent（定期実行なし）。Volume は使い道がないので作らない。ジョブ実行で「回答10行・提案1件・要確認2件」、2回目は0行
  - 2026-12-17 チェックポイント B 済：ユーザーが画面で提案を確認・承認した
  - 内容：
    - スキーマ `workspace.kumit_demo` と Volume `files` を作る
    - seed を投入する
    - アプリ `kumit-demo` を作る（`APP_SCHEMA=kumit_demo`）
    - Job を作る（Git の main、定期実行は止めておく）
    - ブランチをマージしないと Job とアプリが Git から読めないので、その手順はユーザーに相談する
  - 受け入れ条件：本物のフォームに回答 → Job を「今すぐ実行」→ kumit-demo に提案が出て、承認できる
  - 確認：Job の実行結果と、画面をユーザーが見る
  - ファイル：`app.yaml`（デモ用の設定の置き方による）、`agent/job.json`
  - 依存：T5、U1、U2

### チェックポイント B
- [ ] 本物のフォームから提案まで通る
- [ ] ユーザーが kumit-demo の画面で確かめる

## 第3段階：メール

- [x] **T7 メールの見張り：教室の使用不可**（M）
  - 2026-12-17 済：偽物のメールと偽物の AI でテスト（提案・二重読みなし・対象外・壊れた JSON など6通り→要確認）。本物の qwen3.5 で文面5通を正しく読めた。qwen3.5 は先に考えるので max_tokens を 6000 にした。先生からのメールは記録せず T8 に残す
  - 内容：
    - `agent/mail_watch.py` を作る
      - 差出人で分ける
      - 引用を取り除く
      - 名前を記号にして AI に渡す
      - 返ってきた JSON を確かめる
      - `add_room_block` と、T3 の `relocate_room` で提案を作る
    - `agent/google_api.py` に Gmail の list と get を足す
  - 受け入れ条件：
    - 偽物のメールと偽物の AI で、提案が1件できる
    - 知らない差出人は読まない
    - 壊れた JSON や、マスターにない教室は「要確認」になる
  - 確認：pytest
  - ファイル：`agent/mail_watch.py`、`agent/google_api.py`、`agent/run.py`、`tests/test_agent.py`
  - 依存：T3、T5

- [x] **T8 メールの見張り：欠席**（S）
  - 2026-12-17 済：偽物のメールで代わりの先生の提案・代わりがいないときの「外す」・欠席でないメール→要確認・もともと出られない日→提案なし。台本どおり先生役Aが 1/17 を休むと、回答が「午前午後／午前のみ／午後のみ」のどれでも代わりが見つかり違反0（デモ用データの調整は不要）。本物の qwen3.5 で文面5通を正しく読めた（「来週の土曜」は開催日でないので要確認）
  - 内容：先生のアドレスから来たメールを欠席として読む。`remove_availability` と、T3 の `substitute_teacher` で提案を作る
  - 受け入れ条件：
    - 偽物のメールで、代わりの先生の提案ができる
    - 代わりがいなければ「外す」の提案になる
  - 確認：pytest
  - ファイル：`agent/mail_watch.py`、`tests/test_agent.py`
  - 依存：T7

- [x] **T9 AI の読み取りの精度確認**（S）
  - 2026-12-17 済：qwen3.5 で 10/10 通。llama ではなく qwen3.5 で確かめた。プロンプトの直しは不要だった
  - 2026-12-17 作り直し：何の連絡か(教室/欠席/その他)を差出人ではなく AI が本文から決める形にした(差出人は「読むかどうか」だけに使う)。事務からの先生の欠席、先生からの教室の不具合、1通に両方、も読める。名字だけ(「宇野先生」)も記号にして AI に渡す。16/16 通
  - 内容：
    - 教室の連絡5通と欠席5通の文面を作る
    - 本物の llama で読ませる確認スクリプトを作る
    - だめなものは、プロンプトを直して読めるようにする
  - 受け入れ条件：10通のうち9通以上、正しく読める
  - 確認：`tools/check_mail_extract.py` の出力
  - ファイル：`tools/check_mail_extract.py`、`tests/fixtures/mails/`
  - 依存：T7、T8

### チェックポイント C
- [ ] 本物のメール2通（ユーザーが送る）→ 提案2件 → 承認と取り消し

## 第4段階：チャット

- [ ] **T10 AI チャット**（M）
  - 内容：
    - `llm.LLMClient.chat(messages, tools)` を足す
    - `scheduler/chat.py` に読むだけのツールを作る：`list_proposals`、`get_proposal`、`get_plan`、`get_availability`、`get_free_rooms`、`get_masters`、`get_agent_log`、`explain_screen`
    - 話しかけを AI の文にする
    - 雑談にも答える
    - データについては、必ずツールを見てから答える
  - 受け入れ条件：
    - 「1月の〇〇先生は何コマ？」に、正しい数で答える
    - AI に渡したツールでは、何も書き換えられない
  - 確認：pytest（`tests/test_chat.py`、AI は偽物）。手元で本物の qwen3.5 に聞く
  - ファイル：`scheduler/llm.py`、`scheduler/chat.py`、`ui_chat.py`、`tests/test_chat.py`
  - 依存：T4、T0
  - 進み具合（12/16）：ツール・会話・データへの質問・雑談はできた（本物の qwen3.5 で確認）。残りは、開いたときの話しかけを AI の文にすること（今は決まった文）

- [x] **T11 チャットから頼む変更**（S）
  - 内容：`propose_assignment_change` のツールを作る。AI はこれで提案を作るだけ。反映はカードの承認ボタンで行う
  - 受け入れ条件：「1/10 の午前を〇〇先生に」で提案カードが出る。承認すると変わる
  - 確認：pytest。手元で本物の qwen3.5 に頼む
  - ファイル：`scheduler/chat.py`、`tests/test_chat.py`
  - 依存：T10

- [x] **T12 チャットからのマスター登録**（S）
  - 内容：`propose_master_row` のツールを作る。カードには足す行の全部の列を出す。同じ名前がすでにあれば警告する
  - 受け入れ条件：「山田さんを追加、デジタルイラスト担当」で、先生の行と担当の行の提案が出る。承認するとマスターに入る
  - 確認：pytest
  - ファイル：`scheduler/chat.py`、`scheduler/proposal.py`、`tests/test_chat.py`
  - 依存：T11

### チェックポイント D
- [ ] 台本の手順1〜9が、kumit-demo で通しで動く

## 第5段階：仕上げ

- [ ] **T13 動いていることの表示**（XS）
  - 内容：画面の上に、最後に見張った時刻・次に見張る時刻・直近の結果を出す
  - 受け入れ条件：Job を動かしたあと、画面を開き直すと時刻が新しくなっている
  - ファイル：`ui_chat.py`
  - 依存：T5

- [ ] **T14 録画の準備**（S、ユーザーと一緒に行う）
  - 内容：
    - 鍵を作り直す
    - `seed_demo.py --reset` でデータを元に戻す
    - 架空の10人分の回答を貼る
    - アプリを起動する
    - 定期実行を始める
    - 通しで2回練習する
    - 録画が終わったら、定期実行を止める
  - 受け入れ条件：台本を止めずに2回通せる
  - 依存：チェックポイント D

### チェックポイント 完了
- [ ] 設計書 1章の成功の条件をすべて満たす
- [ ] 録画が終わったら、定期実行を止めた
