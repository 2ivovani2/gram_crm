\set ON_ERROR_STOP on
-- Run as the CNPG bootstrap superuser in gramly_partners_staging after its role/database exist.
-- Changes only the new Partners cluster; no credentials or Hello database are involved.
DO $$ BEGIN
  IF current_database() <> 'gramly_partners_staging' THEN
    RAISE EXCEPTION 'staging bootstrap requires gramly_partners_staging';
  END IF;
END $$;
REVOKE CONNECT ON DATABASE gramly_partners FROM PUBLIC;
REVOKE CONNECT ON DATABASE gramly_partners_staging FROM PUBLIC;
CREATE OR REPLACE FUNCTION public.partners_sync_ready() RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog
AS 'SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_stat_replication WHERE state = ''streaming'' AND sync_state IN (''sync'', ''quorum''))';
REVOKE ALL ON FUNCTION public.partners_sync_ready() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.partners_sync_ready() TO gramly_partners_staging;
