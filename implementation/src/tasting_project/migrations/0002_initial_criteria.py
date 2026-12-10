from django.db import migrations


def create_initial_criteria(apps, schema_editor):
    criterion = apps.get_model("tasting_project", "DefaultCriterion")
    for name in ("Label Design", "Aroma", "Appearance", "Flavor", "Mouthfeel", "Overall"):
        criterion.objects.using(schema_editor.connection.alias).get_or_create(name=name)


class Migration(migrations.Migration):
    dependencies = [("tasting_project", "0001_initial")]

    operations = [migrations.RunPython(create_initial_criteria, migrations.RunPython.noop)]
