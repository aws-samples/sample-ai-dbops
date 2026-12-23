# Aurora MySQL 障害診断ガイド — CloudWatch Database Insights + Exporter + カスタムメトリクス

> **作成日**: 2026-09-08
> **対象**: AI DBOps Platform (WORKSHOP + PRODUCTION)
> **検証**: すべてのメトリクスの事実関係は、AWS 公式ドキュメントおよび mysqld_exporter のソースコード、MySQL 8.0 公式マニュアルとクロスチェック済み（付録 C の出典を参照）
> **注意**: 本ドキュメントは、以前のバージョンの事実誤認（例: 「HLL は CloudWatch に存在しない」）を公式ドキュメントに基づいて全面的に修正した再作成版である。

---

## 用語定義 — CloudWatch Database Insights

Amazon Aurora のモニタリング機能（CloudWatch 基本メトリクス + Performance Insights + Enhanced Monitoring）は、**CloudWatch Database Insights** という単一の機能に統合された。本ドキュメントではこの統合名称を使用し、詳細なデータソースを区別する必要がある場合にのみ、以下の下位概念に言及する:

- **CloudWatch メトリクス**（`AWS/RDS` ネームスペース）: インスタンス／クラスター／DB アクティビティメトリクス（例: `CPUUtilization`、`RollbackSegmentHistoryListLength`）
- **DB Load / 待機イベント / Top SQL**: セッションアクティビティ分析（AAS 基準、旧 Performance Insights）
- **ホストメトリクス**（旧 Enhanced Monitoring）: OS レベルの `os.cpuUtilization.*`、`os.memory.*` など

> 参考: https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html

---

## 階層構造の概要

| 階層 | 収集手段 | DB 接続 | 強み |
|------|-----------|:-------:|------|
| **第1層** | CloudWatch Database Insights | ❌ なし | DB Load(AAS)、待機イベント、Top SQL、DB アクティビティメトリクス（Lock/HLL/Purge を含む）、ホストメトリクス |
| **第2層** | Prometheus mysqld_exporter | ⭕ readonly | エンジン状態カウンター（デフォルト 6 個の collector） |
| **第3層** | カスタムメトリクス (ConfigMap) | ⭕ readonly | 第1層・第2層が構造的に見られない特定の深層情報 |

### 第2層(mysqld_exporter) デフォルト収集範囲 — 正確な事実

mysqld_exporter は **デフォルトでは 6 個の collector のみ** を有効化する（ソースコードの `scrapers` map 基準）:

| デフォルト有効（6 個） | 収集元 |
|-----------------|--------|
| `collect.global_status` | `SHOW GLOBAL STATUS` |
| `collect.global_variables` | `SHOW GLOBAL VARIABLES` |
| `collect.slave_status` | `SHOW SLAVE STATUS` |
| `collect.info_schema.innodb_cmp` | `information_schema.innodb_cmp` |
| `collect.info_schema.innodb_cmpmem` | `information_schema.innodb_cmpmem` |
| `collect.info_schema.query_response_time` | クエリ応答時間分布 |

**⚠️ デフォルト無効（別途設定が必要）**: `collect.info_schema.innodb_metrics`（→ HLL・log_waits・AHI）、`collect.perf_schema.eventswaits`、`collect.perf_schema.eventsstatements`（→ Top SQL digest）、`collect.info_schema.processlist`、`collect.info_schema.tables` など。

→ すなわち、**第2層はデフォルト状態で `Innodb_row_lock_*`（global_status に含まれる）は提供するが、HLL/Top SQL digest などは collector を追加で有効化する必要がある**。

---

### 第3層(カスタムメトリクス) データソース — Performance Schema だけではない

第3層のカスタムメトリクスは、**単一のソースではなく、5 つの異なる MySQL 内部ソース**から抽出する。特定の情報はただ 1 つのソースにのみ存在する。

