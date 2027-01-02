# local-ci

GitHub Actions の実行枠に依存せず、macOS 上の専用 git worktree で CI ジョブを実行します。既定では現在の `HEAD` コミットを対象にし、未コミットの変更は含めません。実行後（Ctrl-C、SIGTERM、SIGHUP による中断時も含む）に作成した worktree を削除し、作業中のチェックアウトのファイル、HEAD、index、ブランチを変更しません。git フックの中から起動しても同じです（`GIT_DIR` や `GIT_INDEX_FILE` など、対象リポジトリを変える 16 個の環境変数を、`local-ci` の git / gh とジョブの両方から除きます。`GIT_SSH_COMMAND` や `GIT_CONFIG_*` など認証に使う変数は残します）。

## インストール

Python 3.11 以上、`uv`、`git` 2.30 以上（`git rev-parse --end-of-options` を使うため）が必要です。GitHub 報告と PR 監視には `gh` が必要です。

```sh
uv tool install git+https://github.com/Y-Kanekoo/local-ci
# またはクローンしたディレクトリで
uv tool install .
```

## クイックスタート

```sh
local-ci run ~/Projects/my-app
local-ci run ~/Projects/my-app --ref main --only lint,test
local-ci run ~/Projects/my-app --stage static,unit --fail-fast
local-ci run ~/Projects/my-app --pr 42 --report comment
local-ci plan ~/Projects/my-app --ref main
local-ci plan ~/Projects/my-app --json
local-ci logs my-app
local-ci gate-report --repo my-app --expected-sha "$(git rev-parse HEAD)" --require-check lint --require-check test
```

設定の優先順位は、対象コミットの `.local-ci.yml`、`$LOCAL_CI_HOME/repos/<repo名>.yml`、自動検出です。外部設定は対象リポジトリへコミットせずに使えます。`config_source` を `result.json`、`summary.md`、`plan` に記録します。`--only` / `--skip` は `kind` のカンマ区切り、`--stage` はステージ（下記）のカンマ区切りで、併用すると両方の条件に合うジョブだけを実行します。`--keep-worktree` で作成した worktree を残せます。`LOCAL_CI_HOME` で保存先（既定 `~/.local-ci`）を変更できます。

`run` は各ジョブ・フックの開始と終了を stderr に表示します。`--quiet` で抑制できます。`run-all` では行の先頭にリポジトリ名を表示します。`plan` は指定 ref の一時 worktree で設定とファイルを読み、ジョブの名前・kind・workdir・コマンド・ステージ・スキップ予定と理由、`fail_fast` を表示してから worktree を削除します。`--json`、`--stage` も利用できます。

### 中断と後始末

- SIGTERM と SIGHUP も Ctrl-C と同じく、ジョブを停止し、`after` と worktree の削除を終えてから終了します。終了状態は最初に届いたシグナルに従います。`nohup` で無視している SIGHUP はそのまま無視します。
- ジョブの成否が決まった後に中断しても、`result.json` と commit status の結果は変わりません。
- worktree を削除できなくてもジョブの結果は変えず、警告を表示します。SIGKILL と電源断では後始末できません。
- `run-all` を中断すると、実行中のリポジトリを止め、待機中のリポジトリは始めません。`latest.md` / `latest.json` の更新と Discord への送信も行いません。
- 正常に終わったジョブが残した常駐プロセスは停止しません（`before` で起動したサービスを後続が使うため）。`after` で停止してください。

## 2層 CI の恒久運用（ゲート）

検証の正ゲートは local-ci の2層構造とする（2026-11-17 確定の恒久運用。一時的な節約策ではない）。

- **軽い層**（stage `static` + `unit`）: グローバル pre-push フックから `scripts/pre-push-local-ci-gate.sh` を同期実行し、失敗したら push を止める
- **重い層**（stage `api` + `e2e` と、実測で数分を超えるジョブ）: push は止めず、launchd の `watch --once`（900 秒間隔）が非同期に全ステージを実行し、結果を commit status へ返す
- GitHub Actions に残すのは定期自動化とクラウド必須（手動トリガーのみ）。新規リポジトリに Actions の開発 CI は原則入れない

