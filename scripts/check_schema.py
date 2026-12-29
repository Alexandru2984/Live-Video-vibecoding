"""Whether the code in the current directory can use the database it is pointed at.

    cd /opt/video/releases/<revision> && .venv/bin/python - < scripts/check_schema.py

The release script runs this for the new code and for the running code after the
migrations were applied to a copy. A page is not enough to find out: with no rooms in the
database the first page never reads their columns.
"""
import os
import sys

import django

sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'websocket_project.settings')
django.setup()

from django.apps import apps  # noqa: E402
from django.db import connection  # noqa: E402

problems = []
with connection.cursor() as cursor:
    for model in apps.get_models(include_auto_created=True):
        table = model._meta.db_table
        cursor.execute(f'PRAGMA table_info({connection.ops.quote_name(table)})')
        columns = {name: (required, default, key) for _, name, _, required, default, key in cursor}
        if not columns:
            problems.append(f'{table} does not exist')
            continue
        known = {field.column for field in model._meta.local_concrete_fields}
        problems += [f'{table}.{name} does not exist' for name in sorted(known - set(columns))]
        problems += [
            f'{table}.{name} needs a value this code does not write'
            for name, (required, default, key) in columns.items()
            if name not in known and required and default is None and not key
        ]
if problems:
    sys.exit('schema: ' + '; '.join(problems))