| データソース | 代表的な抽出情報 |
|-------------|----------------|
| **performance_schema** | Lock ブロッキングチェーン(`data_lock_waits`)、Top SQL digest、Wait/Stage 累積統計 |
| **information_schema** | HLL・log_waits・AHI(`innodb_metrics`)、アクティブトランザクション(`innodb_trx`)、テーブル Bloat(`tables`) |
| **SHOW ENGINE INNODB STATUS** | セマフォ競合、**過去のデッドロック全文**（LATEST DETECTED DEADLOCK） — 他のソースでは代替不可 |
| **sys スキーマ** | 未使用／重複インデックス(`schema_unused_indexes`) などの加工ビュー |
| **SHOW GLOBAL STATUS** | グローバルカウンター — 主に第2層 exporter が担当、第3層は補完のみ |

> ⚠️ よくある誤解: 「カスタムメトリクス = Performance Schema」は不正確である。HLL・Bloat は information_schema、過去のデッドロック全文・セマフォ競合は SHOW ENGINE INNODB STATUS から取得される。詳細は [MySQL カスタムメトリクス データソース総合ガイド] を参照。

---

# Part 1. 各障害の階層別検知方法

各障害を **第1層で何が分かるか（事実ベース）→ 第2層による補完 → 正確な分析方法** の順に整理する。

---

## 1-1. CPU 急騰 (CPU Saturation)

### 第1層 (CloudWatch Database Insights)

✅ 以下を **すべて直接提供** する:
- `CPUUtilization` (%) — インスタンス CPU 使用率
- DB Load(AAS) — 待機イベントタイプのうち **CPU** の比重で CPU ボトルネックを確認（AAS > vCPU 数のとき飽和）
- ホストメトリクス: `os.cpuUtilization.{user,system,wait,idle,nice,steal}`（1 秒間隔、旧 Enhanced Monitoring）
- Top SQL — CPU を多く消費するクエリのランキング

### 第2層 (Exporter) による補完

- `mysql_global_status_threads_running` — 実行中スレッド数
- `mysql_global_status_queries` (rate) — 処理量の推移

### 分析方法

- AAS > vCPU + Wait=CPU が支配的 → CPU ボトルネック確定。Top SQL で原因クエリを特定。
- `threads_running`↑ + queries rate 正常 → 非効率なクエリが CPU を消費。queries rate も↑ → トラフィック増加。

**階層まとめ**: CPU 障害は **第1層のみで検知・原因クエリの特定まで十分**である。第2層は補助指標。

---

## 1-2. ストレージ I/O ボトルネック

### 第1層

✅ 直接提供:
- `ReadIOPS` / `WriteIOPS`、`ReadLatency` / `WriteLatency`、`DiskQueueDepth`
- `BufferCacheHitRatio` (%) — バッファキャッシュヒット率（CloudWatch メトリクス）
- DB Load 待機イベント: `io/table/sql/handler`、`io/aurora_redo_log_flush` など I/O 待機の詳細
- ホストメトリクス: `os.diskIO.auroraStorage.*`

### 第2層による補完

- `mysql_global_status_innodb_buffer_pool_reads` (rate) — ディスク直接読み取り
- `mysql_global_status_innodb_data_reads/writes` (rate)

### 分析方法

