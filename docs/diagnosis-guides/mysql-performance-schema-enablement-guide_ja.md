# Aurora MySQL Performance Schema 詳細有効化ガイド (オプション)

> **目的**: Performance Schema のデフォルトで無効な consumer/instrument を有効化し、カスタムメトリクスの収集範囲を拡張する方法をまとめる
> **作成日**: 2026-09-08
> **検証**: すべてのデフォルト値 (ON/OFF) は MySQL 8.0 公式マニュアルおよび mysqld_exporter のソースコードでクロス検証済み (付録の出典を参照)
> **注意**: ⚠️ パラメータのチューニングは各運用環境の負荷/要件に応じて **ユーザーが個別に判断** して適用する必要があります。本ドキュメントは有効化時に得られるモニタリング項目とオーバーヘッドを案内します。

---

## 0. 概要 — なぜこのガイドが必要か

[Aurora MySQL 障害診断ガイド] で確認したとおり、**CloudWatch Database Insights (第1層) はリソース・Lock・HLL・Purge・Wait Event を非常に幅広く提供** する。しかし次の 2 つの状況では Performance Schema ベースのカスタムメトリクス (第3層) が必要になる:

1. **第2層 (Prometheus Exporter) 単独環境** — CloudWatch Database Insights を使わず Exporter のみでモニタリングする場合 (例: オンプレミス/他クラウド、または AWS でも Grafana 中心の運用)
2. **第1層が提供しない詳細情報** — 例: Wait Event の **累積時間統計** (events_waits_summary)、実行ステージ別の時間分解 (events_stages)、個別クエリの実行履歴 (events_statements_history_long)

これらのデータは Performance Schema の特定の consumer/instrument が **有効化されている場合にのみ** 収集される。

---

## 1. Performance Schema 有効化の階層 (3 段階スイッチ)

Performance Schema は **3 段階のスイッチ** をすべてオンにしてはじめてデータが収集される:

```
┌──────────────────────────────────────────────────────────────────┐
│ 1. performance_schema = ON              (エンジン自体の有効化)        │
│         ↓                                                        │
│ 2. Instruments 有効化 (ENABLED='YES')   何を計測するか          │
│    setup_instruments テーブル                                      │
│         ↓                                                        │
│ 3. Consumers 有効化 (ENABLED='YES')     どこに記録するか          │
│    setup_consumers テーブル                                        │
└──────────────────────────────────────────────────────────────────┘
```

**3 つすべてがオンになってはじめて** 該当テーブルにデータが蓄積される。1 つでもオフになっていると、照会しても空の値になる。

### Aurora MySQL 固有事項

- Aurora MySQL は `performance_schema` を **パラメータグループ** (`performance_schema = 1`) で制御し、変更時は **インスタンスの再起動が必要**。
- 一部の instrument/consumer はランタイムの `UPDATE` で即時に変更可能 (再起動不要) だが、再起動時にはパラメータグループの設定値に初期化される。

---

## 2. MySQL 8.0 のデフォルト有効化状態 (公式マニュアル検証)

### Consumer デフォルト値

| Consumer | デフォルト値 | 備考 |
|----------|:------:|------|
| `global_instrumentation` | ✅ ON | |
| `thread_instrumentation` | ✅ ON | |
| `statements_digest` | ✅ ON | **Top SQL digest 集計はデフォルトで収集される** |
| `events_statements_current` | ✅ ON | |
| `events_statements_history` | ✅ ON | スレッド別の直近履歴 |
| `events_statements_history_long` | ❌ OFF | 全体の直近文履歴 |
| `events_transactions_current` | ✅ ON | |
| `events_transactions_history` | ✅ ON | |
| `events_transactions_history_long` | ❌ OFF | |
| `events_waits_current` | ❌ **OFF** | wait 系列はすべてデフォルトで無効 |
| `events_waits_history` | ❌ **OFF** | |
| `events_waits_history_long` | ❌ **OFF** | |
| `events_stages_current` | ❌ **OFF** | stage 系列はすべてデフォルトで無効 |
| `events_stages_history` | ❌ **OFF** | |
| `events_stages_history_long` | ❌ **OFF** | |

> 出典: MySQL 8.0 Reference Manual §29.4.7 (setup_consumers)、§29.12.4 (wait consumers disabled by default)、§29.12.5 (stage consumers disabled by default)。

### Instrument デフォルト値

| Instrument | デフォルト状態 | 備考 |
|------------|-----------|------|
| `statement/*` | ✅ Enabled + timed | |
| `transaction` | ✅ Enabled + timed | |
| `wait/*` | ⚠️ 混在 | `wait/io/file/innodb/*`=ON、`wait/io/socket/*`=OFF など |
| `stage/*` | ❌ 大部分 OFF | 進捗率 (progress) instrument の一部のみ ON |
| `memory/*` | ❌ 全体的に無効 | |

### ⭐ data_locks / data_lock_waits — 有効化は不要

