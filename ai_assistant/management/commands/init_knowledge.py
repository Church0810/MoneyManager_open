from django.core.management.base import BaseCommand
from django.db import transaction

from ai_assistant.models import KnowledgeDoc
from bills.models import BillRecord
from bills.services.default_categories import CATEGORY_MODELS


class Command(BaseCommand):
    help = '从三套分类表及既有关键词初始化全局定义、别名和统计口径（幂等）。'

    @transaction.atomic
    def handle(self, *args, **options):
        created = 0
        for kind, model in CATEGORY_MODELS.items():
            present = set(model.objects.values_list('code', flat=True))
            for item in model.DEFAULT_CATEGORIES:
                code, name = item['code'], item['name']
                if code not in present:
                    continue
                scope = '中性交易，不计入收入、支出与结余。' if kind == 'neutral' else '按实际账单方向统计；排除已删除记录。'
                content = '%s（%s）：%s' % (name, code, scope)
                doc, added = KnowledgeDoc.objects.get_or_create(user=None, category_code=code,
                    doc_type='category_definition', defaults={'title': name, 'content': content})
                if not added: doc.save()
                created += added
                keywords = BillRecord.KEYWORD_GROUPS.get(code, [])
                if keywords:
                    doc, added = KnowledgeDoc.objects.get_or_create(user=None, category_code=code,
                        doc_type='alias', defaults={'title': name + '别名',
                            'content': '、'.join(keywords) + '→' + code})
                    if not added: doc.save()
                    created += added
        doc, added = KnowledgeDoc.objects.get_or_create(user=None, category_code=None,
            doc_type='scope', title='收支统计口径', defaults={
                'content': '收入仅 income，支出仅 expense；不含中性交易与已删除记录；结余=收入−支出。'})
        if not added: doc.save()
        self.stdout.write('知识库初始化完成；新增 %s，文档总数 %s。' %
                          (created + added, KnowledgeDoc.objects.filter(user__isnull=True).count()))