詳細な運用ルールと新規リポジトリへの適用手順は [docs/ci-two-tier.md](docs/ci-two-tier.md)、設定の雛形は [examples/two-tier.local-ci.yml](examples/two-tier.local-ci.yml) を参照。

## テストの4段階（stage）

各ジョブは `stage` を持ち、**static（静的解析）→ unit（ユニットテスト）→ api（API・契約テスト）→ e2e（E2E）** の順に実行します。development-hub のテスト標準（docs/testing-standard.md）と同じ流れです。

| kind | 既定の stage | 例 |
|---|---|---|
| `setup` | setup（常に最初。`--stage` で絞っても実行） | 依存の導入 |
| `lint` / `typecheck` | static | ruff、eslint、mypy、tsc、秘密情報スキャン |
| `test` / `build` | unit | pytest、vitest、ビルド |
| `api` | api | HTTP API・モジュール境界の契約テスト |
| `e2e` | e2e | Playwright |

- `stage` を書けば kind と別に指定できます（例: `kind: test` で `stage: api`）。値は `static` / `unit` / `api` / `e2e` のいずれかです。
- 並びは「ステージ順 → 同じステージ内は kind 順」で固定します。stage を書かない従来の設定は、これまでと同じ順序になります。`order: config` のときは従来どおり設定順です。
- `fail_fast: true`（または `--fail-fast`）では、許可されていない失敗が出たステージより後のステージを「前のステージ static が失敗したためスキップしました（fail_fast）」の理由付きで `skipped` にします。同じステージの残りのジョブは実行し、失敗をまとめて確認できます。既定は従来どおり全ジョブを実行します。
- スキップする段階は `skip: true` と `skip_reason: 理由` を書きます。理由は `result.json`、`summary.md`、ログに残ります（`skip_reason` だけを書くと設定エラー）。
- `result.json` の `stages` と `summary.md` の「ステージ別」表に、ステージごとの結果・件数・スキップ理由を記録します。`run-all` と `watch` の集計にもリポジトリ×ステージの表と `stage_counts` を出力します。

```yaml
setup: uv sync --locked --dev
fail_fast: true
jobs:
  lint:
    kind: lint
    run: ["uv run --locked ruff check .", "uv run --locked ruff format --check ."]
  typecheck:
    kind: typecheck
    run: uv run --locked mypy
  secrets:
    kind: lint
    run: uv run --locked python scripts/scan_secrets.py
  unit:
    kind: test
    run: uv run --locked pytest tests/unit --cov --cov-fail-under=80
  api:
    kind: api
    run: uv run --locked pytest tests/api
  e2e:
    kind: e2e
    run: npx playwright test --grep @smoke
    skip: true
    skip_reason: UI がないため（docs/TESTING.md のスキップ記録を参照）
include_auto: false
```

## 設定ファイル

リポジトリ直下の `.local-ci.yml`、またはローカル専用の `$LOCAL_CI_HOME/repos/<repo名>.yml` に設定します。`run` はコマンド文字列または文字列の配列で、シェル演算子を使わず引数として実行します。`workdir` は worktree 内の相対パスです。`env` の値は `${ENV_VAR}` 形式のみ許可します。秘密値はファイルに直書きしないでください。

```yaml
setup:
  - uv sync --all-extras --dev
jobs:
  lint:
    kind: lint
    run: ["uv run ruff check .", "uv run ruff format --check ."]
    timeout: 1800
  test:
    kind: test
    run: uv run pytest
    workdir: .
    env:
      DATABASE_URL: ${TEST_DATABASE_URL}
  browser:
    kind: e2e
    run: npx playwright test
    needs_services: true
    skip: true
    allow_failure: true
include_auto: false
```

