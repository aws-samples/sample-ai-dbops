-- 읽기 전용. 실습 DB 접속을 확인한 후 실행하세요. 자동 KILL/삭제 없음.
SELECT @@hostname AS server_hostname, @@port AS server_port, CURRENT_USER() AS connected_user, NOW() AS checked_at;
SELECT ID, USER, HOST, DB, COMMAND, TIME, STATE, INFO
FROM information_schema.PROCESSLIST
WHERE DB = 'workshop_07' AND ID <> CONNECTION_ID();
SELECT trx_id, trx_state, trx_started, trx_wait_started, trx_mysql_thread_id, trx_query
FROM information_schema.INNODB_TRX
WHERE trx_mysql_thread_id IN (SELECT ID FROM information_schema.PROCESSLIST WHERE DB='workshop_07');
SELECT w.REQUESTING_THREAD_ID, w.BLOCKING_THREAD_ID, l.OBJECT_SCHEMA, l.OBJECT_NAME, l.LOCK_MODE
FROM performance_schema.data_lock_waits w
JOIN performance_schema.data_locks l ON l.ENGINE_LOCK_ID=w.BLOCKING_ENGINE_LOCK_ID AND l.ENGINE=w.ENGINE
WHERE l.OBJECT_SCHEMA='workshop_07';
-- 중지 후 잔여 세션은 사용자·Pod IP·시작시각·문장까지 확인하여 개별 종료를 결정하세요.
