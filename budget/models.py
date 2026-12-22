from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
from bills.models import ExpenseCategory
from decimal import Decimal


class Budget(models.Model):
    """
    预算模型
    """
    # 预算周期选项
    PERIOD_CHOICES = (
        ('daily', '每日'),
        ('weekly', '每周'),
        ('monthly', '每月'),
        ('quarterly', '每季度'),
        ('annual', '每年'),
    )
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='budgets')
    name = models.CharField(max_length=100, verbose_name='预算名称')
    amount = models.DecimalField(max_digits=10, decimal_places=2, verbose_name='预算金额')
    category = models.ForeignKey(ExpenseCategory, on_delete=models.SET_NULL, null=True, verbose_name='预算分类')
    period = models.CharField(max_length=10, choices=PERIOD_CHOICES, verbose_name='预算周期')
    start_date = models.DateField(verbose_name='开始日期')
    end_date = models.DateField(verbose_name='结束日期')
    is_active = models.BooleanField(default=True, verbose_name='是否活跃')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='创建时间')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='更新时间')
    
    def __str__(self):
        return f"{self.name} - {self.amount}"

    @property
    def actual_amount(self):
        """获取该预算周期内的实际支出总额"""
        from bills.selectors import expense_qs
        from django.db.models import Sum
        
        if not self.category:
            return Decimal('0.00')
            
        # 缓存计算结果，避免在同一个生命周期内多次查询
        if hasattr(self, '_actual_amount'):
            return self._actual_amount
            
        amount = expense_qs(self.user).filter(
            category=self.category.code,
            trade_time__date__gte=self.start_date,
            trade_time__date__lte=self.end_date
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        
        self._actual_amount = amount
        return amount

    @property
    def remaining_amount(self):
        """获取预算剩余金额"""
        return self.amount - self.actual_amount

    @property
    def usage_percentage(self):
        """获取预算使用百分比"""
        if self.amount <= 0:
            return 100 if self.actual_amount > 0 else 0
        return min(float((self.actual_amount / self.amount) * 100), 100.0)

    @property
    def is_over_budget(self):
        """是否超支"""
        return self.actual_amount > self.amount

    @property
    def days_remaining(self):
        """剩余天数"""
        from datetime import date
        today = date.today()
        if today > self.end_date:
            return 0
        return (self.end_date - today).days

    @property
    def status_color(self):
        """根据使用率返回颜色代码"""
        percent = self.usage_percentage
        if percent >= 100:
            return '#EE5D50'  # 红色 (Danger)
        if percent >= 80:
            return '#FFB547'  # 橙色 (Warning)
        return '#05CD99'      # 绿色 (Success)

    def get_period_display(self):
        """获取中文显示的周期"""
        period_map = {
            'daily': '每日',
            'weekly': '每周',
            'monthly': '每月',
            'quarterly': '每季度',
            'annual': '每年'
        }
        return period_map.get(self.period, self.period)
    
    def get_status_display(self):
        """根据结束日期和实际支出计算预算状态"""
        from datetime import date
        from bills.selectors import expense_qs
        from django.db.models import Sum
        
        today = date.today()
        
        # 查询该预算周期内的实际支出
        actual_expenses = 0
        if self.category and hasattr(self.category, 'code'):
            actual_expenses = expense_qs(self.user).filter(
                category=self.category.code,  # 使用分类代码而不是分类名称
                trade_time__date__gte=self.start_date,
                trade_time__date__lte=self.end_date
            ).aggregate(total=Sum('amount'))['total'] or 0
        
        # 判断是否超支
        status = '正常' if actual_expenses <= self.amount else '超支'
        
        # 根据结束日期确定最终状态文本
        if self.end_date < today:
            return f'过期 - {status}'
        return f'进行中 - {status}'

class Meta:
    verbose_name = '预算'
    verbose_name_plural = '预算'
    ordering = ['-created_at']


class BudgetAdjustment(models.Model):
    """
    预算调整记录模型
    """
    ADJUST_TYPE_CHOICES = (
        ('increase', '增加'),
        ('decrease', '减少'),
    )
    
    budget = models.ForeignKey(Budget, on_delete=models.CASCADE, related_name='adjustments')
    adjust_amount = models.DecimalField(max_digits=10, decimal_places=2, verbose_name='调整金额')
    adjust_type = models.CharField(max_length=10, choices=ADJUST_TYPE_CHOICES, verbose_name='调整类型')
    reason = models.CharField(max_length=200, verbose_name='调整原因')
    adjusted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name='调整人')
    adjusted_at = models.DateTimeField(auto_now_add=True, verbose_name='调整时间')
    
    def __str__(self):
        return f"{self.budget.name} - {self.get_adjust_type_display()} {self.adjust_amount}"
    
    class Meta:
        verbose_name = '预算调整记录'
        verbose_name_plural = '预算调整记录'
        ordering = ['-adjusted_at']





class SavingsGoal(models.Model):
    """
    储蓄目标模型
    """
    # 储蓄周期选项
    PERIOD_CHOICES = (
        ('daily', '每日'),
        ('weekly', '每周'),
        ('monthly', '每月'),
        ('quarterly', '每季度'),
        ('annual', '每年'),
        ('custom', '自定义'),
    )
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='savings_goals')
    name = models.CharField(max_length=100, verbose_name='储蓄目标名称')
    target_amount = models.DecimalField(max_digits=12, decimal_places=2, verbose_name='目标金额')
    current_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'), verbose_name='当前储蓄金额')
    disposable_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'), verbose_name='可支配金额')
    category = models.ForeignKey(ExpenseCategory, on_delete=models.SET_NULL, null=True, verbose_name='储蓄分类')
    period = models.CharField(max_length=10, choices=PERIOD_CHOICES, verbose_name='储蓄周期')
    start_date = models.DateField(verbose_name='开始日期')
    end_date = models.DateField(verbose_name='结束日期')
    is_active = models.BooleanField(default=True, verbose_name='是否活跃')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='创建时间')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='更新时间')
    
    def __str__(self):
        return f"{self.name} - 目标: {self.target_amount} - 当前: {self.current_amount}"
    
    def get_progress(self):
        """计算储蓄进度百分比"""
        if self.target_amount == 0:
            return 0
        return (self.current_amount / self.target_amount) * 100
    
    def get_period_display(self):
        """获取中文显示的周期"""
        period_map = {
            'daily': '每日',
            'weekly': '每周',
            'monthly': '每月',
            'quarterly': '每季度',
            'annual': '每年',
            'custom': '自定义'
        }
        return period_map.get(self.period, self.period)
    
    def get_status_display(self):
        """根据结束日期计算储蓄目标状态"""
        from datetime import date
        today = date.today()
        if self.end_date < today:
            # 已过结束日期，检查是否达到目标
            if self.current_amount >= self.target_amount:
                return '过期 - 成功'
            else:
                return '过期 - 失败'
        return '进行中'
    
    class Meta:
        verbose_name = '储蓄目标'
        verbose_name_plural = '储蓄目标'
        ordering = ['-created_at']