`kind` は `setup` / `lint` / `typecheck` / `test` / `build` / `api` / `e2e`。ステージ順・kind 順に安定ソートし、モノレポでも全 setup を先に実行します。設定に書いた順を維持する場合だけ `order: config` を指定します。`timeout` の既定は 1800 秒です。時間を超えたジョブは、出力を閉じていても、プロセスグループごと SIGTERM、最大 1 秒後に SIGKILL で停止し、`timeout` にします。`setup` は選択されたジョブに共通の前処理です。`needs_services: true` のジョブは外部サービスが必要なため `skipped` にします。サービスをフックで起動して実行する場合はこの値を外します。`skip: true` は明示的なスキップです。`allow_failure: true` の失敗は `failed (allowed)` と表示し、全体の失敗には含めません。`include_auto: true` は名前が重複しない自動検出ジョブを追加します。さらに [examples](examples) を参照してください。

### サービスの起動と停止

`before` はジョブの前に実行します。失敗した場合、以降のジョブをスキップし、全体を failure にします。`after` は成功・失敗・中断（Ctrl-C、SIGTERM、SIGHUP）のいずれでも実行し、その結果は全体ステータスに影響しません。`after` の実行中に届いた SIGTERM / SIGHUP は `after` を終えてから扱い、Ctrl-C は `after` を打ち切って後始末へ進みます。各要素に `name`、`run`、`workdir`、`env`、`timeout` を指定できます。`run` の `{repo}`、`{sha}`、`{short_sha}`、`{worktree}` は実行時に展開します。フックの結果とログも保存します。

```yaml
before:
  - name: postgres-start
    run: docker compose -p local-ci-{repo} up -d postgres --wait
    timeout: 120
after:
  - name: postgres-stop
    run: docker compose -p local-ci-{repo} down
jobs:
  browser:
    kind: e2e
    workdir: frontend
    run: npx playwright test
```

Playwright の e2e ジョブには `CI=1` と `PLAYWRIGHT_FORCE_TTY=0` を付与します。失敗ログに `config.webServer` がある場合、依存サービスを `before` で起動するヒントを summary に表示します。

### 自動検出

| ファイル | ジョブ |
|---|---|
| `package.json` | ロックファイルに応じた npm / pnpm / yarn install、存在する lint / typecheck / test / build / e2e scripts、`test:api` があれば api ステージ（`test:unit` と `test:api` が両方あれば unit は `test:unit`） |
| `tsconfig.json` | typecheck script がなければ `npx tsc --noEmit` |
| `@playwright/test` または `playwright.config.*` | e2e script がなければ `npx playwright test` |
| `pyproject.toml` | `uv.lock` があれば `uv sync --all-extras --dev`、ruff があれば check と format、mypy / pyright があれば型検査、pytest（`tests/api/` があれば unit は `pytest --ignore=tests/api`、api ステージは `pytest tests/api`） |
| `Cargo.toml` | `cargo fmt --check`、`cargo clippy`、`cargo test` |
| `CMakeLists.txt` | cmake configure / build、ctest |
| `pom.xml` / `mvnw` | Maven test |
| `go.mod` | `go vet ./...`、`go test ./...` |

リポジトリ直下（または e2e のディレクトリ）に `compose.yaml` / `docker-compose.yml` などがある場合、自動検出した e2e は DB 等の外部サービスが必要とみなして理由付きで `skipped` にします。`before` フックでサービスを起動する設定を書けば実行できます（例: [examples/testcase-manager.local-ci.yml](examples/testcase-manager.local-ci.yml)）。明示設定した e2e はこの判定の対象外です。自動検出のジョブにも上表の既定 stage を付けます。

ルートに上記ファイルがなければ直下 1 階層のディレクトリを検出し、`frontend:lint` のように命名します。PATH にないツールのジョブは理由をログに書いて `skipped` とします。ログ名では `:` や `/` を `__` に置換し、結果中のジョブ名は維持します。Node 依存は各 worktree 内へ新規導入し、パッケージマネージャーのキャッシュを利用します。

