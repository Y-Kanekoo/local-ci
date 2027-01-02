# local-ci 作業規約

- Python 3.11+、src レイアウト `src/local_ci/`。依存関係は `pyproject.toml` と `uv.lock` で管理する。
- 変更後は `uv run ruff check .`、`uv run ruff format --check .`、`uv run pytest -q` を実行する。
- ユーザーの作業ツリーに対して stash / checkout / reset / clean を実行しない。実行には必ず自分で作成した専用 worktree を使い、それだけを削除する。
- ログ、結果、集計、`compare` の出力、画面表示、GitHub 報告の内容は保存・表示・送信前にマスクする。JSON は `Redactor.redact_data()` で値ごとにマスクしてから文字列にし、マスクしないキーはプログラムが決めた値だけが入るもの（`RESULT_KEYS`）に限る。`GH_TOKEN` と `GITHUB_TOKEN` は明示許可なしでジョブに渡さない。
- 外部から受け取った ref は `process.validate_ref()`（fetch する場合は `validate_fetch_ref()`）で検証し、git には `--` または `--end-of-options` の後ろで渡す。両方を必ず行う。
- git と gh は必ず `process.git()` / `process.gh()` で起動する（環境の隔離、期限、stderr のマスクを 1 か所で行うため）。失敗を捕まえるときは、期限切れも含む `subprocess.SubprocessError` を使う。
- 後始末（結果の保存、worktree の削除、子プロセスの停止）は `process.run_shielded()` の中で行い、2 回実行しても安全に作る。worktree の削除は `_remove_worktree()` だけで行い、失敗は警告にする。`git worktree prune` は使わない。
- `state.json` と実行結果は `process.atomic_write_text()` で書く。`watch` が記録するのは `run()` が結果を返したときと `NoJobsError` のときだけとし、再試行で直る失敗は記録しない。
- テストはネットワークを使わず、一時ディレクトリで git リポジトリを作る。
- `plan` と `run` は指定 ref の専用 worktree で設定を読み、リポジトリの `.local-ci.yml`、`$LOCAL_CI_HOME/repos/<repo名>.yml`、自動検出の順に選ぶ。
- ジョブは stage（setup → static → unit → api → e2e）順、同じ stage 内は kind（setup → lint → typecheck → test → build → api → e2e）順に安定ソートする。stage 省略時は kind から決め、従来の順序を変えない。`order: config` のときのみ設定順を維持する。
- `fail_fast: true` / `--fail-fast` は失敗した stage より後の stage を理由付きでスキップする（既定は全ジョブ実行）。`skip_reason` は `skip: true` と組で使い、結果とsummaryに残す。
- `before` の失敗は以降のジョブをスキップして全体を failure にし、`after` は成功・失敗・中断時（Ctrl-C、SIGTERM、SIGHUP）に実行する。フックのログと結果もマスクして保存する。
- 子プロセスから対象リポジトリを変える git 変数（`GIT_ISOLATION_ENV_VARS`）、親の仮想環境・Conda・uv 変数と npm メタデータ変数を除去し、親の `VIRTUAL_ENV/bin` を PATH から除く。Playwright e2e には `CI=1` と `PLAYWRIGHT_FORCE_TTY=0` を渡す。
- 集計は `notify.py` が担当し、ファイル出力と Discord Webhook 送信（標準ライブラリの urllib のみ）を行う。Webhook URL は環境変数からのみ読み、保存・ログ出力しない。テストでは送信関数を差し替え、ネットワークを使わない。
- `compose.yaml` 等があるリポジトリの自動検出 e2e は `needs_services` として理由付きでスキップする。
