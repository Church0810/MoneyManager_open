from django.conf import settings
from django.db import models
from django.db import transaction
import hashlib
import json

from smart_suggestions.models import FAILURE_REASON_CHOICES


class KnowledgeDoc(models.Model):
    """C-12: scoped knowledge with atomic, content-addressed history."""

    DOC_TYPE_CHOICES = [
        ('category_definition', '类目定义'),
        ('alias', '别名'),
        ('preference_rule', '偏好规则'),
        ('scope', '口径说明'),
    ]

    title = models.CharField('标题', max_length=200)
    content = models.TextField('内容')
    category_code = models.CharField('分类代码', max_length=50, null=True, blank=True)
    doc_type = models.CharField('文档类型', max_length=20, choices=DOC_TYPE_CHOICES)
    updated_at = models.DateTimeField('更新时间', auto_now=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                             on_delete=models.CASCADE)
    embedding = models.JSONField('向量', default=list, blank=True)
    content_hash = models.CharField('内容哈希', max_length=64, blank=True)

    def snapshot(self):
        return {key: getattr(self, key) for key in
                ('title', 'content', 'category_code', 'doc_type', 'user_id')}

    def save(self, *args, **kwargs):
        if (self.user_id is None) == (self.doc_type == 'preference_rule'):
            raise ValueError('全局文档不可为个人偏好；个人文档必须为偏好规则。')
        snapshot = self.snapshot()
        digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        with transaction.atomic():
            old = type(self).objects.select_for_update().filter(pk=self.pk).first() if self.pk else None
            if old and old.content_hash != digest:
                self.embedding = []
            self.content_hash = digest
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | set(snapshot) - {'user_id'} | {
                    'user', 'content_hash', 'embedding', 'updated_at'}
            super().save(*args, **kwargs)
            if not self.versions.filter(content_hash=digest).exists() or (
                    self.versions.order_by('-pk').first().content_hash != digest):
                KnowledgeDocVersion.objects.create(doc=self, snapshot=snapshot, content_hash=digest)

    class Meta:
        db_table = 'knowledge_docs'


class KnowledgeDocVersion(models.Model):
    doc = models.ForeignKey(KnowledgeDoc, on_delete=models.CASCADE, related_name='versions')
    snapshot = models.JSONField(default=dict)
    content_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'knowledge_doc_versions'


class FeedbackSample(models.Model):
    SAMPLE_TYPE_CHOICES = [(value, value) for value in ('分类', '抽取', '问答纠错')]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    input_text = models.TextField('原始输入')
    extracted_result = models.JSONField('原始结果', default=dict)
    final_result = models.JSONField('最终结果', default=dict)
    sample_type = models.CharField('样本类型', max_length=20, choices=SAMPLE_TYPE_CHOICES)
    failure_reason = models.CharField('失败归因', max_length=20,
                                      choices=FAILURE_REASON_CHOICES)
    bill = models.ForeignKey('bills.BillRecord', on_delete=models.SET_NULL,
                             null=True, blank=True)
    created_at = models.DateTimeField('创建时间', auto_now_add=True)

    class Meta:
        db_table = 'feedback_samples'


class QaEvalSample(models.Model):
    FIXED_IDS = (1001, 1060)

    SAMPLE_TYPE_CHOICES = [
        (value, value) for value in ('典型', '边界', '对抗拒答', '格式表达')
    ]

    source_feedback = models.OneToOneField(FeedbackSample, on_delete=models.CASCADE,
                                            related_name='eval_sample', null=True, blank=True)
    question = models.TextField('问题')
    expected_intent = models.CharField('预期意图', max_length=50)
    expected_fields = models.JSONField('预期字段', default=dict)
    expected_answer_type = models.CharField('预期回答类型', max_length=50)
    sample_type = models.CharField('样本类型', max_length=20, choices=SAMPLE_TYPE_CHOICES)
    pass_status = models.BooleanField('是否通过', null=True, blank=True)
    notes = models.TextField('备注', blank=True)

    class Meta:
        db_table = 'qa_eval_samples'


class ClassificationJob(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    status = models.CharField(max_length=20, default='queued')
    rule_ms = models.DecimalField(max_digits=12, decimal_places=3, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    sdk_calls = models.PositiveIntegerField(default=0)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    estimated_cost = models.DecimalField(max_digits=12, decimal_places=8, default=0)


class ClassificationItem(models.Model):
    job = models.ForeignKey(ClassificationJob, on_delete=models.CASCADE, related_name='items')
    bill = models.ForeignKey('bills.BillRecord', on_delete=models.CASCADE)
    bill_version = models.DateTimeField()
    status = models.CharField(max_length=20)
    reason = models.CharField(max_length=120, blank=True)

    class Meta:
        unique_together = ('job', 'bill')


class CategoryPreference(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    merchant_key = models.CharField(max_length=64)
    merchant = models.CharField(max_length=255)
    bill_type = models.CharField(max_length=10)
    category_code = models.CharField(max_length=50)
    recent_bill_ids = models.JSONField(default=list)
    pending = models.BooleanField(default=False)

    class Meta:
        unique_together = ('user', 'merchant_key')