**Lock ブロッキングチェーンの照会に使う `performance_schema.data_locks` / `data_lock_waits` は consumer/instrument の有効化がまったく不要である。** MySQL 8.0 公式マニュアル (§29.12.13):

> "Unlike most Performance Schema data collection, there are no instruments for controlling whether data lock information is collected... The Performance Schema collects information that is already available in the server, so there is no memory or CPU overhead."

→ **`SELECT` 権限さえあれば即時に使用可能** (MySQL 8.0.1+ / Aurora MySQL 8.0)。別途の有効化オプションは不要。

---

## 3. オプション別有効化ガイド

各オプションは **独立して有効化可能** であり、得られるモニタリング項目とオーバーヘッドが異なる。

### [オプション A] Wait Event 累積統計 — 第2層単独環境の Wait 分析

> **第1層がある場合**: CloudWatch Database Insights の DB Load Wait Event がすでにセッション別 wait を詳細に提供するため、このオプションは **大部分不要** である。
> **第2層単独環境**: Exporter で Wait Event 累積統計を得るには、このオプションの有効化が必要である。

#### 有効化

```sql
UPDATE performance_schema.setup_instruments
SET ENABLED = 'YES', TIMED = 'YES'
WHERE NAME LIKE 'wait/%';

UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME IN ('events_waits_current', 'events_waits_history', 'events_waits_history_long');
```

#### 収集可能になるもの

| 照会対象 | 内容 |
|-----------|------|
| `events_waits_summary_global_by_event_name` | mutex/rwlock/IO 別の累積待機イベント統計 |
| `events_waits_current` | 現在の各セッションの待機イベント |
| `events_waits_summary_by_instance` | ファイル/インデックス別の I/O 待機 |

**オーバーヘッド**: 🟡 中程度 — 待機イベントの計測は最も高頻度。`wait/synch/mutex/%`、`wait/synch/rwlock/%`、`wait/io/file/%` のみを選択して有効化し、最小化することを推奨。

---

### [オプション B] Statement 個別実行履歴

> **参考**: `statements_digest` (digest 集計) と `events_statements_history` (スレッド別履歴) は **デフォルト ON** であるため、Top SQL digest 統計は追加の有効化なしで収集される。このオプションは **全体の個別実行の追跡** が必要なときのみ。

#### 有効化

```sql
UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME = 'events_statements_history_long';
```

#### 収集可能になるもの

- `events_statements_history_long` — 全体の直近文履歴 (特定時点の個別クエリ追跡)

**オーバーヘッド**: 🟢 低め — 固定サイズのメモリバッファ。

---

### [オプション C] Stage 計測 — クエリ実行ステージ別の時間分解

#### 有効化

```sql
UPDATE performance_schema.setup_instruments
SET ENABLED = 'YES', TIMED = 'YES'
WHERE NAME LIKE 'stage/%';

UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME IN ('events_stages_current', 'events_stages_history', 'events_stages_history_long');
```

#### 収集可能になるもの

| 照会対象 | 内容 |
|-----------|------|
| `events_stages_summary_global_by_event_name` | クエリがどのステージ (ソート/一時テーブル/転送) で時間を消費しているか |
| `events_stages_current` | 遅いクエリが今どのステージにあるか |

**主要な Stage**: `stage/sql/Sorting result`、`stage/sql/Creating tmp table`、`stage/sql/Copying to tmp table on disk` (危険信号)、`stage/sql/Sending data`。

**オーバーヘッド**: 🟡 中程度 — ステージ遷移ごとに記録。

---

### [オプション D] Memory 計測 — メモリ使用主体の追跡

#### 有効化

```sql
UPDATE performance_schema.setup_instruments
SET ENABLED = 'YES'
WHERE NAME LIKE 'memory/%';
```

#### 収集可能になるもの

| 照会対象 | 内容 |
|-----------|------|
| `memory_summary_global_by_event_name` | どの内部構造がメモリをどれだけ使っているか |
| `memory_summary_by_thread_by_event_name` | セッション別メモリ (リーク追跡) |

> **参考**: Aurora MySQL v3 は CloudWatch で `AuroraMemoryHealthState`、OOM 回避メトリクスをすでに提供しているため、第1層があればメモリの **状態検知** は十分である。このオプションは「どの内部構造がメモリを使っているか」の詳細な主体追跡が必要なとき。

**オーバーヘッド**: 🟢 低め — 割り当て/解放時点のカウント。

---

### [オプション E] Transaction 履歴

> **参考**: `transaction` instrument と `events_transactions_current/history` consumer は **デフォルト ON** である。このオプションは `events_transactions_history_long` (全体履歴) のみを追加。

#### 有効化

```sql
UPDATE performance_schema.setup_consumers
SET ENABLED = 'YES'
WHERE NAME = 'events_transactions_history_long';
```

**オーバーヘッド**: 🟢 低め。

---

### [オプション F] 永続適用 — Aurora パラメータグループ

ランタイムの `UPDATE setup_*` は **再起動時に初期化** される。永続適用にはパラメータグループを使用:

