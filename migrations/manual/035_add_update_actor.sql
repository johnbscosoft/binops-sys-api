CREATE OR REPLACE FUNCTION wasteops_capture_write_actors()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    actor text := NULLIF(pg_catalog.current_setting('wasteops.added_by', true), '');
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.added_by := actor;
        NEW.updated_by := NEW.added_by;
    ELSE
        NEW.added_by := OLD.added_by;
        NEW.updated_by := COALESCE(
            actor,
            CASE WHEN btrim(OLD.updated_by) <> '' THEN OLD.updated_by END,
            OLD.added_by
        );
    END IF;
    RETURN NEW;
END;
$$;

DO $$
DECLARE
    app_schema name := current_schema();
    app_table name;
BEGIN
    FOR app_table IN
        SELECT c.relname
        FROM pg_catalog.pg_class AS c
        JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
        WHERE n.nspname = app_schema
          AND c.relkind IN ('r', 'p')
          AND NOT c.relispartition
          AND NOT EXISTS (
              SELECT 1
              FROM pg_catalog.pg_depend AS d
              WHERE d.classid = 'pg_catalog.pg_class'::regclass
                AND d.objid = c.oid
                AND d.deptype = 'e'
          )
        ORDER BY c.relname
    LOOP
        EXECUTE format(
            'ALTER TABLE %I.%I ADD COLUMN IF NOT EXISTS added_by TEXT, '
            'ADD COLUMN IF NOT EXISTS updated_by TEXT',
            app_schema, app_table
        );
        EXECUTE format(
            'DROP TRIGGER IF EXISTS wasteops_capture_added_by ON %I.%I',
            app_schema, app_table
        );
        EXECUTE format(
            'UPDATE %I.%I SET updated_by = added_by '
            'WHERE NULLIF(btrim(updated_by), %L) IS NULL '
            'AND NULLIF(btrim(added_by), %L) IS NOT NULL',
            app_schema, app_table, '', ''
        );
        EXECUTE format(
            'CREATE TRIGGER wasteops_capture_added_by BEFORE INSERT OR UPDATE ON %I.%I '
            'FOR EACH ROW EXECUTE FUNCTION %I.wasteops_capture_write_actors()',
            app_schema, app_table, app_schema
        );
    END LOOP;
END;
$$;
