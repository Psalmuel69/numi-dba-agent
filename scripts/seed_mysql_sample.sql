-- Seed data for the opt-in `mysql-sample` / `mariadb-sample` dummy
-- databases (docker compose --profile mysql|mariadb up -d ...-sample).
-- Just enough schema + rows that the read-only diagnostic tools
-- (get_tables, get_indexes, get_statistics, get_storage, ...) return
-- something interesting when the agent investigates it. Works unmodified
-- on both MySQL 8 and MariaDB 11.

CREATE TABLE IF NOT EXISTS transaction_posting_history (
    id            BIGINT AUTO_INCREMENT PRIMARY KEY,
    account_id    BIGINT       NOT NULL,
    posted_at     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    amount_minor  BIGINT       NOT NULL,
    currency      VARCHAR(3)   NOT NULL DEFAULT 'NGN',
    description   VARCHAR(200)
) ENGINE=InnoDB;

CREATE INDEX ix_tph_account_id ON transaction_posting_history (account_id);
CREATE INDEX ix_tph_posted_at  ON transaction_posting_history (posted_at);

-- Row generator (MySQL 8.0+ / MariaDB 10.2+), no procedural loop needed.
-- Ten digits cross-joined four ways rather than one deep recursive CTE:
-- MySQL stops recursion at cte_max_recursion_depth (default 1000), and
-- MariaDB has no such variable to raise, so this recurses only 10 times.
INSERT INTO transaction_posting_history (account_id, amount_minor, description)
SELECT (RAND() * 10000), ((RAND() - 0.5) * 500000), CONCAT('seed row ', n)
FROM (
    WITH RECURSIVE d(n) AS (
        SELECT 0
        UNION ALL
        SELECT n + 1 FROM d WHERE n < 9
    )
    SELECT a.n + b.n * 10 + c.n * 100 + e.n * 1000 + 1 AS n
    FROM d a CROSS JOIN d b CROSS JOIN d c CROSS JOIN d e
) AS g
WHERE g.n <= 5000;

ANALYZE TABLE transaction_posting_history;
