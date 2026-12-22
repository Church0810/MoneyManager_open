import json

from django.core.management.base import BaseCommand, CommandError

from bills.services.default_categories import inventory_all_users, repair_all_users


class Command(BaseCommand):
    help = 'D-4 默认分类盘点；备份后用 --apply 执行全用户幂等修复。'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        try:
            result = repair_all_users() if options['apply'] else {'inventory': inventory_all_users()}
        except ValueError as error:
            raise CommandError(str(error)) from None
        self.stdout.write(json.dumps(result, ensure_ascii=False, indent=2))
