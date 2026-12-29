from django.db import migrations

# FOR SHARE espera a una finalización en curso: sin eso, un registro podría entrar en el asiento
# justo antes de que quede bloqueado. La función nombra la tabla con su esquema, así que alcanza
# con pg_catalog; pg_temp va al final para que ningún objeto temporal pueda sombrearla.
SQL_INSTALAR = """
CREATE OR REPLACE FUNCTION odontogramas_proteger_registro_dental()
RETURNS trigger AS $$
DECLARE
    historia_bloqueada boolean;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'Los registros del odontograma no se modifican.'
            USING ERRCODE = '55000';
    END IF;

    SELECT bloqueada_para_edicion INTO historia_bloqueada
    FROM public.historias_historiaclinica
    WHERE id = CASE WHEN TG_OP = 'DELETE' THEN OLD.historia_id ELSE NEW.historia_id END
    FOR SHARE;

    IF historia_bloqueada THEN
        RAISE EXCEPTION 'El odontograma de un asiento finalizado es inmutable.'
            USING ERRCODE = '55000';
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp;

CREATE TRIGGER odontogramas_registro_dental_protegido
BEFORE INSERT OR UPDATE OR DELETE ON odontogramas_registrodental
FOR EACH ROW EXECUTE FUNCTION odontogramas_proteger_registro_dental();
"""

SQL_REVERTIR = """
DROP TRIGGER IF EXISTS odontogramas_registro_dental_protegido ON odontogramas_registrodental;
DROP FUNCTION IF EXISTS odontogramas_proteger_registro_dental();
"""


def instalar_protecciones(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(SQL_INSTALAR)


def revertir_protecciones(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(SQL_REVERTIR)


class Migration(migrations.Migration):
    dependencies = [("odontogramas", "0003_registro_dental")]

    operations = [migrations.RunPython(instalar_protecciones, revertir_protecciones)]
