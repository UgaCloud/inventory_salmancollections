"""
Add the default data a business needs to start (app/fixtures/defaults.json)
without touching anything that already exists.

    python manage.py load_defaults            # add whatever is missing
    python manage.py load_defaults --dry-run  # only list it

The fixture holds the company profile, currency, a main branch and store,
payment methods ("Cash" and "Bank" are used by name), units of measure, a
product category, expense categories and the five roles the app checks by
name (Admin, Manager, Accountant, Sales, Stores) with their modules.

On an empty database `python manage.py loaddata defaults` does the same.
Do NOT use loaddata on a database with data: it writes rows by id and
would overwrite whatever has those ids. This command matches by name
instead, creates only what is missing and never changes existing rows.
The chart of accounts needs no fixture: it is created automatically.
"""
import json
from pathlib import Path

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import transaction

FIXTURE = Path(__file__).resolve().parents[2] / 'fixtures' / 'defaults.json'

# model label -> fields that identify an existing row
MATCH_ON = {
    'app.organizationsetting': ('pk',),
    'app.currency': ('code',),
    'app.branch': ('name',),
    'app.storelocation': ('name',),
    'app.paymentmethod': ('name',),
    'app.unitofmeasure': ('name',),
    'app.category': ('name',),
    'app.expensecategory': ('name',),
    'auth.group': ('name',),
    'app.role': ('name',),
    'app.rolemodule': ('role', 'module_id'),
}
# Only one row of these may be the default
SINGLE_DEFAULT = {'app.storelocation', 'app.paymentmethod'}


class Command(BaseCommand):
    help = 'Add the default data (app/fixtures/defaults.json) that is missing; never changes existing rows.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='List what would be added, add nothing.')

    def handle(self, *args, dry_run=False, **options):
        objects = json.loads(FIXTURE.read_text())
        created, kept = [], 0
        resolved = {}                         # (label, fixture pk) -> object in the database
        try:
            with transaction.atomic():
                for item in objects:
                    label, pk = item['model'], item['pk']
                    model = apps.get_model(label)
                    fields = self._fields(model, item['fields'], resolved)
                    lookup = {'pk': pk} if MATCH_ON[label] == ('pk',) else {f: fields[f] for f in MATCH_ON[label]}
                    obj = model.objects.filter(**lookup).first()
                    if obj is None:
                        if label in SINGLE_DEFAULT and fields.get('is_default') and \
                                model.objects.filter(is_default=True).exists():
                            fields['is_default'] = False          # keep the business's own default
                        obj = self._create(model, label, pk, fields)
                        created.append(f'{model._meta.verbose_name}: {obj}')
                    else:
                        kept += 1
                    resolved[(label, pk)] = obj
                if dry_run:
                    raise _DryRun
        except _DryRun:
            pass

        verb = 'Would add' if dry_run else 'Added'
        for line in created:
            self.stdout.write(f'  + {line}')
        self.stdout.write(self.style.SUCCESS(f'{verb} {len(created)}; {kept} already there and left as they were.'))

    def _fields(self, model, raw, resolved):
        """Fixture fields with foreign keys turned into the objects they point at."""
        fields = {}
        for name, value in raw.items():
            field = model._meta.get_field(name)
            if field.many_to_many:
                continue                                       # group permissions: none in the fixture
            if field.is_relation and value is not None:
                target = field.related_model._meta.label_lower
                value = resolved.get((target, value)) or field.related_model.objects.get(pk=value)
            if name in ('created', 'updated'):
                continue                                       # auto timestamps: set on create
            fields[name] = value
        return fields

    def _create(self, model, label, pk, fields):
        if label == 'app.organizationsetting':
            obj = model(pk=pk, **fields)
            obj.save()
            return obj
        if label == 'app.role':
            # Role.save() makes its group and, for a superuser role, its modules
            fields.pop('group', None)
            obj = model(**fields)
            obj.save()
            return obj
        if label == 'app.rolemodule':
            obj, _ = model.objects.get_or_create(role=fields['role'], module_id=fields['module_id'],
                                                 defaults={'module_name': fields['module_name']})
            return obj
        return model.objects.create(**fields)


class _DryRun(Exception):
    pass
