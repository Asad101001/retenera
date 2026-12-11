CREATE DATABASE n8n;
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'retenera') THEN
    CREATE ROLE retenera LOGIN PASSWORD 'retenera' SUPERUSER;
  END IF;
END
$$;
CREATE DATABASE retenera_test OWNER retenera;
