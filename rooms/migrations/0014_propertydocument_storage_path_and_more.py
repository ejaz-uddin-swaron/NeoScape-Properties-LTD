from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('rooms', '0013_delete_propertyleveldocument_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='propertydocument',
            name='storage_path',
            field=models.CharField(blank=True, default='', max_length=500),
        ),
        migrations.AlterField(
            model_name='propertydocument',
            name='file_url',
            field=models.TextField(blank=True, default=''),
        ),
    ]
