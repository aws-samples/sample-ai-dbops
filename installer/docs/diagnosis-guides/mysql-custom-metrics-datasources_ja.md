# MySQL カスタムメトリクス データソース 総合ガイド (第3層)

> **作成日**: 2026-09-08
> **目的**: 第3層（カスタムメトリクス）が **Performance Schema だけではなく**、複数の MySQL 内部ソースからデータを抽出することを明確にし、各ソースが何を提供するのかを整理する
> **検証**: MySQL 8.0 公式マニュアル + mysqld_exporter ソースコードのクロス検証（付録の出典を参照）

---

## 0. 核心 — 第3層は単一ソースではない

第3層のカスタムメトリクスはしばしば「Performance Schema ベース」と誤解されるが、実際には **5 つ以上の異なる内部ソース**から抽出している。各ソースが保持する情報は異なり、特定の情報はただ 1 つのソースにのみ存在する。

| # | データソース | 代表的な抽出情報 | 他のソースで代替可能？ |
|---|-------------|----------------|:----------------------:|
| 1 | **performance_schema** | Wait Event 累積統計、Statement digest、ロックのブロッキングチェーン | ❌ 固有 |
| 2 | **information_schema** | InnoDB メトリクス（HLL/log_waits/AHI）、アクティブトランザクション、テーブル/インデックスのメタデータ | ❌ 固有 |
| 3 | **SHOW ENGINE INNODB STATUS** | セマフォ待機の詳細、直近のデッドロック全文、バッファプール内部状態 | ❌ 固有（一部のみ info_schema と重複） |
| 4 | **sys スキーマ** | 未使用インデックス、人が読みやすい要約ビュー | ⚠️ information_schema/performance_schema の上位ビュー |
| 5 | **SHOW GLOBAL STATUS** | グローバル状態カウンタ | ✅ 第2層の exporter が基本的に収集 |

> つまり、「カスタムメトリクス = Performance Schema」というのは不正確である。Performance Schema は 5 つのソースのうちの 1 つに過ぎない。

---

## 1. performance_schema

### 提供する固有情報

| 対象テーブル | 抽出情報 | 有効化が必要？ |
|-------------|-----------|:------------:|
| `events_statements_summary_by_digest` | Top SQL digest 統計（examine_ratio、no_index_used、tmp_disk_tables など） | ✅ 既定 ON（statements_digest） |
| `data_lock_waits` + `data_locks` | **ロックのブロッキングチェーン**（加害者↔被害者の関係） | ✅ 有効化不要（SELECT 権限のみ） |
| `events_waits_summary_global_by_event_name` | Wait Event の**累積時間統計** | ⚠️ events_waits consumer の有効化が必要（既定 OFF） |
| `events_stages_summary_global_by_event_name` | 実行ステージ別の時間分解 | ⚠️ events_stages consumer の有効化が必要（既定 OFF） |
| `memory_summary_global_by_event_name` | メモリ使用の主体 | ⚠️ memory instrument の有効化が必要 |
| `threads` | セッション別のリアルタイム状態 | ✅ 既定 ON |

### 核心ポイント

- **ロックのブロッキングチェーン（`data_lock_waits`）は performance_schema の最も固有な価値である** — CloudWatch/exporter のいずれにも関係情報は存在しない。有効化不要。
- Wait/Stage の累積統計は consumer の有効化が必要（既定 OFF）→ [Performance Schema 詳細有効化ガイド]を参照。

---

## 2. information_schema

### 提供する固有情報

| 対象 | 抽出情報 | 備考 |
|------|-----------|------|
| `information_schema.innodb_metrics` | **HLL**（`trx_rseg_history_len`）、**log_waits**、**AHI カウンタ**（adaptive_hash_searches） | 第2層 exporter は既定で未収集（innodb_metrics collector 非有効） |
| `information_schema.innodb_trx` | アクティブトランザクションの詳細（trx_id、開始時刻、クエリ、rows_modified） | HLL/ロック原因の TX 特定に必須 |
| `information_schema.tables` | テーブル別の data_length、index_length、data_free（断片化） | Bloat 推定 |
| `information_schema.processlist` | セッション一覧（コネクション状態） | 第2層 processlist collector 非有効 |
| `information_schema.innodb_buffer_page` | バッファプールのページ分布 | ⚠️ 高負荷 — deep tier のみ |

### 核心ポイント

- **HLL・log_waits・AHI は `information_schema.innodb_metrics` から抽出**する。performance_schema ではない。
  - ⚠️ `innodb_metrics` の一部カウンタは `innodb_monitor_enable` 設定で有効化しないと値が更新されない（例: adaptive_hash 系列）。HLL（`trx_rseg_history_len`）は既定で提供。
- **アクティブトランザクション（`innodb_trx`）はロック/HLL 原因トランザクションの thread_id・クエリ特定に必須** — CloudWatch が HLL 数値を示しても、KILL 対象の確定にはこのソースが必要。

---

## 3. SHOW ENGINE INNODB STATUS

### 提供する固有情報（他のソースで代替不可）

| セクション | 抽出情報 |
|------|-----------|
| **SEMAPHORES** | mutex/rwlock 待機の詳細、セマフォ競合（spin rounds、OS waits） |
| **LATEST DETECTED DEADLOCK** | 直近のデッドロック**全文**（両トランザクションの SQL、ロック情報） |
| **LATEST FOREIGN KEY ERROR** | 直近の FK エラー詳細 |
| **BUFFER POOL AND MEMORY** | バッファプールの hit rate、read-ahead、ページ状態（一部は info_schema にも） |
| **TRANSACTIONS** | アクティブトランザクションの要約（info_schema.innodb_trx と重複） |
| **LOG** | LSN、checkpoint、flush 状態 |

