from core.forms import DateRangeFilter
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.contrib.auth import get_user_model
from decimal import Decimal
from .models import Budget, BudgetAdjustment, SavingsGoal
from bills.models import ExpenseCategory
from django.db.models import Sum
from django.db import models
from django.utils import timezone
from datetime import datetime, timedelta
from django.db import transaction
from bills.selectors import expense_qs
from budget.services import validate_budget, adjust_budget, positive_amount

@login_required
def budget_create(request):
    """
    预算创建与设置页面
    """
    if request.method == 'POST':
        try:
            period = request.POST.get('period')
            start, end = request.POST.get('start_date'), request.POST.get('end_date')
            advanced = [(key[8:-1], request.POST[key]) for key in request.POST
                        if key.startswith('amounts[') and key.endswith(']') and request.POST[key]]
            rows = advanced or [(request.POST.get('category'), request.POST.get('amount'))]
            name = (request.POST.get('name') or '').strip()
            if not advanced and not name: raise ValueError('请填写预算名称。')
            with transaction.atomic():
                get_user_model().objects.select_for_update().get(pk=request.user.pk)
                for category_id, amount in rows:
                    category = get_object_or_404(ExpenseCategory, pk=category_id, user=request.user)
                    amount, first, last = validate_budget(request.user, category, amount, period, start, end)
                    Budget.objects.create(user=request.user, name=(category.name + '预算') if advanced else name,
                        amount=amount, category=category, period=period, start_date=first, end_date=last, is_active=True)
            messages.success(request, '预算创建成功！')
            return redirect('budget:budget_list')
        except (ValueError, TypeError):
            messages.error(request, '请输入有效金额、本人类目、周期及日期；同类目同周期不得时间重叠。')
            return redirect('budget:budget_create')

    # 检查用户是否有支出分类，如果没有则初始化默认分类
    categories = ExpenseCategory.objects.filter(user=request.user)
    if not categories.exists():
        ExpenseCategory.initialize_default_categories(request.user)
        categories = ExpenseCategory.objects.filter(user=request.user)
    
    # 获取智能建议数据：使用 DataAnalyzer 的推荐逻辑
    from smart_suggestions.services.data_analyzer import DataAnalyzer
    import json
    
    recommends = DataAnalyzer.get_budget_recommendations(request.user)
    suggestions = {str(cat_id): data['recommended_amount'] for cat_id, data in recommends.items()}

    return render(request, 'budget/create.html', {
        'categories': categories,
        'suggestions_json': json.dumps(suggestions)
    })

@login_required
def budget_list(request):
    """
    预算列表页面 - 重构版本，支持卡片式展示和高性能统计
    """
    from bills.models import BillRecord
    from django.db.models import Sum
    
    # 获取请求参数
    date_filter = DateRangeFilter(request.GET)
    start_date = end_date = None
    search = request.GET.get('search')
    
    # 基础查询集 - 使用 select_related 减少数据库查询次数
    budgets_qs = Budget.objects.filter(user=request.user).select_related('category')
    
    # 日期过滤
    if date_filter.is_valid():
        start_date = date_filter.cleaned_data['start_date']
        end_date = date_filter.cleaned_data['end_date']
    else:
        budgets_qs = budgets_qs.none()
    if start_date:
        budgets_qs = budgets_qs.filter(start_date__gte=start_date)
    if end_date:
        budgets_qs = budgets_qs.filter(end_date__lte=end_date)
        
    # 搜索过滤
    if search:
        budgets_qs = budgets_qs.filter(
            models.Q(name__icontains=search) | 
            models.Q(category__name__icontains=search) |
            models.Q(amount__icontains=search)
        )

    # 排序：进行中的优先，然后按日期排序
    budgets = budgets_qs.order_by('-is_active', '-start_date', '-end_date')

    # 计算全局汇总数据
    total_budget = budgets.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    
    # 计算所有当前活跃预算的总支出
    # 注意：这里的逻辑是为了概览，统计所有显示出来的预算的支出
    total_actual = Decimal('0.00')
    for b in budgets:
        total_actual += b.actual_amount # 这里利用了 model 中的缓存
        
    total_remaining = total_budget - total_actual
    overall_usage = (total_actual / total_budget * 100) if total_budget > 0 else 0

    return render(request, 'budget/list.html', {
        'budgets': budgets,
        'summary': {
            'total_budget': total_budget,
            'total_actual': total_actual,
            'total_remaining': total_remaining,
            'overall_usage': overall_usage,
        },
        'start_date': start_date,
        'end_date': end_date,
        'search': search,
        'date_filter': date_filter,
    })