Playwright の Chromium は自動導入しません。未導入なら、対象プロジェクトで `npx playwright install chromium` を実行するか、設定の `setup` に明記してください。

## 修正の前後比較（compare）

標準の適用や修正で「壊れたのか、もともと失敗していたのか」を判定するときは、2つのコミットを同じ設定で実行して比べます。

```bash
local-ci compare . --base origin/main --head HEAD
local-ci compare . --base <修正前のSHA> --stage static,unit --output compare.json
```

- 設定は1つに固定して両方に当てます。優先順は `--config` → head の `.local-ci.yml` → `LOCAL_CI_HOME/repos/<name>.yml`。どれも無いときだけ各コミットの自動検出になり、設定の出所が違えば警告します。
- 最初に base と head の両方をコミットの SHA に確定します（ローカルになければ取得します）。どちらかが不正なら、ジョブを 1 つも実行せずに終了コード 1 です。
- fail_fast は常に無効にして全段階を実行します（前段の失敗で後段の回帰が隠れないように）。
- ジョブ名で突き合わせ、ジョブ・段階ごとに「回帰」「head だけにあるジョブの失敗」「もともと失敗」「修正」を表示します。回帰（head だけのジョブの失敗を含む）があると終了コード 1 です。

## 結果と GitHub 報告

ログ、`result.json`、`summary.md` は `~/.local-ci/runs/<repo>/<日時>-<sha7>/` に保存します。`local-ci logs <repo>` は最新の summary を表示します。`--report status` は `local-ci/<ジョブ名>` と `local-ci/overall` の commit status を `gh api` で送信します。`--report comment` は PR にサマリと失敗ログ末尾 40 行をコメントし、同じマーカーのコメントがあれば編集します。既定は `--report none` です。`--dry-run-report` は送信内容を表示します。gh の失敗と 30 秒を超えた応答待ちは、理由（マスク済み）を警告に表示し、ジョブ結果を変えません。

## 機械ゲート証跡（gate-report）

`local-ci gate-report` は、保存済みの実行記録（`$LOCAL_CI_HOME/runs/<repo>/<run_id>/result.json`）を読み取り専用で検査し、AI トークンを一切消費しない（0 トークン）決定的な構造化 JSON 証跡を出力します。`agent-hub` の Dark Factory `mechanical_gate` のような自動オーケストレーターが、端末出力をパースせずに合否を機械判定するために使います。

```sh
# 最新ランを検証して標準出力へ厳密 JSON を出力（--repo 省略時はカレントリポジトリから推定）
local-ci gate-report --repo my-app

# HEAD SHA・必須チェックを検証し、アトミックにファイルへ書き出す
local-ci gate-report \
  --repo my-app \
  --run latest \
  --expected-sha "$(git rev-parse HEAD)" \
  --require-check lint \
  --require-check test \
  --output .gate-evidence.json \
  --pretty
```

> `--require-clean` を併用する場合は、`result.json` に `"dirty": false` が記録されている必要があります（現在の `local-ci run` は `dirty` フィールドを書き出さないため、`dirty` 未記録の実行に対して `--require-clean` を指定すると fail-closed で `dirty_worktree_unknown` を返します）。

主なオプション:

- `--repo <name>`: 対象リポジトリ名またはパス（省略時はカレントディレクトリのリポジトリ名を使用）
- `--run <run_id|latest>`: 対象の実行 ID（既定: `latest`）
- `--expected-sha <sha>`: 記録されたコミット SHA との一致を要求（7〜40 桁の 16 進 SHA を大文字小文字無視で照合。不正形式または不一致なら `sha_mismatch`）
- `--require-clean`: 記録された `dirty` が `false` であることを要求（`true` なら `dirty_worktree`、未記録なら `dirty_worktree_unknown`）
- `--require-check <name>`: 必須チェック名（複数指定可。未存在またはスキップなら `missing_required_check:<name>`、失敗なら `check_failed:<name>`）
- `--output <path>`: `dir_fd` 固定・一時ファイル経由のアトミック書き出し先（親ディレクトリおよび出力先の生・壊れシンボリックリンクを `O_NOFOLLOW` で拒否。省略時は標準出力）
- `--pretty`: 整形 JSON（インデント 2）で出力