```
# DB クラスター/インスタンスのパラメータグループ
performance_schema = 1                                              # (再起動が必要)
performance-schema-instrument = 'wait/%=ON'
performance-schema-instrument = 'stage/%=ON'
performance-schema-consumer-events-waits-current = ON
performance-schema-consumer-events-waits-history = ON
performance-schema-consumer-events-stages-current = ON
performance-schema-consumer-events-statements-history-long = ON
performance-schema-consumer-events-transactions-history-long = ON
```

> ⚠️ `performance_schema` 自体の変更は再起動が必要。instrument/consumer のパラメータは再起動時に反映。

---

## 4. 推奨有効化プロファイル (ユーザーが個別判断)

| プロファイル | 有効化オプション | オーバーヘッド | 適合環境 |
|----------|-------------|:--------:|-----------|
| **最小** | デフォルト値を維持 (digest 集計のみ) | 🟢 非常に低い | 高負荷プロダクション / 第1層 (CW DB Insights) 使用環境 |
| **標準** | E (transaction long) | 🟢 低め | 一般プロダクション |
| **詳細** | B + C (statement long + stage) | 🟡 中程度 | 性能分析 / ステージング |
| **全体** | A + B + C + D + E (wait を含む) | 🟠 中〜高め | 第2層単独環境 / 障害の精密分析 (一時的) |

> **推奨パターン**: 第1層 (CloudWatch Database Insights) を使う AWS 環境は大部分 **最小プロファイル** で十分である。第2層単独環境であるか Wait 累積統計が必要なときのみ引き上げる。Aurora はランタイム変更が即時に反映されるため、障害分析時に一時的に引き上げた後に復旧可能。

---

## 5. カスタムメトリクス連携

オプション有効化後、カスタムメトリクス (`custom-metrics/mysql/`) で追加収集が可能:

| 有効化オプション | tier | 追加収集クエリ |
|-------------|------|----------------|
| A (wait) | standard | `events_waits_summary_global_by_event_name` Top 20 |
| C (stage) | standard | `events_stages_summary_global_by_event_name` |
| D (memory) | standard | `memory_summary_global_by_event_name` Top 20 |
| (デフォルト ON) | standard | `events_statements_summary_by_digest` (digest — 有効化不要) |
| (有効化不要) | standard | `data_lock_waits` ブロッキングチェーン (consumer/instrument 不要) |

### 有効化の有無の自動検知 (カスタムメトリクスへの含有を推奨)

```sql
SELECT NAME AS consumer, (ENABLED='YES') AS enabled
FROM performance_schema.setup_consumers
WHERE NAME IN (
  'events_waits_history_long', 'events_stages_history_long',
  'events_statements_history_long', 'events_transactions_history_long'
);
```

→ Grafana で「どのオプションがオンになっているか」をダッシュボードで確認可能。

---

## 6. まとめ

| オプション | 新たに得られるもの | オーバーヘッド | 第1層があれば? |
|------|-------------|:--------:|---------------|
| A. Wait 計測 | mutex/rwlock/IO 累積待機 | 🟡 中程度 | 大部分不要 (DB Load が提供) |
| B. Statement long | 個別クエリの実行履歴 | 🟢 低め | 状況次第 |
| C. Stage 計測 | 実行ステージ別の時間分解 | 🟡 中程度 | 有用 (第1層は未提供) |
| D. Memory 計測 | メモリ使用主体 | 🟢 低め | 詳細追跡時 |
| E. Transaction long | トランザクションの全体履歴 | 🟢 低め | 状況次第 |

**要点**:
- Performance Schema は 3 段階スイッチ (エンジン + instrument + consumer) をすべてオンにしてはじめて収集される。
- `statements_digest`、`data_locks/data_lock_waits` は **デフォルト有効/有効化不要** — Top SQL と Lock ブロッキングチェーンは追加設定なしで収集可能。
- `events_waits_*`、`events_stages_*` は **デフォルト OFF** — 有効化時にオーバーヘッドが発生するため、ユーザーがプロファイルを選択。
- **第1層 (CloudWatch Database Insights) を使えば** Wait/Memory の相当部分がすでにカバーされるため、Performance Schema の詳細有効化は **第2層単独環境** や **累積統計が必要な特殊分析** に主に有用である。

---

## 付録. 出典

| 事実 | 出典 |
|------|------|
| Consumer/Instrument デフォルト値 | dev.mysql.com/doc/refman/8.0/en/performance-schema-consumer-filtering.html (§29.4.7) |
| wait/stage consumer デフォルト OFF | §29.12.4、§29.12.5 |
| data_locks/data_lock_waits 有効化不要 | dev.mysql.com/doc/refman/8.0/en/performance-schema-data-lock-waits-table.html (§29.12.13) |
| mysqld_exporter デフォルト collector | github.com/prometheus/mysqld_exporter (scrapers map) |
| Aurora メモリ/OOM メトリクス | docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMonitoring.Metrics.html |
