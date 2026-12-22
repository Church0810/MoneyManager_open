from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from ai_assistant.services.batch_classification import run_job


class Command(BaseCommand):
    help = '处理尚未启动的导入分类作业。'

    def add_arguments(self, parser):
        parser.add_argument('job_id', type=int)
        parser.add_argument('--user-id', type=int, required=True)

    def handle(self, *args, **options):
        user = get_user_model().objects.filter(pk=options['user_id']).first()
        if user is None:
            raise CommandError('用户不存在。')
        run_job(options['job_id'], user)
