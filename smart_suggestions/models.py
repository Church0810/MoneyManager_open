from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone


FAILURE_REASON_CHOICES = [
    (value, value) for value in
    ('意图错误', '抽取错误', '召回缺失', '口径错误', '表达问题', '护栏误判')
]


class Conversation(models.Model):
    """智能建议会话模型"""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='conversations')
    title = models.CharField('会话标题', max_length=200)
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        verbose_name = '智能建议会话'
        verbose_name_plural = '智能建议会话'
        ordering = ['-updated_at']

    def __str__(self):
        return f"{self.title} - {self.user.username}"


class Suggestion(models.Model):
    """智能建议模型"""
    SUGGESTION_TYPE_CHOICES = [
        ('budget', '预算建议'),
        ('expense', '支出优化建议'),
        ('investment', '投资建议'),
        ('income', '收入优化建议'),
        ('savings', '储蓄计划建议'),
        ('trend', '消费趋势建议'),
        ('other', '其他建议'),
    ]
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='suggestions')
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name='suggestions', null=True, blank=True)
    suggestion_type = models.CharField(max_length=20, choices=SUGGESTION_TYPE_CHOICES)
    content = models.TextField('建议内容')
    source = models.CharField(max_length=50, default='internal')  # internal或external API
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    is_read = models.BooleanField('是否已读', default=False)
    user_query = models.TextField('用户指令', blank=True, null=True)
    related_bill_ids = models.JSONField('关联账单', default=list, blank=True)
    query_snapshot = models.JSONField('查询快照', default=dict, blank=True)
    
    # 新增：筛选条件相关字段
    time_range = models.CharField(max_length=20, blank=True, null=True, verbose_name='时间范围')
    start_date = models.DateField(blank=True, null=True, verbose_name='开始日期')
    end_date = models.DateField(blank=True, null=True, verbose_name='结束日期')
    
    # 收支分类相关
    income_types = models.JSONField(default=list, verbose_name='收入类型')
    expense_categories = models.JSONField(default=list, verbose_name='支出类别')
    
    # 预算相关
    budget_types = models.JSONField(default=list, verbose_name='预算类型')
    budget_periods = models.JSONField(default=list, verbose_name='预算周期')
    
    # 储蓄相关
    savings_periods = models.JSONField(default=list, verbose_name='储蓄周期')
    
    class Meta:
        verbose_name = '智能建议'
        verbose_name_plural = '智能建议'
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.get_suggestion_type_display()} - {self.user.username} - {self.created_at.strftime('%Y-%m-%d')}"


class SuggestionFeedback(models.Model):
    """建议反馈模型"""
    FEEDBACK_TYPE_CHOICES = [
        ('useful', '有用'),
        ('not_useful', '没用'),
        ('irrelevant', '不相关'),
    ]
    
    suggestion = models.ForeignKey(Suggestion, on_delete=models.CASCADE, related_name='feedbacks')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='suggestion_feedbacks')
    feedback_type = models.CharField(max_length=20, choices=FEEDBACK_TYPE_CHOICES)
    comment = models.TextField('详细反馈', blank=True)
    failure_reason = models.CharField('失败归因', max_length=20, blank=True,
                                      choices=FAILURE_REASON_CHOICES)
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    
    class Meta:
        verbose_name = '建议反馈'
        verbose_name_plural = '建议反馈'
    
    def __str__(self):
        return f"{self.suggestion} - {self.get_feedback_type_display()}"