- `BufferCacheHitRatio` 急落 + `ReadIOPS`↑ + Wait=io/* → バッファプール不足、またはコールドデータの大量アクセス
- Aurora は `BufferCacheHitRatio` を CloudWatch で直接提供するため、第2層で手動計算する必要はない。

**階層まとめ**: **第1層のみで十分**。（Aurora はバッファヒット率まで CloudWatch が提供）

---

## 1-3. コネクション高騰

### 第1層

✅ 直接提供:
- `DatabaseConnections` — クライアント接続数
- `ConnectionAttempts` — 接続試行数
- `AbortedClients` — 異常終了した接続数
- `AuroraSlowConnectionHandleCount`、`AuroraSlowHandshakeCount` (v3) — 遅いハンドシェイク

### 第2層による補完

- `mysql_global_status_threads_connected` vs `threads_running` — アイドルコネクションが多数かどうかを判別

### 分析方法

- `DatabaseConnections` → max_connections に接近 → コネクションリーク／トラフィック急増
- 第2層の `threads_connected` が高いのに `threads_running` が低い → アイドルコネクションのリーク（アプリケーションプールの問題） — この区別は第2層のほうが明確

**階層まとめ**: 第1層で検知、第2層で「アイドル vs アクティブ」の区別を補強。

---

## 1-4. Lock 競合 / ブロッキング

### 第1層 (事実の修正)

✅ **第1層は Lock 競合をかなり直接観測する**（以前のバージョンの「検知のみ可能」という記述は不正確）:
- `RowLockTime` (CloudWatch) — 行ロック獲得待機に費やされた平均時間
- `Deadlocks` (CloudWatch) — 秒あたりデッドロック数
- `BlockedTransactions` (CloudWatch) — 秒あたりブロックされたトランザクション数
- DB Load 待機イベント: `synch/cond/innodb/row_lock_wait`、`lock/table/sql/handler` など — ロック待機の詳細分類
- PI カウンター: `db.Locks.Innodb_row_lock_time`（ネイティブ）、`db.Locks.innodb_row_lock_waits`、`db.Locks.innodb_deadlocks`、`db.Locks.innodb_lock_timeouts`（非ネイティブ）

### 第2層による補完

- `mysql_global_status_innodb_row_lock_current_waits` — 現在のロック待機数（デフォルト提供）
- `mysql_global_status_innodb_row_lock_waits` (rate)、`innodb_row_lock_time_avg`

### 第1層・第2層の正確な限界線

❌ **「どのトランザクション／クエリが他のものをブロックしているか」(blocking edge) は第1層・第2層のどこにも存在しない。**

**根拠（公式ドキュメントで検証）**:
- CloudWatch/PI は **「セッション・インスタンス単位の集計・アクティビティ」** を提供する。`BlockedTransactions` は「ブロックされたトランザクションが秒あたり何個か」という **数値** であり、`RowLockTime` は **時間の合計** である。ここに「誰が誰をブロックしているか」の **関係(edge)** はデータモデルに存在しない。
- 第2層の `innodb_row_lock_current_waits` も **グローバルスカラーカウンター** であり、セッション／クエリ次元がない。
- 特にブロッキング主体が **idle-in-transaction**（現在クエリを実行していない）である場合、DB Load/Top SQL/BlockedTransactions のどこにもそのセッションはアクティビティとして現れない。

### 第3層(カスタム)への切り替え — これがカスタムの中核的価値

`performance_schema.data_lock_waits` + `information_schema.innodb_trx` の結合で **blocking 関係グラフ** を直接照会する。（公式確認: `data_lock_waits` は consumer/instrument 不要、`SELECT` 権限さえあれば即座に使用可能 — MySQL 8.0/Aurora MySQL 8.0）

```sql
SELECT
  waiting_trx.trx_id            AS waiting_trx,
  waiting_trx.trx_mysql_thread_id AS waiting_thread,
  LEFT(waiting_trx.trx_query, 150) AS waiting_query,
  blocking_trx.trx_id           AS blocking_trx,
  blocking_trx.trx_mysql_thread_id AS blocking_thread,
  LEFT(COALESCE(blocking_trx.trx_query, '(idle in transaction — no active query)'), 150) AS blocking_query,
  blocking_trx.trx_state,
  TIMESTAMPDIFF(SECOND, blocking_trx.trx_started, NOW()) AS blocking_age_sec
FROM performance_schema.data_lock_waits w
JOIN information_schema.innodb_trx waiting_trx
  ON w.requesting_engine_transaction_id = waiting_trx.trx_id
JOIN information_schema.innodb_trx blocking_trx
  ON w.blocking_engine_transaction_id = blocking_trx.trx_id;
```

### ディープダイブ比較

| 確認項目 | 第1層 (CW DB Insights) | 第2層 (Exporter デフォルト) | 第3層 (カスタム) |
|-----------|:----------------------:|:---------------------:|:--------------:|
| ロック競合の発生 | ✅ RowLockTime/Deadlocks/BlockedTransactions | ✅ innodb_row_lock_* | ✅ |
| デッドロック数 | ✅ Deadlocks | ✅ (global_status) | ✅ |
| ブロックされたトランザクション数 | ✅ BlockedTransactions | ⚠️ current_waits | ✅ |
| ロック待機 Wait Event 詳細 | ✅ row_lock_wait など | ❌ | ✅ |
| **加害者セッション・クエリの特定** | ❌ | ❌ | ✅ **data_lock_waits** |
| **加害者が idle-in-tx のとき** | ❌ アクティビティに現れない | ❌ | ✅ 明示 |
| KILL 対象の確定 | ❌ | ❌ | ✅ |

**階層まとめ**: Lock **競合の規模・頻度・デッドロックは第1層がすでに十分提供**する。カスタムの唯一固有の価値は **blocking edge（加害者の特定）** である。

---

## 1-5. レプリカ遅延 (Replica Lag)

### 第1層

✅ 直接提供:
- `AuroraReplicaLag` (ms)、`AuroraReplicaLagMaximum` / `Minimum`
- `AuroraBinlogReplicaLag`（秒、binlog レプリケーション時）

### 第2層による補完

- `mysql_slave_status_seconds_behind_master`（binlog レプリケーション時）

**階層まとめ**: **第1層のみで十分**。

---

## 1-6. メモリ不足 / OOM

### 第1層

✅ 直接提供:
- `FreeableMemory` — 利用可能メモリ
- ホストメトリクス: `os.memory.{free,cached,buffers}`、`os.swap.*`
- `AuroraMemoryHealthState` (v3.06.1+): 0=正常/5=中程度の圧迫/10=深刻 — **メモリ健全性状態を直接提供**
- `AuroraMemoryNumDeclinedSqlTotal`、`AuroraMemoryNumKillConnTotal`、`AuroraMemoryNumKillQueryTotal` (v3.06.1+) — OOM 回避アクティビティ
- `AuroraNumOomRecoveryTriggered/Successful`、`AuroraMillisecondsSpentInOomRecovery` (v3.08+)

### 第2層による補完

- `mysql_global_status_innodb_buffer_pool_pages_free`
- `mysql_global_status_created_tmp_disk_tables` (rate) — ディスク一時テーブル

**階層まとめ**: Aurora MySQL v3 は **メモリ健全性・OOM を第1層で非常に詳細に提供**する。ディスク一時テーブルの頻度は第2層が補強。

---

## 1-7. スロークエリ / 非効率クエリ

### 第1層

✅ 直接提供:
- Top SQL — DB Load 寄与度ランキング、calls/latency/rows
- `SelectThroughput`、`DMLThroughput`、`DDLThroughput`、各 `*Latency`
- slowquery ログ (CloudWatch Logs)

### 第2層による補完

- `mysql_global_status_slow_queries` (rate)
- `mysql_global_status_select_scan`、`select_full_join`、`handler_read_rnd_next` (rate) — フルスキャン／結合指標（global_status、デフォルト提供）

### 第1層の限界線 + カスタムによる補完

⚠️ Top SQL は「負荷 1 位のクエリ」は示すが、**examine_ratio（スキャン/返却比率）、no_index_used、tmp_disk_tables のような digest 詳細指標**は画面に存在しない。これらは `events_statements_summary_by_digest` にあり、**MySQL ではデフォルトで収集される**（statements_digest consumer ON）が、CloudWatch の Top SQL UI はこれらのカラムを表示せず、第2層 exporter もデフォルトでは未収集(`collect.perf_schema.eventsstatements` 無効)である。

```sql
-- カスタム(deep tier): digest 詳細の非効率指標
SELECT
  DIGEST AS sql_digest, SCHEMA_NAME,
  COUNT_STAR AS exec_count,
  SUM_TIMER_WAIT/1e12 AS total_sec,
  ROUND(SUM_ROWS_EXAMINED / NULLIF(SUM_ROWS_SENT,0), 1) AS examine_ratio,
  SUM_NO_INDEX_USED AS no_index_used,
  SUM_SELECT_FULL_JOIN AS full_joins,
  SUM_CREATED_TMP_DISK_TABLES AS tmp_disk_tables
FROM performance_schema.events_statements_summary_by_digest
WHERE SCHEMA_NAME IS NOT NULL
ORDER BY SUM_TIMER_WAIT DESC LIMIT 20;
```

**階層まとめ**: 負荷 1 位クエリの識別は第1層で十分。**「なぜ非効率なのか」の digest 詳細指標**はカスタムで補完（または第2層 eventsstatements collector を有効化）。

---

## 1-8. InnoDB History List Length (HLL) / Purge 遅延 — （事実を全面的に修正）

> ⚠️ **以前のバージョンの誤りの修正**: 「HLL は CloudWatch に存在しない」という記述は **明白な誤り** であった。以下が正確な事実である。

### 第1層 (CloudWatch Database Insights) — HLL・Purge を直接提供

✅ Aurora MySQL は以下を **CloudWatch メトリクスとして直接提供**する（`AWS/RDS` ネームスペース）:

| CloudWatch メトリクス | 説明 | バージョン |
|-------------------|------|------|
| `RollbackSegmentHistoryListLength` | **HLL 値そのもの** | 全バージョン |
| `PurgeBoundary` | パージ許可トランザクション番号。長時間未進行時、ロング TX がパージを阻害している兆候 | v2≥2.11 / v3≥3.08 |
| `PurgeFinishedPoint` | パージ進行地点（進行速度） | v2≥2.11 / v3≥3.08 |
| `TruncateFinishedPoint` | undo truncation 進行地点 | v2≥2.11 / v3≥3.08 |
| `TransactionAgeMaximum` | 最も古いアクティブトランザクションの age | v3≥3.08 |
| `ActiveTransactions` | 秒あたりアクティブトランザクション数 | v3.08+ デフォルト、以前は innodb_monitor_enable が必要 |

✅ PI カウンターでも `db.Transactions.trx_rseg_history_len`（非ネイティブ）を提供。
✅ Aurora MySQL **Proactive Insights** が HLL 急騰を自動検知し、原因（ロングトランザクション）と対処を案内する。

### 第2層 (Exporter) — デフォルト未提供

❌ HLL(`trx_rseg_history_len`)は `information_schema.innodb_metrics` にあり、この collector(`collect.info_schema.innodb_metrics`)は **デフォルト無効** である。第2層のみを使う環境では別途有効化またはカスタムが必要。

### 第1層の限界線 + 第3層による補完

⚠️ 第1層は HLL の数値・推移・purge 全体・最も古い TX age まで **すべて提供**するが、**そのロングトランザクションの正確な thread_id / クエリテキスト**（KILL 対象の確定）はメトリクス（スカラー）としては表現されない。AWS 公式ドキュメントも対処ステップで `information_schema.innodb_trx` の照会を案内している。

```sql
-- カスタム: HLL 急騰の原因トランザクションの特定（AWS 公式ドキュメント推奨クエリベース）
SELECT
  a.trx_id, a.trx_state, a.trx_started,
  TIMESTAMPDIFF(SECOND, a.trx_started, NOW()) AS seconds_open,
  a.trx_rows_modified, b.USER, b.host, b.db, b.command, b.state,
  LEFT(COALESCE(a.trx_query, '(idle in transaction)'), 150) AS query
FROM information_schema.innodb_trx a
JOIN information_schema.processlist b ON a.trx_mysql_thread_id = b.id
WHERE TIMESTAMPDIFF(SECOND, a.trx_started, NOW()) > 10
ORDER BY a.trx_started;
```

### ディープダイブ比較

| 確認項目 | 第1層 (CW DB Insights) | 第2層 (Exporter デフォルト) | 第3層 (カスタム) |
|-----------|:----------------------:|:---------------------:|:--------------:|
| HLL 数値・推移 | ✅ RollbackSegmentHistoryListLength | ❌ デフォルト未収集 | ✅ |
| Purge 全体 | ✅ PurgeBoundary/FinishedPoint | ❌ | △ |
| 最も古い TX age | ✅ TransactionAgeMaximum(v3.08+) | ❌ | ✅ |
| 異常の自動検知 | ✅ Proactive Insights | ❌ | ❌ |
| **原因 TX の thread_id/クエリ** | ❌ (照会の案内のみ) | ❌ | ✅ KILL 対象の確定 |

**階層まとめ**: HLL・Purge の **検知・推移・自動アラートは第1層がすでに非常によく提供**する。カスタムは「検知」ではなく **KILL 対象トランザクションの確定** の補助、そして **第2層単独環境の補完** の役割である。

---

# Part 2. 階層別役割の総合

以前のバージョンは「カスタムのみが HLL/Lock を検知する」と誇張していたが、**公式ドキュメントの検証の結果、第1層(CloudWatch Database Insights)が大部分をすでに提供**している。カスタムメトリクスの正直な価値は次の 3 つに限定される:

| カスタムの真の固有価値 | 理由 | 該当 |
|-------------------------|------|------|
| **① Lock ブロッキング edge（加害者の特定）** | 関係情報は CloudWatch/PI/デフォルト exporter のどこにもない(`data_lock_waits` のみが保有) | 1-4 |
| **② 特定セッション/クエリの確定** | 第1層は数値・推移・自動アラートまで、カスタムは KILL 対象 thread_id の確定 | 1-8 HLL、1-4 Lock |
| **③ 第2層単独環境の補完** | Exporter デフォルト 6 個の collector では HLL/digest 未収集 → カスタムで埋める | 1-7, 1-8 |

**中核的な洞察**:
- CloudWatch Database Insights(第1層)はリソース・Lock・HLL・Purge・レプリケーション・メモリ・Top SQL を **非常に幅広く** 提供する。
- カスタムメトリクスは「第1層が見られないもの」ではなく、**主に「関係(blocking edge)」と「対処対象セッションの確定」** という狭く明確な領域を担当する。
- カスタムを「万能の新規検知手段」として包装するのは不正確である。正確なポジショニングは **「第1層の検知を対処可能なレベルに精密化する補助階層」** である。

---

# 付録 A. 障害再現スクリプト（決定論的な再現のみ）

> **誰がどこで実行しても常に同一に再現される** ケースのみを提供する。Adaptive Hash Index 効率、実行計画の変化のように、ワークロード/時点/統計に依存し再現が保証されないケースは除外する。
> ⚠️ 必ず **テスト/ワークショップ専用 DB** でのみ実行すること。本番環境では禁止。

## A-0. 共通スキーマおよびダミーデータ

```sql
CREATE DATABASE IF NOT EXISTS faultlab;
USE faultlab;

CREATE TABLE IF NOT EXISTS orders (
  id            BIGINT PRIMARY KEY AUTO_INCREMENT,
  customer_id   BIGINT NOT NULL,
  status        VARCHAR(20) NOT NULL,
  amount        DECIMAL(12,2) NOT NULL,
  region        VARCHAR(50) NOT NULL,
  note          VARCHAR(255),
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS customers (
  id            BIGINT PRIMARY KEY AUTO_INCREMENT,
  name          VARCHAR(100) NOT NULL,
  email         VARCHAR(150) NOT NULL,
  grade         VARCHAR(20) NOT NULL,
  signup_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB;

-- ダミーデータ（再帰 CTE、MySQL 8.0+）
SET SESSION cte_max_recursion_depth = 1000000;

INSERT INTO customers (name, email, grade)
WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < 100000)
SELECT CONCAT('customer_', n), CONCAT('user', n, '@example.com'),
       ELT(1 + (n % 3), 'BRONZE', 'SILVER', 'GOLD') FROM seq;

INSERT INTO orders (customer_id, status, amount, region, note)
WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < 1000000)
SELECT 1 + FLOOR(RAND(n) * 100000),
       ELT(1 + (n % 4), 'PENDING', 'PAID', 'SHIPPED', 'CANCELLED'),
       ROUND(RAND(n) * 1000, 2),
       ELT(1 + (n % 5), 'us-east', 'us-west', 'eu', 'apac', 'sa'),
       REPEAT('x', 100)
FROM seq;
```

## A-1. Lock ブロッキングチェーン (100% 決定論的)

```sql
-- セッション 1 (blocking 主体) — COMMIT しない
USE faultlab;
START TRANSACTION;
UPDATE orders SET status = 'PROCESSING' WHERE id = 100;
-- idle in transaction 状態を維持 → id=100 の行に排他ロックを保持

-- セッション 2, 3, 4 ... (被害者) — 別のコネクション
USE faultlab;
UPDATE orders SET status = 'SHIPPED' WHERE id = 100;  -- 無限待機
```

**検知**: 第1層 `BlockedTransactions`↑、DB Load Wait=row_lock_wait。ただしセッション1(idle)はアクティビティに現れない → 付録 1-4 のカスタムクエリで blocking_thread を特定。**解消**: セッション1 の `COMMIT/ROLLBACK` または `KILL`。

## A-2. History List Length 急増 (100% 決定論的)

```sql
-- セッション 1 (HLL 急増を誘発) — read view 固定、未コミット
USE faultlab;
SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;
START TRANSACTION;
SELECT COUNT(*) FROM orders;  -- スナップショット固定
-- COMMIT しない

-- セッション 2 (undo 大量生成) — 別のコネクション
USE faultlab;
UPDATE orders SET amount = amount + 1 WHERE id BETWEEN 1 AND 100000;
UPDATE orders SET amount = amount - 1 WHERE id BETWEEN 1 AND 100000;
UPDATE orders SET amount = amount + 1 WHERE id BETWEEN 1 AND 100000;
```

**検知**: 第1層 `RollbackSegmentHistoryListLength` 急増 + `PurgeBoundary` 停滞 + Proactive Insights アラート。原因 TX は付録 1-8 のカスタムクエリで特定。**解消**: セッション1 の `COMMIT`。

## A-3. スロークエリ / フルテーブルスキャン (100% 決定論的)

```sql
USE faultlab;
-- note カラムにインデックスなし → 常にフルスキャン
SELECT COUNT(*) FROM orders WHERE note LIKE '%specific_pattern%';
-- amount インデックスなし → フルスキャン + ソート
SELECT region, COUNT(*), AVG(amount) FROM orders
WHERE amount > 500 GROUP BY region ORDER BY COUNT(*) DESC;
```

**検知**: 第2層 `handler_read_rnd_next`↑、`select_scan`↑（デフォルト提供）。第1層 Top SQL 上位。digest 詳細は付録 1-7 のカスタム。**解消**: インデックス追加。

## A-4. ディスク一時テーブル (100% 決定論的)

```sql
USE faultlab;
SELECT CONCAT(region, '-', status) AS grp, COUNT(*) AS cnt,
       GROUP_CONCAT(id ORDER BY id SEPARATOR ',') AS id_list
FROM orders GROUP BY CONCAT(region, '-', status) ORDER BY cnt DESC;
```

**検知**: 第2層 `created_tmp_disk_tables` (rate)↑。**解消**: クエリ最適化、または（ユーザー判断で）tmp_table_size の調整。

## A-5. コネクション高騰 (100% 決定論的)

```bash
for i in $(seq 1 100); do
  MYSQL_PWD="$MYSQL_PASSWORD" dbops-mysql -h <endpoint> -u <user> faultlab -e "SELECT SLEEP(300);" &
done
```

**検知**: 第1層 `DatabaseConnections` が max に接近。第2層 `threads_connected`↑、`threads_running` 低い(アイドル)。**解消**: `KILL` またはスクリプトの終了。

## A-6. 未使用インデックス (100% 決定論的)

```sql
USE faultlab;
CREATE INDEX idx_orders_note ON orders(note(50));  -- このインデックスを使わないクエリのみを実行
SELECT COUNT(*) FROM orders WHERE status = 'PAID';
```

**検知**: カスタム `sys.schema_unused_indexes` に `idx_orders_note` が表示される。**解消**: `DROP INDEX`（レビュー後）。

## 再現まとめ

| シナリオ | 決定論的 | 主な検知階層 |
|----------|:--------:|--------------|
| A-1 Lock ブロッキングチェーン | ✅ | 第1層で検知 + カスタムで加害者を特定 |
| A-2 HLL 急増 | ✅ | 第1層(RollbackSegmentHistoryListLength+Proactive) + カスタムで TX 特定 |
| A-3 スロークエリ/フルスキャン | ✅ | 第1層・第2層 + カスタム digest |
| A-4 ディスク一時テーブル | ✅ | 第2層 |
| A-5 コネクション高騰 | ✅ | 第1層・第2層 |
| A-6 未使用インデックス | ✅ | カスタム |
| ~~AHI 効率~~ | ❌ 除外 | ワークロード依存（非決定論的） |
| ~~実行計画の変化~~ | ❌ 除外 | オプティマイザ統計依存 |

---

# 付録 B. 第1層 CloudWatch Database Insights 主要メトリクス (Aurora MySQL、検証済み)

| カテゴリ | メトリクス | 備考 |
|------|--------|------|
| CPU | `CPUUtilization`, `os.cpuUtilization.*` | ホスト 1 秒 |
| メモリ | `FreeableMemory`, `AuroraMemoryHealthState`(v3.06.1+), `os.memory.*`, `os.swap.*` | |
| I/O | `ReadIOPS`,`WriteIOPS`,`ReadLatency`,`WriteLatency`,`DiskQueueDepth`,`BufferCacheHitRatio` | |
| 接続 | `DatabaseConnections`,`ConnectionAttempts`,`AbortedClients`,`AuroraSlowHandshakeCount`(v3) | |
| Lock | `RowLockTime`,`Deadlocks`,`BlockedTransactions` | + PI db.Locks.* |
| HLL/Purge | `RollbackSegmentHistoryListLength`,`PurgeBoundary`,`PurgeFinishedPoint`,`TruncateFinishedPoint`,`TransactionAgeMaximum` | Purge* は v2≥2.11/v3≥3.08 |
| トランザクション | `ActiveTransactions`,`CommitThroughput`,`CommitLatency`,`Deadlocks` | |
| レプリケーション | `AuroraReplicaLag`,`AuroraReplicaLagMaximum/Minimum`,`AuroraBinlogReplicaLag` | |
| 処理量 | `SelectThroughput`,`DMLThroughput`,`DDLThroughput` + 各 `*Latency` | |
| DB Load | AAS + 待機イベント 約 39 種 (`synch/*`,`io/*`,`lock/*`) | セッションアクティビティ |
| Top SQL | クエリ別負荷/calls/latency/rows | |

---

# 付録 C. 出典および検証

| 事実 | 出典 |
|------|------|
| Aurora MySQL CloudWatch メトリクス (HLL/Lock/Purge を含む) | docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMonitoring.Metrics.html |
| HLL / Proactive Insights | .../proactive-insights.history-list.html |
| 待機イベント一覧 | .../AuroraMySQL.Reference.Waitevents.html |
| PI カウンター (db.Locks.*, db.Transactions.trx_rseg_history_len など) | .../USER_PerfInsights_Counters.html |
| CloudWatch Database Insights 統合 | docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Database-Insights.html |
| mysqld_exporter デフォルト 6 個の collector (innodb_metrics/perf_schema 無効) | github.com/prometheus/mysqld_exporter (scrapers map) |
| Performance Schema デフォルト consumer (waits/stages OFF, statements_digest ON) | dev.mysql.com/doc/refman/8.0/en/performance-schema-consumer-filtering.html |
| data_lock_waits (consumer/instrument 不要) | dev.mysql.com/doc/refman/8.0/en/performance-schema-data-lock-waits-table.html |

> 本ドキュメントの階層別検知の可否判定は、上記の出典とクロスチェックして検証された。以前のバージョンの「HLL は CloudWatch に存在しない」などの誤りは全面的に修正された。