@login_required
def budget_detail(request, budget_id):
    """
    预算详情页面 - 优化版本：统一计算逻辑并引入高性能统计
    """
    from bills.models import BillRecord
    from django.db.models import Sum
    
    budget = get_object_or_404(Budget, id=budget_id, user=request.user)
    
    # 统一使用模型中的计算属性，确保数据一致性
    actual_expenses = budget.actual_amount
    from budget.services import budget_state

    execution_rate = budget_state(budget)['usage']
    remaining = budget.remaining_amount
    is_over_budget = budget.is_over_budget
    
    # 获取明细记录
    recent_expenses = expense_qs(request.user).filter(
        category=budget.category.code if budget.category else '',
        trade_time__date__gte=budget.start_date,
        trade_time__date__lte=budget.end_date
    ).order_by('-trade_time')
    
    adjustments = budget.adjustments.all().order_by('-adjusted_at')[:10]
    
    return render(request, 'budget/detail.html', {
        'budget': budget,
        'actual_expenses': actual_expenses,
        'execution_rate': execution_rate,
        'remaining': remaining,
        'is_over_budget': is_over_budget,
        'recent_expenses': recent_expenses,
        'adjustments': adjustments,
    })

@login_required
def budget_adjust(request, budget_id):
    """
    预算调整页面 - 现代化重构
    """
    budget = get_object_or_404(Budget, id=budget_id, user=request.user)
    
    if request.method == 'POST':
        try:
            budget = adjust_budget(budget, request.POST.get('adjust_amount'), request.POST.get('reason'), request.user)
            messages.success(request, '预算已调整并记录原因。')
            return redirect('budget:budget_detail', budget_id=budget.pk)
        except ValueError as error:
            messages.error(request, str(error))

    return render(request, 'budget/adjust.html', {'budget': budget})

