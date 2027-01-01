"""Bring each user's recorded key version back in step with their active key.

Rotation used to activate a new key without updating the number writers stamp on
their envelopes, so an account rotated before this fix labels new values with a
version that is no longer the one sealing them.
"""

from django.db import migrations


def sync_versions(apps, schema_editor):
    database = schema_editor.connection.alias
    User = apps.get_model("users", "User")
    UserDataKey = apps.get_model("users", "UserDataKey")
    active = UserDataKey.objects.using(database).filter(is_active=True)
    for user_id, version in active.values_list("user_id", "version"):
        User.objects.using(database).filter(pk=user_id).exclude(
            encryption_key_version=version
        ).update(encryption_key_version=version)


class Migration(migrations.Migration):
    dependencies = [("users", "0006_twofactorattempt")]

    operations = [migrations.RunPython(sync_versions, migrations.RunPython.noop)]
