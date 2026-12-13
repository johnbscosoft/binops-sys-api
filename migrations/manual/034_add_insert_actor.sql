CREATE OR REPLACE FUNCTION wasteops_capture_added_by()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.added_by := NULLIF(pg_catalog.current_setting('wasteops.added_by', true), '');
    ELSE
        NEW.added_by := OLD.added_by;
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
        EXECUTE format('ALTER TABLE %I.%I ADD COLUMN IF NOT EXISTS added_by TEXT', app_schema, app_table);
        EXECUTE format(
            'CREATE OR REPLACE TRIGGER wasteops_capture_added_by '
            'BEFORE INSERT OR UPDATE OF added_by ON %I.%I '
            'FOR EACH ROW EXECUTE FUNCTION %I.wasteops_capture_added_by()',
            app_schema, app_table, app_schema
        );
    END LOOP;
END;
$$;
