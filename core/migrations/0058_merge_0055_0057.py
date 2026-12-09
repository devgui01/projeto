from django.db import migrations


class Migration(migrations.Migration):
    """Une os dois ramos de migracao que ficaram abertos (0055 e 0057)."""

    dependencies = [
        ('core', '0055_update_rotinas_codigos'),
        ('core', '0057_add_mesa_to_movimentacao'),
    ]

    operations = []