出力 JSON スキーマ（`schema_version: 1`、RFC 8259 厳密有限 JSON、キー昇順で決定的）:

```json
{
  "branch": "main",
  "checks": [
    {
      "duration_ms": 1230,
      "exit_code": 0,
      "log_path": "/path/to/.local-ci/runs/my-app/20261227-120000-abc1234/lint.log",
      "name": "lint",
      "status": "passed"
    }
  ],
  "dirty": false,
  "failure_reasons": [],
  "head_sha": "abc1234567890abcdef1234567890abcdef12345",
  "repo": "my-app",
  "run_id": "20261227-120000-abc1234",
  "schema_version": 1,
  "summary": {
    "failed": 0,
    "passed": 1,
    "skipped": 0,
    "total": 1
  },
  "timestamp_utc": "2026-12-27T03:00:00Z",
  "verdict": "PASS"
}
```

fail-closed 契約:

- 終了コード `0` は `verdict == "PASS"` のときのみ（メタデータが妥当、1 件以上のチェックが合格かつ失敗 0 件、`--expected-sha` 一致、`--require-clean` 充足、すべての `--require-check` が合格）。
- `verdict == "FAIL"` のときは終了コード `1` を返しつつ、オーケストレーターが `failure_reasons` をそのまま表示できるよう有効な JSON を出力します（主な理由: `sha_mismatch`、`dirty_worktree`、`dirty_worktree_unknown`、`check_failed:<name>`、`missing_required_check:<name>`、`no_checks_recorded`、`no_checks_passed`、`corrupt_run_metadata`、`missing_log:<name>`、`symlink_rejected`、`run_not_found`）。
- 読み取り対象のメタデータ・ログおよび `--output` のシンボリックリンクは `O_NOFOLLOW` で拒否し、未処理トレースバックを出さずに fail-closed で終了します。

## 集計の出力（ファイル / Discord）

`run-all` と `watch` は実行ごとに全リポジトリの結果を集計し、`$LOCAL_CI_HOME/summary/latest.md` と `latest.json` に保存して、Markdown 表を標準出力に表示します。`--output <path>` で任意の場所にも書き出します（拡張子 `.json` なら JSON、それ以外は Markdown）。`run` でも `--output` / `--discord` を使えます。

```sh
local-ci run-all --root ~/Projects --output ~/ci-summary.md
export LOCAL_CI_DISCORD_WEBHOOK_URL='https://discord.com/api/webhooks/...'
local-ci run-all --root ~/Projects --discord
```

`--discord` は環境変数 `LOCAL_CI_DISCORD_WEBHOOK_URL`（グローバル設定の `discord_webhook_env` で変数名を変更可）の Discord Webhook へ、リポジトリごとの結果と失敗ジョブ名を 2000 文字以内で送信します。URL は `https://discord.com/api/webhooks/` 形式のみ受け付け、メンションは無効化します。URL はファイルにもログにも保存せず、`WEBHOOK` を含む環境変数はジョブへ渡しません（必要なら `pass_env`）。未設定や送信失敗は警告のみで、終了コードは CI 結果で決まります。有料 API は使いません。グローバル設定では `output: ~/ci-summary.md`、`discord: true` も指定できます。

## 複数リポジトリと監視

```sh
local-ci run-all --root ~/Projects --include 'app-*' --exclude 'app-old' --jobs 2
local-ci watch --once --root ~/Projects --branches main --report status
```