@login_required
def budget_tracking(request):
    """
    储蓄目标页面 - 替换原来的预算执行跟踪
    """
    # 获取筛选参数
    status_filter = request.GET.getlist('status')
    date_filter = DateRangeFilter(request.GET)
    
    # 获取用户的储蓄目标
    savings_goals = SavingsGoal.objects.filter(user=request.user)
    start_date = end_date = None
    if date_filter.is_valid():
        start_date = date_filter.cleaned_data['start_date']
        end_date = date_filter.cleaned_data['end_date']
        if start_date:
            savings_goals = savings_goals.filter(end_date__gte=start_date)
        if end_date:
            savings_goals = savings_goals.filter(end_date__lte=end_date)
    else:
        savings_goals = savings_goals.none()
    
    # 计算每个储蓄目标的当前储蓄金额和剩余金额
    savings_goals_with_remaining = []
    for goal in savings_goals:
        # 处理倒序时间范围，确保开始日期不晚于结束日期
        actual_start_date = min(goal.start_date, goal.end_date)
        actual_end_date = max(goal.start_date, goal.end_date)
        
        # 使用修正后的时间范围
        date_filters = {
            'trade_time__date__gte': actual_start_date,
            'trade_time__date__lte': actual_end_date
        }
        
        # 计算该储蓄目标时间范围内的总支出
        total_expenses = expense_qs(request.user).filter(
            **date_filters
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        
        # 分类支出参数，用于模板显示
        category_expenses = total_expenses
        
        # 与问答统一：读取明确存储的当前储蓄，不在GET覆盖。
        current_amount = goal.current_amount

        # 计算剩余金额
        remaining = max(Decimal(0), goal.target_amount - current_amount)
        
        # 获取当前日期
        today = timezone.now().date()
        
        # 初始化过期标志
        expired = today > goal.end_date
        
        # 状态判断逻辑
        status = 'ongoing'  # 默认状态：正在进行
        status_text = '进行中'
        
        # 1. 检查是否支出超过可支配金额
        if total_expenses > goal.disposable_amount:
            status = 'failed'
            status_text = '失败'
        # 2. 检查是否已过结束日期
        elif expired:
            # 已过结束日期，检查是否达到目标
            if current_amount >= goal.target_amount:
                status = 'success'
                status_text = '成功'
            else:
                status = 'failed'
                status_text = '失败'
        
        savings_goals_with_remaining.append({
            'goal': goal,
            'current_amount': current_amount,
            'remaining': remaining,
            'status': status,
            'status_text': status_text,
            'total_expenses': total_expenses,
            'expired': expired
        })
    
    # 应用状态筛选
    if status_filter:
        filtered_goals = []
        for goal in savings_goals_with_remaining:
            match = False
            
            # 1. 检查是否需要过期
            need_expired = 'expired' in status_filter
            is_expired = goal['expired']
            
            # 2. 提取状态筛选条件（排除过期）
            status_conditions = [s for s in status_filter if s != 'expired']
            
            # 3. 处理不同情况
            if need_expired:
                # 情况1：需要过期
                if is_expired:
                    if not status_conditions:
                        # 只勾选了过期，显示所有过期的目标
                        match = True
                    else:
                        # 勾选了过期和其他状态，检查目标状态是否在选中的状态中
                        if goal['status'] in status_conditions:
                            match = True
            else:
                # 情况2：不需要过期
                if not status_conditions:
                    # 没有勾选任何状态，显示所有目标
                    match = True
                else:
                    # 勾选了其他状态，检查目标状态是否在选中的状态中
                    if goal['status'] in status_conditions:
                        match = True
            
            # 如果匹配，添加到结果列表
            if match:
                filtered_goals.append(goal)
    else:
        filtered_goals = savings_goals_with_remaining
    
    # 按结束日期排序（从近到远）
    filtered_goals.sort(key=lambda x: x['goal'].end_date, reverse=True)
    
    # 获取所有支出分类（用于添加储蓄目标时选择）
    categories = ExpenseCategory.objects.filter(user=request.user)
    
    return render(request, 'budget/tracking.html', {
        'savings_goals': filtered_goals,
        'categories': categories,
        'status_filter': status_filter,
        'date_filter': date_filter,
        'start_date_filter': start_date.isoformat() if start_date else '',
        'end_date_filter': end_date.isoformat() if end_date else '',
    })

def validate_date_range(period, start_date, end_date):
    """
    验证日期范围与周期是否匹配
    """
    from datetime import datetime, timedelta
    
    # 转换为datetime对象
    start = datetime.strptime(start_date, '%Y-%m-%d')
    end = datetime.strptime(end_date, '%Y-%m-%d')
    
    # 基本验证：开始日期不能晚于结束日期
    if start > end:
        return False, '开始日期不能晚于结束日期！'
    
    # 根据周期验证
    if period == 'daily':
        # 每日：开始日期和结束日期应该相同
        if start != end:
            return False, '每日周期的开始日期和结束日期应该相同！'
    elif period == 'weekly':
        # 每周：日期范围应该是一周（7天）
        days_diff = (end - start).days
        if days_diff != 6:  # 从周一开始到周日结束是6天
            return False, '每周周期的日期范围应该是7天！'
        # 开始日期应该是周一
        if start.weekday() != 0:  # 0表示周一
            return False, '每周周期的开始日期应该是周一！'
    elif period == 'monthly':
        # 每月：开始日期应该是月初，结束日期应该是月末
        if start.day != 1:
            return False, '每月周期的开始日期应该是该月1日！'
        # 结束日期应该是月末
        next_month = start.replace(day=28) + timedelta(days=4)
        last_day = next_month - timedelta(days=next_month.day)
        if end != last_day:
            return False, '每月周期的结束日期应该是该月最后一天！'
    elif period == 'quarterly':
        # 每季度：开始日期应该是季度初（1月1日、4月1日、7月1日、10月1日）
        quarter_starts = [1, 4, 7, 10]
        if start.day != 1 or start.month not in quarter_starts:
            return False, '每季度周期的开始日期应该是1月1日、4月1日、7月1日或10月1日！'
        # 结束日期应该是季度末（3月31日、6月30日、9月30日、12月31日）
        quarter_ends = {
            1: (3, 31),
            4: (6, 30),
            7: (9, 30),
            10: (12, 31)
        }
        expected_month, expected_day = quarter_ends[start.month]
        if end.month != expected_month or end.day != expected_day:
            return False, f'每季度周期的结束日期应该是{expected_month}月{expected_day}日！'
    elif period == 'annual':
        # 每年：开始日期应该是1月1日，结束日期应该是12月31日
        if start.day != 1 or start.month != 1:
            return False, '每年周期的开始日期应该是1月1日！'
        if end.day != 31 or end.month != 12:
            return False, '每年周期的结束日期应该是12月31日！'
    # 自定义周期：只需要开始日期早于结束日期，已经在前面验证过
    
    return True, '验证通过'

@login_required
def add_savings_goal(request):
    """
    添加储蓄目标
    """
    if request.method == 'POST':
        try:
            # 获取表单数据
            name = request.POST.get('name')
            period = request.POST.get('period')
            start_date = request.POST.get('start_date')
            end_date = request.POST.get('end_date')
            target_amount = request.POST.get('target_amount')
            disposable_amount = request.POST.get('disposable_amount', '0.00')
            
            # 验证必填字段
            if not all([name, period, start_date, end_date, target_amount]):
                messages.error(request, '请填写完整的储蓄目标信息！')
                return redirect('budget:budget_tracking')
            
            # 验证日期范围与周期是否匹配
            is_valid, error_msg = validate_date_range(period, start_date, end_date)
            if not is_valid:
                messages.error(request, error_msg)
                return redirect('budget:budget_tracking')
            
            target_amount = positive_amount(target_amount)
            disposable_amount = Decimal(disposable_amount)
            if not disposable_amount.is_finite() or disposable_amount < 0: raise ValueError('可支配金额无效。')
            # 创建储蓄目标
            SavingsGoal.objects.create(
                user=request.user,
                name=name,
                category=None,
                period=period,
                start_date=start_date,
                end_date=end_date,
                target_amount=target_amount,
                disposable_amount=disposable_amount,
                is_active=True
            )
            
            messages.success(request, '储蓄目标创建成功！')
            return redirect('budget:budget_tracking')
        except Exception as e:
            messages.error(request, f'创建储蓄目标时出错：{str(e)}')
            return redirect('budget:budget_tracking')
    
    return redirect('budget:budget_tracking')

@login_required
def budget_comparison(request):
    date_filter = DateRangeFilter(request.GET)
    comparison_data = []
    if date_filter.is_valid():
        start_date = date_filter.cleaned_data['start_date']
        end_date = date_filter.cleaned_data['end_date']
        budgets = Budget.objects.filter(user=request.user).select_related('category')
        if start_date:
            budgets = budgets.filter(end_date__gte=start_date)
        if end_date:
            budgets = budgets.filter(start_date__lte=end_date)
        for budget in budgets.order_by('-start_date', '-end_date'):
            actual_expenses = Decimal('0')
            if budget.category_id:
                actual_expenses = expense_qs(request.user).filter(
                    category=budget.category.code,
                    trade_time__date__gte=max(start_date or budget.start_date, budget.start_date),
                    trade_time__date__lte=min(end_date or budget.end_date, budget.end_date),
                ).aggregate(total=Sum('amount'))['total'] or Decimal('0')
            difference = actual_expenses - budget.amount
            comparison_data.append({
                'budget': budget,
                'actual_expenses': actual_expenses,
                'difference': difference,
                'difference_percentage': difference / budget.amount * 100 if budget.amount > 0 else 0,
            })

    return render(request, 'budget/comparison.html', {
        'date_filter': date_filter,
        'comparison_data': comparison_data,
    })

@login_required
def budget_copy(request, budget_id):
    """
    预算续期与复制 - 增强逻辑，支持智能计算周期
    """
    original_budget = get_object_or_404(Budget, id=budget_id, user=request.user)
    # 获取来源页面
    next_url = request.POST.get('next') or request.GET.get('next') or request.META.get('HTTP_REFERER', '')
    
    if request.method == 'POST':
        copy_option = request.POST.get('copy_option', 'next_period')
        new_amount = request.POST.get('amount', original_budget.amount)
        
        now = timezone.now().date()
        new_start_date = original_budget.start_date
        new_end_date = original_budget.end_date
        
        # 智能计算逻辑：如果是续期到下个周期
        if copy_option == 'next_period':
            # 基于原有的结束日期推算
            base_date = original_budget.end_date + timedelta(days=1)
            
            if original_budget.period == 'daily':
                new_start_date = base_date
                new_end_date = base_date
            elif original_budget.period == 'weekly':
                new_start_date = base_date
                new_end_date = base_date + timedelta(days=6)
            elif original_budget.period == 'monthly':
                new_start_date = base_date.replace(day=1)
                # 计算下个月最后一天
                if new_start_date.month == 12:
                    new_end_date = new_start_date.replace(year=new_start_date.year + 1, month=1, day=1) - timedelta(days=1)
                else:
                    new_end_date = new_start_date.replace(month=new_start_date.month + 1, day=1) - timedelta(days=1)
            elif original_budget.period == 'quarterly':
                new_start_date = base_date
                new_end_month = new_start_date.month + 3
                new_year = new_start_date.year
                if new_end_month > 12:
                    new_end_month -= 12
                    new_year += 1
                new_end_date = new_start_date.replace(year=new_year, month=new_end_month, day=1) - timedelta(days=1)
            else: # annual
                new_start_date = base_date.replace(month=1, day=1)
                new_end_date = new_start_date.replace(year=new_start_date.year + 1) - timedelta(days=1)
        
        elif copy_option == 'current_month':
            # 强制设置为本月 1 号到最后一天
            new_start_date = now.replace(day=1)
            if now.month == 12:
                new_end_date = now.replace(year=now.year + 1, month=1, day=1) - timedelta(days=1)
            else:
                new_end_date = now.replace(month=now.month + 1, day=1) - timedelta(days=1)

        # 优化预算名称：避免重复出现“(续期)”
        new_name = original_budget.name
        suffix = ' (续期)'
        if not new_name.endswith(suffix):
            new_name = f'{new_name}{suffix}'

        # 创建新预算
        new_budget = Budget.objects.create(
            user=request.user,
            name=new_name,
            amount=new_amount,
            category=original_budget.category,
            period=original_budget.period,
            start_date=new_start_date,
            end_date=new_end_date,
            is_active=True
        )
        
        messages.success(request, f'预算续期成功！新周期：{new_start_date} 至 {new_end_date}')
        # 如果有明确的跳转来源且不是当前页，则返回来源
        if next_url and '/budget/copy/' not in next_url:
            return redirect(next_url)
        return redirect('budget:budget_detail', budget_id=new_budget.id)
    
    return render(request, 'budget/copy.html', {
        'budget': original_budget,
        'next_url': next_url
    })

@login_required
def budget_edit(request, budget_id):
    """
    编辑预算页面
    """
    budget = get_object_or_404(Budget, id=budget_id, user=request.user)
    # 获取来源页面
    next_url = request.POST.get('next') or request.GET.get('next') or request.META.get('HTTP_REFERER', '')
    
    if request.method == 'POST':
        try:
            name = request.POST.get('name')
            amount = request.POST.get('amount')
            category_id = request.POST.get('category')
            period = request.POST.get('period')
            start_date = request.POST.get('start_date')
            end_date = request.POST.get('end_date')
            is_active = request.POST.get('is_active') == 'on'
            
            if not all([name, amount, category_id, period, start_date, end_date]):
                messages.error(request, '请填写完整的预算信息！')
                return render(request, 'budget/edit.html', {
                    'budget': budget,
                    'categories': ExpenseCategory.objects.filter(user=request.user),
                    'next_url': next_url
                })
            
            category = get_object_or_404(ExpenseCategory, id=category_id, user=request.user)
            
            amount, start_date, end_date = validate_budget(request.user, category, amount, period,
                                                          start_date, end_date, exclude=budget.pk)
            if amount != budget.amount:
                budget = adjust_budget(budget, amount - budget.amount, request.POST.get('reason'), request.user)
            budget.name = name
            budget.amount = amount
            budget.category = category
            budget.period = period
            budget.start_date = start_date
            budget.end_date = end_date
            budget.is_active = is_active
            budget.save()
            
            messages.success(request, '预算修改成功！')
            # 如果有来源页面且不是当前编辑页，则返回
            if next_url and '/budget/edit/' not in next_url:
                return redirect(next_url)
            return redirect('budget:budget_detail', budget_id=budget.id)
        except Exception as e:
            messages.error(request, f'修改预算时出错：{str(e)}')
            return render(request, 'budget/edit.html', {
                'budget': budget,
                'categories': ExpenseCategory.objects.filter(user=request.user),
                'next_url': next_url
            })
    
    categories = ExpenseCategory.objects.filter(user=request.user)
    return render(request, 'budget/edit.html', {
        'budget': budget,
        'categories': categories,
        'next_url': next_url
    })

@login_required
def budget_delete(request, budget_id):
    """
    删除预算功能
    """
    budget = get_object_or_404(Budget, id=budget_id, user=request.user)
    budget.delete()
    messages.success(request, '预算删除成功！')
    return redirect('budget:budget_list')

@login_required
def savings_goal_detail(request, goal_id):
    """
    储蓄目标详情页面
    """
    goal = get_object_or_404(SavingsGoal, id=goal_id, user=request.user)
    
    # 计算该储蓄目标分类的总支出
    from bills.models import BillRecord
    from django.db.models import Sum
    
    # 处理倒序时间范围，确保开始日期不晚于结束日期
    actual_start_date = min(goal.start_date, goal.end_date)
    actual_end_date = max(goal.start_date, goal.end_date)
    
    # 使用修正后的时间范围
    date_filters = {
        'trade_time__date__gte': actual_start_date,
        'trade_time__date__lte': actual_end_date
    }
    
    # 计算该储蓄目标时间范围内的总支出
    total_expenses = expense_qs(request.user).filter(
        **date_filters
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    
    # 获取该储蓄目标时间范围内的具体支出记录
    expense_records = expense_qs(request.user).filter(
        **date_filters
    ).order_by('-trade_time')
    
    # 分类支出参数，用于模板显示
    category_expenses = total_expenses
    
    current_amount = goal.current_amount
    remaining = max(Decimal(0), goal.target_amount - current_amount)
    from ai_assistant.services.query_tools import savings_progress
    projection = savings_progress(request.user, goal.pk)['facts']

    # 状态判断逻辑 - 与列表页保持一致
    today = timezone.now().date()
    status = 'ongoing'  # 默认状态：正在进行
    status_text = '进行中'
    
    # 检查是否已过结束日期
    is_expired = today > goal.end_date
    
    # 1. 检查是否支出超过可支配金额
    if total_expenses > goal.disposable_amount:
        status = 'failed'
        status_text = '失败'
    # 2. 检查是否已过结束日期
    elif is_expired:
        # 已过结束日期，检查是否达到目标
        if current_amount >= goal.target_amount:
            status = 'success'
            status_text = '成功'
        else:
            status = 'failed'
            status_text = '失败'
    
    return render(request, 'budget/savings_goal_detail.html', {
        'goal': goal,
        'current_amount': current_amount,
        'remaining': remaining,
        'category_expenses': total_expenses,
        'expense_records': expense_records,
        'expenses': expense_records,  # 兼容旧模板变量名
        'status': status,
        'status_text': status_text,
        'total_expenses': total_expenses,
        'is_expired': is_expired, 'projection': projection
    })

@login_required
def savings_goal_edit(request, goal_id):
    """
    储蓄目标编辑页面
    """
    goal = get_object_or_404(SavingsGoal, id=goal_id, user=request.user)
    # 获取来源页面
    next_url = request.POST.get('next') or request.GET.get('next') or request.META.get('HTTP_REFERER', '')
    
    if request.method == 'POST':
        try:
            # 获取表单数据
            name = request.POST.get('name')
            period = request.POST.get('period')
            start_date = request.POST.get('start_date')
            end_date = request.POST.get('end_date')
            target_amount = request.POST.get('target_amount')
            disposable_amount = request.POST.get('disposable_amount', '0.00')
            
            # 验证必填字段
            if not all([name, period, start_date, end_date, target_amount]):
                messages.error(request, '请填写完整的储蓄目标信息！')
                return render(request, 'budget/savings_goal_edit.html', {
                    'goal': goal,
                    'next_url': next_url
                })
            
            # 验证日期范围与周期是否匹配
            is_valid, error_msg = validate_date_range(period, start_date, end_date)
            if not is_valid:
                messages.error(request, error_msg)
                return render(request, 'budget/savings_goal_edit.html', {
                    'goal': goal,
                    'next_url': next_url
                })
            
            # 更新储蓄目标
            goal.name = name
            goal.period = period
            goal.start_date = start_date
            goal.end_date = end_date
            goal.target_amount = Decimal(target_amount)
            goal.disposable_amount = Decimal(disposable_amount)
            
            goal.target_amount = positive_amount(goal.target_amount)
            if not goal.disposable_amount.is_finite() or goal.disposable_amount < 0:
                raise ValueError('可支配金额无效。')

            goal.save()
            
            messages.success(request, '储蓄目标编辑成功！')
            # 如果有来源页面且不是当前编辑页，则返回
            if next_url and '/budget/savings-goal/edit/' not in next_url:
                return redirect(next_url)
            return redirect('budget:savings_goal_detail', goal_id=goal.id)
        except Exception as e:
            messages.error(request, f'编辑储蓄目标时出错：{str(e)}')
            return render(request, 'budget/savings_goal_edit.html', {
                'goal': goal,
                'next_url': next_url
            })
    
    return render(request, 'budget/savings_goal_edit.html', {
        'goal': goal,
        'next_url': next_url
    })

@login_required
def savings_goal_delete(request, goal_id):
    """
    删除储蓄目标功能
    """
    goal = get_object_or_404(SavingsGoal, id=goal_id, user=request.user)
    goal.delete()
    messages.success(request, '储蓄目标删除成功！')
    return redirect('budget:budget_tracking')
