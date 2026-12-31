#!/bin/sh
# デモ用アプリ kumit-demo に、今のコミットの中身を置いてデプロイする(本番の trial-class-scheduler には触らない)。
#   tools/deploy_demo.sh <プロファイル>        例: tools/deploy_demo.sh kumit
# app.yaml だけ deploy/demo/app.yaml に差し替える(スキーマ kumit_demo、チャットのモデル)。
set -eu
PROFILE=${1:?プロファイル名を指定してください}
ME=$(databricks current-user me -p "$PROFILE" -o json | python3 -c "import json,sys;print(json.load(sys.stdin)['userName'])")
ROOT="/Workspace/Users/$ME/kumit-demo"
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
git archive HEAD | tar -x -C "$STAGE"
cp deploy/demo/app.yaml "$STAGE/app.yaml"
rm -rf "$STAGE/tests" "$STAGE/gas" "$STAGE/docs" "$STAGE/spec" "$STAGE/tasks"
databricks workspace import-dir "$STAGE" "$ROOT" --overwrite -p "$PROFILE" > /dev/null
databricks apps deploy kumit-demo --source-code-path "$ROOT" -p "$PROFILE"
