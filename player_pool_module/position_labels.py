"""Maintain the position index independently of Pro inspection requests."""
from sqlalchemy import text
from sqlalchemy.orm import Session

from player_pool_module.player_pool import role_value_short_sql


def ensure_player_position_label_cache(db: Session) -> None:
    counted_role_sql = role_value_short_sql("counted_position.role_value")
    fallback_primary_sql = role_value_short_sql("changed.metadata->>'primary_position_code'")
    fallback_name_sql = role_value_short_sql("changed.metadata->>'position_name'")
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS public.enterprise_player_position_labels (
            player_data_id TEXT PRIMARY KEY,
            source_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
            position_codes TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """))
    db.execute(text("""
        CREATE INDEX IF NOT EXISTS idx_enterprise_player_position_labels_codes
        ON public.enterprise_player_position_labels
        USING GIN (position_codes)
    """))
    db.execute(text(f"""
        WITH changed AS (
            SELECT
                pd.id::text AS player_data_id,
                pd.metadata,
                CASE
                    WHEN jsonb_typeof(pd.metadata->'position_counts') = 'object'
                    THEN pd.metadata->'position_counts'
                    ELSE '{{}}'::jsonb
                END AS source_counts
            FROM player_data pd
            LEFT JOIN enterprise_player_position_labels cached
              ON cached.player_data_id = pd.id::text
            WHERE cached.player_data_id IS NULL
               OR cached.source_counts IS DISTINCT FROM CASE
                    WHEN jsonb_typeof(pd.metadata->'position_counts') = 'object'
                    THEN pd.metadata->'position_counts'
                    ELSE '{{}}'::jsonb
                  END
        ),
        role_counts AS (
            SELECT
                changed.player_data_id,
                {counted_role_sql} AS role_code,
                SUM(
                    CASE
                        WHEN counted_position.count_value ~ '^-?[0-9]+([.][0-9]+)?$'
                        THEN counted_position.count_value::numeric
                        ELSE 0
                    END
                ) AS role_count
            FROM changed
            CROSS JOIN LATERAL jsonb_each_text(changed.source_counts)
                AS counted_position(role_value, count_value)
            GROUP BY changed.player_data_id, 2
        ),
        ranked AS (
            SELECT
                player_data_id,
                role_code,
                role_count,
                ROW_NUMBER() OVER (PARTITION BY player_data_id ORDER BY role_count DESC, role_code) AS role_rank,
                role_count * 100.0 / NULLIF(SUM(role_count) OVER (PARTITION BY player_data_id), 0) AS role_share
            FROM role_counts
            WHERE role_code IS NOT NULL AND role_count > 0
        ),
        scored AS (
            SELECT
                ranked.*,
                MAX(role_share) FILTER (WHERE role_rank = 1) OVER (PARTITION BY player_data_id) AS primary_share
            FROM ranked
        ),
        labels AS (
            SELECT
                player_data_id,
                ARRAY_AGG(role_code ORDER BY role_rank) FILTER (
                    WHERE role_rank = 1 OR (role_rank = 2 AND primary_share - role_share <= 10.0)
                ) AS position_codes
            FROM scored
            GROUP BY player_data_id
        )
        INSERT INTO enterprise_player_position_labels (
            player_data_id, source_counts, position_codes, updated_at
        )
        SELECT
            changed.player_data_id,
            changed.source_counts,
            COALESCE(
                labels.position_codes,
                ARRAY_REMOVE(ARRAY[
                    {fallback_primary_sql},
                    {fallback_name_sql}
                ]::TEXT[], NULL),
                ARRAY[]::TEXT[]
            ),
            NOW()
        FROM changed
        LEFT JOIN labels USING (player_data_id)
        ON CONFLICT (player_data_id) DO UPDATE
        SET source_counts = EXCLUDED.source_counts,
            position_codes = EXCLUDED.position_codes,
            updated_at = NOW()
    """))
