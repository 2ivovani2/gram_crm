-- Aggregate statement costs only; never export SQL text or parameters.
BEGIN READ ONLY;
SET LOCAL statement_timeout = '2s';
SET LOCAL lock_timeout = '1s';
WITH statements AS (
    SELECT d.datname AS database, s.queryid, s.calls, s.total_exec_time,
           s.mean_exec_time, s.max_exec_time, s.rows,
           s.shared_blks_hit, s.shared_blks_read,
           s.temp_blks_read, s.temp_blks_written,
           CASE WHEN d.datname = 'authentik' THEN 'identity'
                WHEN d.datname = 'gramly' THEN 'crm'
                WHEN d.datname = 'gramly_welcome' AND s.query ~ '\mview_[a-z_]+' THEN 'view'
                WHEN d.datname = 'gramly_welcome' THEN 'hello'
                ELSE 'other' END AS area
    FROM pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid
), ranked AS (
    SELECT *, row_number() OVER (PARTITION BY area ORDER BY total_exec_time DESC) AS rank
    FROM statements WHERE calls > 0
)
SELECT jsonb_build_object(
    'measured_at', clock_timestamp(),
    'stats_reset', (SELECT stats_reset FROM pg_stat_statements_info),
    'rows', coalesce(jsonb_agg(to_jsonb(r) - 'rank' ORDER BY area, rank), '[]'::jsonb)
)
FROM ranked r WHERE rank <= 20;
ROLLBACK;
