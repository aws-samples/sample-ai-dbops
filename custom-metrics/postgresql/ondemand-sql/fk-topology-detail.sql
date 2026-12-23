-- Read-only FK detail. Run manually after pg_deep_fk_topology + BufferContent evidence warrants investigation.
-- LIMIT bounds output, not catalog scan cost. No writes, no automatic FK drop recommendation.
-- FK counts describe topology only, not wait duration or causality. Partition child copies excluded.
SELECT cn.nspname AS child_schema, c.relname AS child_table,
       pn.nspname AS parent_schema, p.relname AS parent_table,
       COUNT(*) AS foreign_keys,
       COUNT(*) FILTER (WHERE NOT f.convalidated) AS not_validated
FROM pg_constraint f JOIN pg_class c ON c.oid=f.conrelid
JOIN pg_namespace cn ON cn.oid=c.relnamespace
JOIN pg_class p ON p.oid=f.confrelid JOIN pg_namespace pn ON pn.oid=p.relnamespace
WHERE f.contype='f' AND f.conparentid=0
GROUP BY 1,2,3,4 ORDER BY foreign_keys DESC,1,2,3,4 LIMIT 50;