### 核心ポイント

- **SEMAPHORES セクションと直近のデッドロック全文はこのソースにのみ存在する**。
  - `Deadlocks`（CloudWatch）はデッドロックの**回数**のみ、カスタムの `data_lock_waits` は**現在**のブロッキングのみを見る。**過去のデッドロックの詳細な原因（SQL を含む）**は `SHOW ENGINE INNODB STATUS` の LATEST DETECTED DEADLOCK のみが提供する。
- ⚠️ パース必要: このコマンドは**テキストブロック**を返すため、exporter の `collect.engine_innodb_status` collector（既定で非有効）またはカスタムパーサで処理する。
- ⚠️ 直近のデッドロックは**最新の 1 件のみ**保持（累積ではない）。

---

## 4. sys スキーマ

### 提供する情報（performance_schema/information_schema の上位ビュー）

| ビュー | 抽出情報 |
|-----|-----------|
| `sys.schema_unused_indexes` | 未使用インデックス |
| `sys.schema_redundant_indexes` | 重複インデックス |
| `sys.schema_table_statistics` | テーブル別 I/O 要約 |
| `sys.statements_with_full_table_scans` | フルスキャンクエリ |
| `sys.innodb_lock_waits` | ロック待機の要約（data_lock_waits の読みやすいビュー） |
| `sys.memory_global_by_current_bytes` | メモリ使用の要約 |

### 核心ポイント

- sys スキーマは **新しいデータソースではなく**、performance_schema/information_schema を人が読みやすく加工したビューである。
- ただし、`sys.schema_unused_indexes` などはカスタムクエリを大きく単純化するため実用的。
- ⚠️ 一部の sys ビューは下位の performance_schema consumer が有効化されていないとデータが空になる。

---

## 5. SHOW GLOBAL STATUS (参考 — 主に第2層)

- `Innodb_row_lock_*`、`Threads_*`、`Handler_*`、`Created_tmp_disk_tables`、`Slow_queries` などのグローバルカウンタ。
- **第2層の mysqld_exporter が `collect.global_status` で基本的に収集**するため、第3層で重複収集する必要はない。
- カスタムでは global_status にない細かい値（例: innodb_metrics の詳細カウンタ）のみを補完する。

---

## 6. 障害別データソース マッピング

各障害の診断にどのソースが使われるか:

| 障害 | 第1層 (CW DB Insights) | 第3層ソース |
|------|------------------------|-----------|
| ロックのブロッキングチェーン | RowLockTime/Deadlocks/BlockedTransactions | **performance_schema.data_lock_waits** + information_schema.innodb_trx |
| 過去のデッドロック詳細 | Deadlocks（回数のみ） | **SHOW ENGINE INNODB STATUS**（LATEST DEADLOCK） |
| HLL / Purge | RollbackSegmentHistoryListLength など | **information_schema.innodb_metrics** + innodb_trx（原因 TX） |
| Top SQL 精密 | Top SQL（要約） | **performance_schema.events_statements_summary_by_digest** |
| セマフォ/mutex 競合 | DB Load Wait Event | **SHOW ENGINE INNODB STATUS**（SEMAPHORES） + perf_schema events_waits |
| 未使用/重複インデックス | — | **sys.schema_unused_indexes / schema_redundant_indexes** |
| テーブル Bloat | — | **information_schema.tables**（data_free） |
| Wait Event 累積統計 | DB Load（リアルタイムセッション） | **performance_schema.events_waits_summary_***（consumer 有効化が必要） |

---

## 7. 要約

- 第3層のカスタムメトリクスは **5 つのソース**から抽出される: performance_schema、information_schema、SHOW ENGINE INNODB STATUS、sys スキーマ、（補助）SHOW GLOBAL STATUS。
- ソース別の固有価値:
  - **performance_schema**: ロックのブロッキングチェーン（data_lock_waits）、Top SQL digest、Wait/Stage 統計
  - **information_schema**: HLL・log_waits・AHI（innodb_metrics）、アクティブトランザクション（innodb_trx）、テーブル Bloat
  - **SHOW ENGINE INNODB STATUS**: セマフォ競合、過去のデッドロック全文（他のソースでは不可）
  - **sys**: 未使用インデックスなどの加工ビュー
- 「カスタムメトリクス = Performance Schema」は不正確。Performance Schema は 5 つのうちの 1 つであり、HLL・Bloat・デッドロック全文・セマフォ競合などは **他のソース**から得られる。

---

## 付録. 出典

| 事実 | 出典 |
|------|------|
| performance_schema テーブル/既定値 | dev.mysql.com/doc/refman/8.0/en/performance-schema.html |
| data_lock_waits 有効化不要 | dev.mysql.com/doc/refman/8.0/en/performance-schema-data-lock-waits-table.html |
| information_schema.innodb_metrics | dev.mysql.com/doc/refman/8.0/en/information-schema-innodb-metrics-table.html |
| information_schema.innodb_trx | dev.mysql.com/doc/refman/8.0/en/information-schema-innodb-trx-table.html |
| SHOW ENGINE INNODB STATUS | dev.mysql.com/doc/refman/8.0/en/show-engine.html |
| sys スキーマ | dev.mysql.com/doc/refman/8.0/en/sys-schema.html |
| mysqld_exporter 既定 collector | github.com/prometheus/mysqld_exporter (scrapers map) |