`run-all` は root 直下の `.git` **ディレクトリ**を持つメインチェックアウトを対象とし、`.git` ファイルの worktree は除外します。`watch` は `gh pr list` の PR head SHA と指定ブランチの新コミットを `~/.local-ci/state.json`（権限 0600）で記録します。未実行の組だけ実行します。実行対象のジョブがないコミットも記録し、報告は 1 回だけです（外部設定を後から足した場合は、`run` で手動実行するか新しいコミットを待ってください）。取得の失敗や設定の誤りでは記録せず、次の周期で再試行します。

`state.json` が壊れていれば `state.json.corrupt-<日時>` に退避し、読める項目だけを引き継いで続行します。失われた PR とブランチは 1 回ずつ再実行し、commit status も再送します。同じ `LOCAL_CI_HOME` で複数の `watch` を同時に動かすと、後から書いた側の記録が残り、失われた項目は再実行されます。継続監視時の間隔は `--interval` 秒（既定 900）。グローバル設定 `~/.local-ci/config.yml` の例:

```yaml
root: ~/Projects
include: ["app-*"]
exclude: ["app-old"]
jobs: 2
report: status
watch_repos: ["~/Projects/app-api"]
branches: [main]
```

## 定期実行

```sh
local-ci launchd install --interval 900 --command 'watch --once'
local-ci launchd install --print
local-ci launchd uninstall
local-ci cron print
```

`launchd install` は `~/Library/LaunchAgents/io.github.y-kanekoo.local-ci.plist` の生成だけを行い、PATH を明示します。表示された `launchctl bootstrap gui/$(id -u) <plist>` をユーザーが手で実行して有効化してください。2層運用では `watch --once`（900 秒間隔）の launchd が重い層の標準ランナーであり、有効化まで含めて標準セットアップとする（[docs/ci-two-tier.md](docs/ci-two-tier.md)）。停止は表示された `launchctl bootout ...` です。`uninstall` は bootout 手順を表示してから plist を削除します。`cron print` は crontab 行を表示するだけです。

## 秘密情報と制限

次の値を、ログ・結果・集計・`compare` の出力・画面表示・GitHub / Discord への送信の前にマスクします。

- 秘密を示す名前の環境変数の値（6 文字以上）。複数行の値は、行ごと（前後の空白を除いて 6 文字以上）にもマスクします
- 既知の形式のトークン、秘密鍵（PGP 形式を含む）、URL の `user:password@` と `token@`、`Authorization` ヘッダーの Bearer / Basic / token

JSON（`result.json`、`plan --json`、集計と `compare` の JSON）は値ごとにマスクするため、構造は壊れません。`status`・`kind`・`stage`・`phase`・`sha` と `compare` の判定はプログラムが決めた値なので、環境変数の値と一致してもそのまま残します。

マスクには次の制限があります。6 文字未満の値や行は対象外です。ログに JSON として出力され、`"` や `\` がエスケープされた秘密は一致しません。`END` のない秘密鍵は、同じコマンドの残りのログをすべて隠します。未知の形式の秘密も検出できないため、CI 設定と実行コマンドに秘密値を直書きしないでください。

ジョブには `GH_TOKEN` と `GITHUB_TOKEN` を既定で渡しません。必要な場合だけジョブの `pass_env` に明示します。親プロセスの Python 仮想環境・Conda・uv 環境変数と npm の `npm_config_*` / `npm_lifecycle_*` / `npm_package_*` を子プロセスから除外し、親の `VIRTUAL_ENV/bin` も PATH から外します。

ジョブはローカルの権限で動くため、信頼できるリポジトリと設定だけ実行してください。コマンドはシェル経由で起動せず、基本的な破壊的コマンドを拒否しますが、任意のプログラム内部の副作用までは制限しません。外部サービス、ブラウザ、言語ツールは自動インストールしません。対象の ref がローカルになければ `git fetch origin` を試みるため、その場合だけネットワークが必要です。取得する ref と `watch` の `branches` には、`-` で始まる値と `main:refs/heads/x` のような refspec を指定できません（git のオプションとして動いたり、手元のブランチを書き換えたりするのを防ぐため）。
