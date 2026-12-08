BEGIN;

CREATE TABLE public.enterprise_league_analysis_versions (
    league_id BIGINT NOT NULL,
    season_id BIGINT NOT NULL,
    revision TEXT NOT NULL,
    matches_through TIMESTAMPTZ,
    summary JSONB NOT NULL,
    rankings JSONB NOT NULL,
    PRIMARY KEY (league_id, season_id, revision)
);

CREATE TABLE public.enterprise_league_analysis_unlocks (
    user_id UUID NOT NULL REFERENCES public.enterprise_users(id) ON DELETE CASCADE,
    league_id BIGINT NOT NULL,
    season_id BIGINT NOT NULL,
    revision TEXT NOT NULL,
    PRIMARY KEY (user_id, league_id, season_id),
    FOREIGN KEY (league_id, season_id, revision)
        REFERENCES public.enterprise_league_analysis_versions(league_id, season_id, revision)
);

ALTER TABLE public.enterprise_league_analysis_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.enterprise_league_analysis_unlocks ENABLE ROW LEVEL SECURITY;

COMMIT;
