# core/views.py
from django.shortcuts import render, redirect
from django.contrib.auth import login, authenticate, logout
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.contrib.auth.models import User
from django.http import JsonResponse
from django.db import models
from django.urls import reverse
from .models import UserProfile
from bills.models import BillRecord
from bills.selectors import confirmed_bills
from datetime import datetime, timedelta
from django.utils import timezone
from decimal import Decimal
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables


def previous_month_bounds(month_start):
    """Return the inclusive bounds for the complete calendar month before month_start."""
    last_month_start = (month_start - timedelta(days=1)).replace(day=1)
    last_month_end = month_start - timedelta(seconds=1)
    return last_month_start, last_month_end

def login_view(request):
    """登录视图"""
    # 如果用户已经登录，显示提示信息
    if request.user.is_authenticated:
        messages.info(request, f'您已登录为 {request.user.username}，可以继续登录其他账号')

    if request.method == 'POST':
        username = request.POST.get('username')
        password = request.POST.get('password')
        user = authenticate(request, username=username, password=password)

        if user is not None:
            # 登录新用户
            login(request, user)
            messages.success(request, f'登录成功！欢迎 {username}')
            
            # 检查是否为管理员用户
            if user.is_superuser or user.is_staff:
                # 管理员用户重定向到管理员面板
                from django.urls import reverse
                return redirect('admin_panel')
            else:
                # 普通用户重定向到统计分析页面
                return redirect('analytics:dashboard')
        else:
            messages.error(request, '用户名或密码错误')

    # 获取真实的统计数据
    stats = get_user_statistics()

    return render(request, 'login.html', {
        'user_stats': stats
    })

# 注册视图（增强版，保存安全问题）
@login_required
def admin_panel(request):
    """管理员面板视图"""
    # 检查用户是否为管理员
    if not (request.user.is_superuser or request.user.is_staff):
        messages.error(request, '您没有权限访问此页面')
        return redirect('analytics:dashboard')
    
    # 获取所有用户信息，用于统计（不分页）
    all_users = User.objects.all()
    
    # 获取搜索参数
    user_q = request.GET.get('user_q', '')
    
    # 计算统计数据（基于所有用户）
    total_users = all_users.count()
    active_users = all_users.filter(is_active=True).count()
    admin_users = all_users.filter(is_superuser=True).count() + all_users.filter(is_staff=True, is_superuser=False).count()
    
    # 计算每个用户的登录天数和活跃状态
    from datetime import date, timedelta
    today = date.today()
    
    # 初始化活跃状态计数器
    today_active = 0
    high_active = 0
    keep_active = 0
    occasional_active = 0
    rare_active = 0
    silent_active = 0
    lost_users = 0
    never_logged_in = 0
    
    # 全量统计活跃状态
    for user in all_users:
        last_login = user.last_login
        if last_login:
            last_login_days = (today - last_login.date()).days
            if last_login_days == 0: today_active += 1
            elif last_login_days <= 3: high_active += 1
            elif last_login_days <= 7: keep_active += 1
            elif last_login_days <= 30: occasional_active += 1
            elif last_login_days <= 60: rare_active += 1
            elif last_login_days <= 90: silent_active += 1
            else: lost_users += 1
        else:
            never_logged_in += 1

    # 构建过滤后的用户查询集用于列表展示
    users_queryset = all_users.prefetch_related('profile').order_by('-date_joined')
    if user_q:
        users_queryset = users_queryset.filter(
            models.Q(username__icontains=user_q) | 
            models.Q(email__icontains=user_q) |
            models.Q(profile__nickname__icontains=user_q)
        )
    
    # 分页处理
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    page = request.GET.get('page', 1)
    paginator = Paginator(users_queryset, 10)  # 每页显示10个用户
    
    try:
        users_page = paginator.page(page)
    except PageNotAnInteger:
        users_page = paginator.page(1)
    except EmptyPage:
        users_page = paginator.page(paginator.num_pages)

    user_details = []
    for user in users_page:
        # 计算注册天数
        registration_days = (today - user.date_joined.date()).days
        
        # 尝试获取用户的最新登录时间
        last_login = user.last_login
        last_login_days = 0
        activity_status = ""
        activity_class = ""
        
        if last_login:
            last_login_days = (today - last_login.date()).days
            
            # 根据最后登录天数设置活跃状态
            if last_login_days == 0:
                activity_status = "今日在线"
                activity_class = "status-active"
            elif last_login_days <= 3:
                activity_status = "高频互动"
                activity_class = "status-very-active"
            elif last_login_days <= 7:
                activity_status = "保持活跃"
                activity_class = "status-active"
            elif last_login_days <= 30:
                activity_status = "偶尔访问"
                activity_class = "status-moderately-active"
            elif last_login_days <= 60:
                activity_status = "极少登录"
                activity_class = "status-inactive"
            elif last_login_days <= 90:
                activity_status = "近乎沉默"
                activity_class = "status-long-inactive"
            else:
                activity_status = "疑似流失"
                activity_class = "status-lost"
        else:
            activity_status = "尚未登录"
            activity_class = "status-not-activated"
        
        user_details.append({
            'user': user,
            'registration_days': registration_days,
            'last_login_days': last_login_days,
            'activity_status': activity_status,
            'activity_class': activity_class
        })
    
    # 新增统计数据
    from bills.models import BillRecord
    from django.db.models import Sum
    total_bills_count = BillRecord.objects.filter(is_deleted=False).count()
    total_transaction_amount = BillRecord.objects.filter(is_deleted=False).aggregate(Sum('amount'))['amount__sum'] or 0
    new_users_today = User.objects.filter(date_joined__date=today).count()
    
    return render(request, 'admin_panel.html', {
        'user_details': user_details,
        'users_page': users_page,  # 用于分页导航
        'user_q': user_q,         # 用于搜索框回填
        'total_users': total_users,
        'active_users': active_users,
        'admin_users': admin_users,
        # 扩展的活跃状态分类数据
        'today_active': today_active,
        'high_active': high_active,
        'keep_active': keep_active,
        'occasional_active': occasional_active,
        'rare_active': rare_active,
        'silent_active': silent_active,
        'lost_users': lost_users,
        'never_logged_in': never_logged_in,
        # 新增全站统计
        'total_bills_count': total_bills_count,
        'total_transaction_amount': total_transaction_amount,
        'new_users_today': new_users_today,
    })


@login_required
def toggle_user_status(request, user_id):
    """切换用户启用/禁用状态"""
    if not (request.user.is_superuser or request.user.is_staff):
        return JsonResponse({'success': False, 'message': '权限不足'}, status=403)
    
    try:
        user = User.objects.get(id=user_id)
        if user.is_superuser and not request.user.is_superuser:
            return JsonResponse({'success': False, 'message': '普通管理员无法操作超级管理员'}, status=403)
        
        user.is_active = not user.is_active
        user.save()
        status_str = "启用" if user.is_active else "禁用"
        return JsonResponse({'success': True, 'message': f'用户 {user.username} 已{status_str}', 'is_active': user.is_active})
    except User.DoesNotExist:
        return JsonResponse({'success': False, 'message': '用户不存在'}, status=404)


@login_required
def reset_user_password(request, user_id):
    """管理员重置用户密码"""
    if not (request.user.is_superuser or request.user.is_staff):
        return JsonResponse({'success': False, 'message': '权限不足'}, status=403)
    
    if request.method == 'POST':
        try:
            user = User.objects.get(id=user_id)
            if user.is_superuser and not request.user.is_superuser:
                return JsonResponse({'success': False, 'message': '普通管理员无法重置超级管理员密码'}, status=403)
            
            new_password = request.POST.get('new_password')
            if not new_password or len(new_password) < 6:
                return JsonResponse({'success': False, 'message': '密码至少6个字符'}, status=400)
            
            user.set_password(new_password)
            user.save()
            return JsonResponse({'success': True, 'message': f'用户 {user.username} 的密码已重置'})
        except User.DoesNotExist:
            return JsonResponse({'success': False, 'message': '用户不存在'}, status=404)
    
    return JsonResponse({'success': False, 'message': '无效请求方法'}, status=405)


@login_required
def delete_user_ajax(request, user_id):
    """管理员物理删除用户"""
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'message': '仅超级管理员可执行删除操作'}, status=403)
    
    try:
        user = User.objects.get(id=user_id)
        if user.is_superuser:
            return JsonResponse({'success': False, 'message': '不能删除其他超级管理员'}, status=403)
        
        username = user.username
        user.delete()
        return JsonResponse({'success': True, 'message': f'用户 {username} 及其关联数据已成功删除'})
    except User.DoesNotExist:
        return JsonResponse({'success': False, 'message': '用户不存在'}, status=404)


@login_required
def cleanup_inactive_users_ajax(request):
    """清理长期不活跃用户"""
    if not request.user.is_superuser:
        return JsonResponse({'success': False, 'message': '仅超级管理员可执行清理操作'}, status=403)
    
    # 默认清理3年不活跃的用户
    years = 3
    cutoff_date = timezone.now() - timedelta(days=years*365)
    
    # 查找不活跃用户：
    # 1. 有最后登录记录且早于 cutoff_date
    # 2. 没有最后登录记录且注册时间早于 cutoff_date
    inactive_users = User.objects.filter(
        models.Q(last_login__lt=cutoff_date) | 
        (models.Q(last_login__isnull=True) & models.Q(date_joined__lt=cutoff_date))
    ).exclude(is_superuser=True) # 永远排除超管
    
    count = inactive_users.count()
    if count == 0:
        return JsonResponse({'success': True, 'message': '没有发现超过 3 年不活跃的用户'})
    
    # 执行删除
    inactive_users.delete()
    return JsonResponse({'success': True, 'message': f'成功清理了 {count} 名超过 {years} 年不活跃的用户'})


@sensitive_post_parameters('security_answer', 'password1', 'password2')
@sensitive_variables('security_answer', 'password1', 'password2')
def register_view(request):
    """注册视图 - 允许已登录用户注册新账号"""

    # 不再检查用户是否已登录，允许任何人访问注册页面

    if request.method == 'POST':
        username = request.POST.get('username')
        email = request.POST.get('email')
        password1 = request.POST.get('password1')
        password2 = request.POST.get('password2')
        security_question = request.POST.get('security_question')
        security_answer = request.POST.get('security_answer')

        # 验证
        errors = []

        if not username or len(username) < 3:
            errors.append('用户名至少3个字符')

        if not email:
            errors.append('邮箱不能为空')

        if not password1 or len(password1) < 6:
            errors.append('密码至少6个字符')
        elif password1 != password2:
            errors.append('两次密码不一致')

        if User.objects.filter(username=username).exists():
            errors.append('用户名已存在')

        if User.objects.filter(email=email).exists():
            errors.append('邮箱已被注册')

        if not security_question or not security_answer:
            errors.append('请设置安全问题')

        if errors:
            for error in errors:
                messages.error(request, error)
        else:
            # 创建用户
            user = User.objects.create_user(
                username=username,
                email=email,
                password=password1
            )

            # 获取或创建用户Profile并保存安全问题
            profile, created = UserProfile.objects.get_or_create(user=user)
            profile.security_question = security_question
            profile.security_answer = security_answer
            profile.save()
            
            # 初始化三套默认分类
            from bills.services.default_categories import initialize_default_categories
            initialize_default_categories(user)

            # 注册成功后，根据当前状态决定是否自动登录
            if not request.user.is_authenticated:
                # 如果当前用户未登录，自动登录新注册的账号
                login(request, user)
                messages.success(request, '注册成功！已自动登录。')
                return redirect('analytics:dashboard')
            else:
                # 如果当前用户已登录，不自动登录，显示成功信息
                messages.success(request, '新账号注册成功！请使用新账号登录。')
                # 可以重定向到登录页或保持当前页面
                return redirect('register')  # 留在注册页，让用户可以继续注册

    return render(request, 'register.html')
# 退出视图
# core/views.py - 修正 logout_view 函数

def logout_view(request):
    """退出登录视图"""
    # 先获取当前用户名（用于显示消息）
    username = request.user.username if request.user.is_authenticated else None

    # 执行登出操作
    logout(request)

    # 清除所有session数据
    request.session.flush()

    # 添加退出成功的消息
    if username:
        messages.success(request, f'账号 {username} 已安全退出')
    else:
        messages.success(request, '已退出登录')

    # 重定向到首页
    return redirect('home')


# 仪表盘首页视图
@login_required
def dashboard_view(request):
    """财务仪表盘首页视图"""
    user = request.user
    now = timezone.now()
    today = now.strftime('%Y年%m月%d日')
    
    # 计算本月的开始和结束日期（使用非时区感知的datetime对象，因为USE_TZ=False）
    month_start = datetime(now.year, now.month, 1)
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    month_end = next_month - timedelta(seconds=1)
    
    # 计算上月的开始和结束日期
    last_month_start, last_month_end = previous_month_bounds(month_start)
    
    # 计算本月收入和支出
    from django.db.models import Sum
    
    # 本月收入
    month_income = confirmed_bills(user).filter(
        bill_type='income', 
        trade_time__range=(month_start, month_end)
    ).aggregate(total=Sum('amount'))['total'] or 0
    
    # 本月支出
    month_expense = confirmed_bills(user).filter(
        bill_type='expense', 
        trade_time__range=(month_start, month_end)
    ).aggregate(total=Sum('amount'))['total'] or 0
    
    # 上月收入
    last_month_income = confirmed_bills(user).filter(
        bill_type='income', 
        trade_time__range=(last_month_start, last_month_end)
    ).aggregate(total=Sum('amount'))['total'] or 0
    
    # 上月支出
    last_month_expense = confirmed_bills(user).filter(
        bill_type='expense', 
        trade_time__range=(last_month_start, last_month_end)
    ).aggregate(total=Sum('amount'))['total'] or 0
    
    # 计算变化率
    def calculate_change(current, previous):
        if previous == 0:
            return 0 if current == 0 else 100
        return round(((current - previous) / previous) * 100, 1)
    
    monthly_income_change = calculate_change(month_income, last_month_income)
    monthly_expense_change = calculate_change(month_expense, last_month_expense)
    
    # 本月结余
    monthly_savings = month_income - month_expense
    last_month_savings = last_month_income - last_month_expense
    monthly_savings_change = calculate_change(monthly_savings, last_month_savings)
    
    from budget.models import Budget
    from budget.services import budget_state

    def active_budget_states(day):
        budgets = Budget.objects.filter(user=user, is_active=True,
                                        start_date__lte=day, end_date__gte=day).select_related('category', 'user')
        return [budget_state(budget, today=day) for budget in budgets]

    def combined_usage(states):
        planned = sum(state['budget'].amount for state in states)
        return sum(state['actual'] for state in states) / planned * 100 if planned else None

    def score_budget(usage):
        if usage is None:
            return 0
        return 40 - float(max(80 - usage, usage - 100, 0)) * 2

    current_budget_states = active_budget_states(now.date())
    budget_usage = combined_usage(current_budget_states)
    savings_rate = (month_income - month_expense) / month_income if month_income > 0 else 0
    savings_score = min(float(savings_rate) * 100 * 0.6, 60)
    health_score = max(0, min(100, round(savings_score + score_budget(budget_usage), 0)))

    # 生成健康度评分描述，细分为10个等级
    if health_score >= 95:
        health_score_description = "财务状况极佳，继续保持"
    elif health_score >= 90:
        health_score_description = "财务状况优秀，继续保持"
    elif health_score >= 85:
        health_score_description = "财务状况很好，继续保持"
    elif health_score >= 80:
        health_score_description = "财务状况良好，继续保持"
    elif health_score >= 75:
        health_score_description = "财务状况稳定，继续保持"
    elif health_score >= 70:
        health_score_description = "财务状况中等，需要注意"
    elif health_score >= 65:
        health_score_description = "财务状况尚可，建议改进"
    elif health_score >= 60:
        health_score_description = "财务状况一般，需要重视"
    elif health_score >= 50:
        health_score_description = "财务状况较差，急需改进"
    else:
        health_score_description = "财务状况很差，建议立即调整"
    
    # 计算健康度变化（与上月对比）
    # 计算上月的储蓄率和预算使用率
    last_month_savings_rate = (last_month_income - last_month_expense) / last_month_income if last_month_income > 0 else 0
    
    # 简化实现，直接比较本月和上月的健康度评分
    last_month_savings_score = min(float(last_month_savings_rate) * 100 * 0.6, 60)
    last_budget_usage = combined_usage(active_budget_states(last_month_end.date()))
    last_month_health_score = max(0, min(100, round(last_month_savings_score + score_budget(last_budget_usage), 0)))

    health_score_change = health_score - last_month_health_score
    
    reminders = []
    for state in current_budget_states:
        if not state['warning']:
            continue
        budget = state['budget']
        description = f"已用 ¥{state['actual']:.2f} / ¥{budget.amount:.2f}（{state['usage']:.1f}%）"
        if state['over']:
            description += f"，超支 ¥{state['over']:.2f}"
        reminders.append({
            'level': 'warning',
            'icon': 'fas fa-exclamation-triangle',
            'title': f"{budget.name}：{state['limit_label']}",
            'description': description,
        })

    # 财务性格分析逻辑
    def analyze_financial_personality(user):
        """分析用户的财务性格"""
        from bills.models import BillRecord
        from datetime import datetime, timedelta
        
        # 获取最近3个月的消费数据
        three_months_ago = now - timedelta(days=90)
        bills = confirmed_bills(user).filter(trade_time__gte=three_months_ago)
        
        # 计算各项指标
        total_income = bills.filter(bill_type='income').aggregate(total=Sum('amount'))['total'] or 0
        total_expense = bills.filter(bill_type='expense').aggregate(total=Sum('amount'))['total'] or 0
        
        # 储蓄率
        savings_rate = (total_income - total_expense) / total_income if total_income > 0 else 0
        
        # 消费频率
        expense_count = bills.filter(bill_type='expense').count()
        days_active = (now - three_months_ago).days
        consumption_frequency = expense_count / days_active if days_active > 0 else 0
        
        # 大额消费占比（超过1000元的消费）
        large_expenses = bills.filter(bill_type='expense', amount__gt=1000)
        total_large_expense = large_expenses.aggregate(total=Sum('amount'))['total'] or 0
        large_expense_ratio = total_large_expense / total_expense if total_expense > 0 else 0
        
        # 判断财务性格
        if savings_rate > 0.4 and consumption_frequency < 1:
            personality = {
                'type': 'savings_master',
                'name': '储蓄达人',
                'description': '你擅长储蓄，消费谨慎，每一分钱都花在刀刃上。',
                'icon': 'fas fa-piggy-bank',
                'color': '#4facfe',
                'strengths': ['储蓄能力强', '消费理性', '财务安全'],
                'improvements': ['适当增加生活品质支出', '考虑合理投资']
            }
        elif consumption_frequency > 2 and large_expense_ratio > 0.3:
            personality = {
                'type': 'impulsive_spender',
                'name': '冲动消费者',
                'description': '你喜欢即时满足，消费频繁，容易被促销和新品吸引。',
                'icon': 'fas fa-shopping-cart',
                'color': '#fa709a',
                'strengths': ['享受生活', '适应能力强', '乐观积极'],
                'improvements': ['制定消费计划', '设置消费提醒', '建立紧急备用金']
            }
        elif budget_usage is not None and 80 <= budget_usage <= 100 and savings_rate > 0.2:
            personality = {
                'type': 'rational_planner',
                'name': '理性规划者',
                'description': '你有明确的消费计划和预算，理财能力强。',
                'icon': 'fas fa-chart-line',
                'color': '#43e97b',
                'strengths': ['计划性强', '执行力高', '财务稳定'],
                'improvements': ['尝试多元化投资', '适当奖励自己']
            }
        elif large_expense_ratio > Decimal('0.4'):
            personality = {
                'type': 'hedonist',
                'name': '享乐主义者',
                'description': '你注重生活品质，愿意为享受花钱，生活丰富多彩。',
                'icon': 'fas fa-cocktail',
                'color': '#f093fb',
                'strengths': ['生活品质高', '懂得享受', '人际关系好'],
                'improvements': ['增加储蓄比例', '考虑长期投资', '设置消费上限']
            }
        else:
            personality = {
                'type': 'frugal_type',
                'name': '节俭型',
                'description': '你非常节省，尽量减少开支，是典型的节俭主义者。',
                'icon': 'fas fa-wallet',
                'color': '#764ba2',
                'strengths': ['勤俭节约', '财务安全', '生活稳定'],
                'improvements': ['适当增加享受型支出', '考虑投资增值', '奖励自己的努力']
            }
        
        return personality
    
    # 分析用户财务性格
    financial_personality = analyze_financial_personality(user)
    
    # AI智能省钱建议逻辑
    def generate_smart_savings_suggestions(user):
        """生成个性化的AI智能省钱建议"""
        from bills.models import BillRecord
        from datetime import datetime, timedelta
        
        # 获取最近3个月的消费数据
        three_months_ago = now - timedelta(days=90)
        bills = confirmed_bills(user).filter(trade_time__gte=three_months_ago)
        
        # 分析消费类别
        from django.db.models import Sum, Count
        
        # 按类别分组的支出（使用category而不是category__name，因为category是CharField）
        category_expenses = bills.filter(bill_type='expense').values('category').annotate(
            total=Sum('amount'),
            count=Count('id')
        ).order_by('-total')
        
        # 计算用户月收入（最近3个月的平均收入）
        recent_income = bills.filter(bill_type='income').aggregate(total_income=Sum('amount'))['total_income'] or Decimal('0.00')
        monthly_income = recent_income / 3 if recent_income > 0 else None
        
        # 生成建议列表
        suggestions = []
        
        # 基础建议（根据消费数据生成）
        suggestions.append({
            'type': 'general',
            'title': '优化储蓄结构',
            'description': '建议将收入的30%用于储蓄，40%用于日常开销，20%用于投资，10%用于享受生活。',
            'icon': 'fas fa-piggy-bank',
            'color': '#4facfe',
            'priority': 'high'
        })
        
        # 基于消费类别生成建议
        for category in category_expenses:
            # 获取分类的显示名称
            category_name = next((name for code, name in BillRecord.CATEGORY_CHOICES if code == category['category']), '其他')
            
            if (category['category'] == 'food' and monthly_income is not None
                    and category['total'] > monthly_income * Decimal('0.3')):
                suggestions.append({
                    'type': 'dining',
                    'title': '减少餐饮支出',
                    'description': f'您最近3个月餐饮支出达¥{category["total"]:.0f}，建议每周安排2-3天在家做饭，预计每月可节省¥{(category["total"] * Decimal("0.2")).quantize(Decimal("0.00")):.0f}。',
                    'icon': 'fas fa-utensils',
                    'color': '#fa709a',
                    'priority': 'high'
                })
            elif (category['category'] == 'transport' and monthly_income is not None
                    and category['total'] > monthly_income * Decimal('0.15')):
                suggestions.append({
                    'type': 'transport',
                    'title': '优化交通方式',
                    'description': f'您最近3个月交通支出达¥{category["total"]:.0f}，建议尝试公共交通或拼车，预计每月可节省¥{(category["total"] * Decimal("0.3")).quantize(Decimal("0.00")):.0f}。',
                    'icon': 'fas fa-car',
                    'color': '#43e97b',
                    'priority': 'medium'
                })
            elif category['category'] == 'shopping' and category['count'] > 20:
                suggestions.append({
                    'type': 'shopping',
                    'title': '减少冲动购物',
                    'description': f'您最近3个月购物次数达{category["count"]}次，建议实施"30天冷静期"策略，预计每月可节省¥{(category["total"] * Decimal("0.25")).quantize(Decimal("0.00")):.0f}。',
                    'icon': 'fas fa-shopping-bag',
                    'color': '#f093fb',
                    'priority': 'high'
                })
            elif (category['category'] == 'entertainment' and monthly_income is not None
                    and category['total'] > monthly_income * Decimal('0.15')):
                suggestions.append({
                    'type': 'entertainment',
                    'title': '优化娱乐支出',
                    'description': f'您最近3个月娱乐支出达¥{category["total"]:.0f}，建议寻找免费或低成本的娱乐活动，预计每月可节省¥{(category["total"] * Decimal("0.3")).quantize(Decimal("0.00")):.0f}。',
                    'icon': 'fas fa-film',
                    'color': '#fee140',
                    'priority': 'medium'
                })
        
        # 根据财务性格生成个性化建议
        if financial_personality['type'] == 'impulsive_spender':
            suggestions.append({
                'type': 'personality',
                'title': '克服冲动消费',
                'description': '建议在购物前先将商品加入购物车，等待24小时后再决定是否购买，有助于减少冲动消费。',
                'icon': 'fas fa-hourglass-half',
                'color': '#764ba2',
                'priority': 'high'
            })
        elif financial_personality['type'] == 'savings_master':
            suggestions.append({
                'type': 'personality',
                'title': '适当享受生活',
                'description': '建议每月拨出收入的5-10%用于奖励自己，保持生活平衡，避免过度节省导致的生活质量下降。',
                'icon': 'fas fa-gift',
                'color': '#667eea',
                'priority': 'medium'
            })
        elif financial_personality['type'] == 'hedonist':
            suggestions.append({
                'type': 'personality',
                'title': '建立紧急备用金',
                'description': '建议每月储蓄收入的20%作为紧急备用金，确保在突发情况下有足够的资金应对。',
                'icon': 'fas fa-shield-alt',
                'color': '#ff6b6b',
                'priority': 'high'
            })
        
        # 添加季节性建议
        current_month = now.month
        if current_month in [6, 7, 8]:  # 夏季
            suggestions.append({
                'type': 'seasonal',
                'title': '夏季节能建议',
                'description': '夏季是用电高峰，建议将空调温度设置在26°C，使用节能电器，预计每月可节省电费10-15%。',
                'icon': 'fas fa-sun',
                'color': '#ffa500',
                'priority': 'medium'
            })
        elif current_month in [12, 1, 2]:  # 冬季
            suggestions.append({
                'type': 'seasonal',
                'title': '冬季取暖建议',
                'description': '冬季取暖费用较高，建议使用暖气时关闭门窗，适当降低室内温度，预计每月可节省取暖费15-20%。',
                'icon': 'fas fa-snowflake',
                'color': '#17a2b8',
                'priority': 'medium'
            })
        
        return suggestions[:5]  # 返回前5条建议
    
    # 生成智能省钱建议
    smart_savings_suggestions = generate_smart_savings_suggestions(user)
    
    # 计算储蓄率
    savings_rate = monthly_savings / month_income if month_income > 0 else 0
    
    # 财务成就系统逻辑
    def get_financial_achievements(user):
        """获取用户的财务成就"""
        from django.db.models.functions import TruncDate

        def has_seven_day_streak(user):
            days = (confirmed_bills(user).annotate(record_date=TruncDate('trade_time'))
                    .order_by('record_date').values_list('record_date', flat=True).distinct())
            one_day = timedelta(days=1)
            previous_day = None
            streak = 0
            for day in days.iterator():
                if previous_day is None or day - previous_day != one_day:
                    streak = 0
                streak += 1
                if streak == 7:
                    return True
                previous_day = day
            return False

        # 成就列表定义
        all_achievements = [
            {
                'id': 'first_bill',
                'name': '记账新手',
                'description': '完成第一次记账',
                'icon': 'fas fa-file-invoice-dollar',
                'color': '#4facfe',
                'condition': lambda user: confirmed_bills(user).exists()
            },
            {
                'id': 'consistent_recorder',
                'name': '坚持记录',
                'description': '连续7天记录账单',
                'icon': 'fas fa-calendar-check',
                'color': '#43e97b',
                'condition': has_seven_day_streak
            },
            {
                'id': 'savings_master',
                'name': '储蓄达人',
                'description': '储蓄率达到50%以上',
                'icon': 'fas fa-piggy-bank',
                'color': '#fa709a',
                'condition': lambda user: savings_rate >= 0.5
            },
            {
                'id': 'expense_reducer',
                'name': '节约能手',
                'description': '本月支出较上月减少20%以上',
                'icon': 'fas fa-percentage',
                'color': '#fee140',
                'condition': lambda user: monthly_expense_change < -20
            }
        ]
        
        # 检查用户已解锁的成就
        unlocked_achievements = []
        locked_achievements = []
        
        for achievement in all_achievements:
            if achievement['condition'](user):
                unlocked_achievements.append({
                    **achievement,
                    'unlocked': True,
                    'unlocked_at': datetime.now().strftime('%Y-%m-%d')
                })
            else:
                locked_achievements.append({
                    **achievement,
                    'unlocked': False
                })
        
        # 计算成就进度百分比
        unlocked_count = len(unlocked_achievements)
        total_achievements = len(all_achievements)
        progress_percentage = (unlocked_count / total_achievements) * 100 if total_achievements > 0 else 0
        
        return {
            'unlocked': unlocked_achievements,
            'locked': locked_achievements,
            'total': total_achievements,
            'unlocked_count': unlocked_count,
            'progress_percentage': round(progress_percentage, 1)
        }
    
    # 获取用户成就
    financial_achievements = get_financial_achievements(user)
    
    # 渲染仪表盘模板
    return render(request, 'dashboard_home.html', {
        'user': user,
        'today': today,
        'health_score': health_score,
        'health_score_description': health_score_description,
        'health_score_change': health_score_change,
        'health_score_change_magnitude': abs(health_score_change),
        'monthly_income': round(month_income, 2),
        'monthly_income_change': monthly_income_change,
        'monthly_expense': round(month_expense, 2),
        'monthly_expense_change': monthly_expense_change,
        'monthly_savings': round(monthly_savings, 2),
        'monthly_savings_change': monthly_savings_change,
        'budget_usage': budget_usage,
        'budget_progress': min(budget_usage or 0, 100),
        'reminders': reminders,
        'financial_goals': [],
        'financial_personality': financial_personality,
        'smart_savings_suggestions': smart_savings_suggestions,
        'financial_achievements': financial_achievements
    })


# core/views.py 添加以下函数

# 忘记密码 - 第一步：输入用户名
# 修改后的完整流程

# core/views.py - 修改 forget_password_step1 函数

def forget_password_step1(request):
    """忘记密码第一步：输入用户名"""
    # 删除这个重定向逻辑：如果用户已登录也允许找回密码
    # if request.user.is_authenticated:
    #     return redirect('home')

    # 清除之前的session数据
    if 'reset_username' in request.session:
        del request.session['reset_username']
    if 'verified' in request.session:
        del request.session['verified']

    if request.method == 'POST':
        username = request.POST.get('username')

        try:
            user = User.objects.get(username=username)

            # 检查用户是否设置了安全问题
            try:
                profile = user.profile
                # 保存用户名到session，转到安全问题页面
                request.session['reset_username'] = username
                return render(request, 'security_question.html', {
                    'username': username,
                    'security_question': profile.security_question
                })
            except UserProfile.DoesNotExist:
                messages.error(request, '该用户未设置安全问题，无法找回密码')
                return render(request, 'forget_password.html')

        except User.DoesNotExist:
            messages.error(request, '用户名不存在')

    return render(request, 'forget_password.html')


@sensitive_post_parameters('security_answer', 'new_password1', 'new_password2')
@sensitive_variables('user_answer', 'new_password1', 'new_password2')
def forget_password_step2(request):
    """忘记密码第二步：验证安全问题和重置密码"""
    # 同样，删除已登录用户的限制
    # if request.user.is_authenticated:
    #     return redirect('home')

    # 获取session中的用户名
    username = request.session.get('reset_username')
    if not username:
        messages.error(request, '请先输入用户名')
        return redirect('forget_password')

    if request.method == 'POST':
        # 检查是验证安全问题还是重置密码
        if 'security_answer' in request.POST:
            # 验证安全问题
            user_answer = request.POST.get('security_answer')

            try:
                user = User.objects.get(username=username)
                profile = user.profile

                # 验证答案（不区分大小写，去除空格）
                if user_answer.strip().lower() == profile.security_answer.strip().lower():
                    # 答案正确，标记已验证
                    request.session['verified'] = True
                    messages.success(request, '安全验证通过，请设置新密码')
                    # 显示重置密码表单
                    return render(request, 'reset_password.html', {'username': username})
                else:
                    messages.error(request, '安全答案错误，请重新输入')
                    return render(request, 'security_question.html', {
                        'username': username,
                        'security_question': profile.security_question
                    })

            except (User.DoesNotExist, UserProfile.DoesNotExist):
                messages.error(request, '用户信息错误')
                return redirect('forget_password')

        elif 'new_password1' in request.POST:
            # 重置密码
            # 检查是否已验证
            if not request.session.get('verified'):
                messages.error(request, '请先完成安全验证')
                return redirect('forget_password')

            new_password1 = request.POST.get('new_password1')
            new_password2 = request.POST.get('new_password2')

            # 验证新密码
            if not new_password1 or len(new_password1) < 6:
                messages.error(request, '密码至少6个字符')
            elif new_password1 != new_password2:
                messages.error(request, '两次输入的密码不一致')
            else:
                try:
                    user = User.objects.get(username=username)
                    user.set_password(new_password1)
                    user.save()

                    # 清除session
                    if 'reset_username' in request.session:
                        del request.session['reset_username']
                    if 'verified' in request.session:
                        del request.session['verified']

                    messages.success(request, '密码重置成功！请使用新密码登录。')
                    return redirect('login')

                except User.DoesNotExist:
                    messages.error(request, '用户不存在')
                    return redirect('forget_password')

            # 密码验证失败，重新显示重置密码页面
            return render(request, 'reset_password.html', {'username': username})

    # GET请求：显示当前步骤
    if request.session.get('verified'):
        # 已验证，显示重置密码页面
        return render(request, 'reset_password.html', {'username': username})
    else:
        # 未验证，显示安全问题页面
        try:
            user = User.objects.get(username=username)
            profile = user.profile
            return render(request, 'security_question.html', {
                'username': username,
                'security_question': profile.security_question
            })
        except (User.DoesNotExist, UserProfile.DoesNotExist):
            messages.error(request, '用户信息错误')
            return redirect('forget_password')



# 首页视图
def home_view(request):
    """首页视图 - 未登录用户可见"""
    return render(request, 'home.html')

# core/views.py - 更新 get_user_statistics 函数

def get_user_statistics():
    """获取用户统计数据 - 只使用真实数据"""
    try:
        # 导入必要的模块
        from datetime import date, datetime, timedelta

        # 获取当前时间（使用朴素datetime，与Django设置一致）
        now = datetime.now()
        today_start = datetime(now.year, now.month, now.day)
        week_ago = now - timedelta(days=7)

        # 1. 获取真实的总用户数
        total_users = User.objects.count()

        # 2. 获取今日新注册用户数（修正：使用完整的datetime比较）
        today_users = User.objects.filter(date_joined__gte=today_start).count()

        # 3. 获取活跃用户数 - 最近7天内登录的用户
        seven_days_ago = now - timedelta(days=7)
        active_users = User.objects.filter(last_login__gte=seven_days_ago).count()
        
        # 获取各活跃状态的用户数
        today = now.date()
        users_with_login = User.objects.exclude(last_login__isnull=True)
        
        # 今日在线：今天登录
        today_active = users_with_login.filter(last_login__date=today).count()
        
        # 高频互动：最近3天登录
        three_days_ago = today - timedelta(days=3)
        high_active = users_with_login.filter(last_login__date__gte=three_days_ago).count()
        
        # 保持活跃：最近7天登录
        seven_days_ago = today - timedelta(days=7)
        keep_active = users_with_login.filter(last_login__date__gte=seven_days_ago).count()
        
        # 偶尔访问：最近30天登录
        thirty_days_ago = today - timedelta(days=30)
        occasional_active = users_with_login.filter(last_login__date__gte=thirty_days_ago).count()
        
        # 极少登录：最近60天登录
        sixty_days_ago = today - timedelta(days=60)
        rare_active = users_with_login.filter(last_login__date__gte=sixty_days_ago).count()
        
        # 近乎沉默：最近90天登录
        ninety_days_ago = today - timedelta(days=90)
        silent_active = users_with_login.filter(last_login__date__gte=ninety_days_ago).count()
        
        # 疑似流失：超过90天未登录
        lost_users = users_with_login.filter(last_login__date__lt=ninety_days_ago).count()
        
        # 尚未登录：从未登录
        never_logged_in = User.objects.filter(last_login__isnull=True).count()

        # 4. 计算成长时间（从2025年12月26日开始）
        growth_start_date = datetime(2025, 12, 26)
        growth_days = (now - growth_start_date).days

        # 如果成长时间小于0（系统还没启动），设为0
        growth_days = max(growth_days, 0)

        # 5. 计算成长时间文本
        if growth_days == 0:
            growth_text = "今天"
        elif growth_days == 1:
            growth_text = "1天"
        elif growth_days < 7:
            growth_text = f"{growth_days}天"
        elif growth_days < 30:
            weeks = growth_days // 7
            growth_text = f"{weeks}周"
        elif growth_days < 365:
            months = growth_days // 30
            growth_text = f"{months}个月"
        else:
            years = growth_days // 365
            months = (growth_days % 365) // 30
            growth_text = f"{years}年{months}个月"

        # 6. 格式化成长时间显示
        growth_display = {
            'days': growth_days,
            'text': growth_text,
            'start_date': '2025-12-26',
            'full_text': f"自2025年12月26日起，已成长{growth_text}"
        }

        return {
            'total_users': total_users,
            'today_users': today_users,
            'active_users': active_users,
            'growth_days': growth_days,
            'growth_text': growth_text,
            'growth_display': growth_display,
            'is_real_data': True,
            # 扩展的活跃状态分类数据
            'today_active': today_active,
            'high_active': high_active,
            'keep_active': keep_active,
            'occasional_active': occasional_active,
            'rare_active': rare_active,
            'silent_active': silent_active,
            'lost_users': lost_users,
            'never_logged_in': never_logged_in,
        }

    except Exception as e:
        # 如果查询出错，返回默认值
        print(f"获取用户统计出错: {e}")
        return {
            'total_users': 0,
            'today_users': 0,
            'active_users': 0,
            'growth_days': 0,
            'growth_text': "0天",
            'growth_display': {
                'days': 0,
                'text': "0天",
                'start_date': '2025-12-26',
                'full_text': "自2025年12月26日起，刚刚开始"
            },
            'is_real_data': False,
            # 扩展的活跃状态分类数据（默认值）
            'today_active': 0,
            'high_active': 0,
            'keep_active': 0,
            'occasional_active': 0,
            'rare_active': 0,
            'silent_active': 0,
            'lost_users': 0,
            'never_logged_in': 0,
        }
# core/views.py - 修改 profile_view 函数

from django.utils import timezone
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm


# 修改 profile_view 函数
@login_required
@sensitive_post_parameters('security_answer', 'current_password', 'old_password', 'new_password1', 'new_password2')
@sensitive_variables('security_answer', 'current_password')
def profile_view(request):
    """个人中心视图"""
    user = request.user

    # 使用 getattr 安全获取 profile，避免 RelatedObjectDoesNotExist 异常
    profile = getattr(user, 'profile', None)
    if not profile:
        profile, created = UserProfile.objects.get_or_create(
            user=user,
            defaults={
                'security_question': '',
                'security_answer': '',
                'avatar': None
            }
        )

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'update_profile':
            # 更新基本信息
            new_username = request.POST.get('username')
            email = request.POST.get('email')
            nickname = request.POST.get('nickname')

            # 验证用户名唯一性
            if new_username != user.username:
                if User.objects.filter(username=new_username).exclude(id=user.id).exists():
                    messages.error(request, '用户名已存在')
                    return redirect('profile')
                user.username = new_username

            # 验证邮箱唯一性
            if email != user.email:
                if User.objects.filter(email=email).exclude(id=user.id).exists():
                    messages.error(request, '邮箱已被使用')
                    return redirect('profile')
                user.email = email

            user.save()
            
            # 更新昵称
            profile.nickname = nickname
            
            # 处理头像上传（在基本信息表单中也可能上传）
            if 'avatar' in request.FILES:
                avatar = request.FILES['avatar']
                # 验证文件大小
                if avatar.size > 2 * 1024 * 1024:
                    messages.error(request, '头像文件太大，请选择2MB以内的图片')
                    return redirect('profile')
                profile.avatar = avatar
            
            profile.save()
            messages.success(request, '个人信息更新成功')
            return redirect('profile')

        elif action == 'change_avatar':
            # 专门处理头像上传
            if 'avatar' in request.FILES:
                avatar = request.FILES['avatar']
                # 验证文件大小
                if avatar.size > 2 * 1024 * 1024:
                    messages.error(request, '头像文件太大，请选择2MB以内的图片')
                    return redirect('profile')
                profile.avatar = avatar
                profile.save()
                messages.success(request, '头像更新成功')
            return redirect('profile')

        elif action == 'change_password':
            # 修改密码
            old_password = request.POST.get('old_password')
            new_password1 = request.POST.get('new_password1')
            new_password2 = request.POST.get('new_password2')

            if not user.check_password(old_password):
                messages.error(request, '旧密码错误')
            elif new_password1 != new_password2:
                messages.error(request, '两次输入的新密码不一致')
            elif len(new_password1) < 6:
                messages.error(request, '新密码至少6个字符')
            else:
                user.set_password(new_password1)
                user.save()
                # 保持用户登录状态
                update_session_auth_hash(request, user)
                messages.success(request, '密码修改成功')
            return redirect('profile')

        elif action == 'update_security':
            current_password = request.POST.get('current_password', '')
            security_question = request.POST.get('security_question', '').strip()
            security_answer = request.POST.get('security_answer', '').strip()
            if not current_password or not user.check_password(current_password):
                messages.error(request, '请验证当前登录密码后再更新密保。')
            elif not (0 < len(security_question) <= 200 and 0 < len(security_answer) <= 200):
                messages.error(request, '请填写完整的密保问题和答案，每项限 200 字。')
            else:
                profile.security_question = security_question
                profile.security_answer = security_answer
                profile.save(update_fields=['security_question', 'security_answer'])
                messages.success(request, '安全设置更新成功')
            return redirect(reverse('profile') + '#v-pills-security')

        elif action in {'clear_all_data', 'clear_selected_data'}:
            messages.warning(request, '旧的清除入口已停用。如需删除，请在数据与隐私中发起彻底删除。')
            return redirect(reverse('profile') + '#v-pills-data')

        return redirect('profile')

    # 计算用户统计数据
    from bills.models import BillRecord
    from notes.models import Note
    from budget.models import Budget
    
    total_bills = BillRecord.objects.filter(user=user).count()
    total_notes = Note.objects.filter(user=user).count()
    active_budgets = Budget.objects.filter(user=user, is_active=True).count()

    return render(request, 'profile.html', {
        'profile': profile,
        'has_security_question': bool(profile.security_question and profile.security_answer),
        'current_login_time': timezone.now(),
        'stats': {
            'total_bills': total_bills,
            'total_notes': total_notes,
            'active_budgets': active_budgets,
        }
    })

# 处理个人中心AJAX请求
@login_required
def update_profile_ajax(request):
    """处理个人中心AJAX请求"""
    if request.method == 'POST':
        user = request.user
        action = request.POST.get('action')
        data = {}
        
        if action == 'update_profile':
            try:
                # 更新基本信息
                new_username = request.POST.get('username')
                email = request.POST.get('email')

                # 验证用户名唯一性
                if new_username != user.username:
                    if User.objects.filter(username=new_username).exclude(id=user.id).exists():
                        return JsonResponse({'success': False, 'message': '用户名已存在'})
                    user.username = new_username

                # 验证邮箱唯一性
                if email != user.email:
                    if User.objects.filter(email=email).exclude(id=user.id).exists():
                        return JsonResponse({'success': False, 'message': '邮箱已被使用'})
                    user.email = email

                user.save()
                
                # 获取或创建profile
                profile, created = UserProfile.objects.get_or_create(user=user)
                
                # 处理头像上传
                if 'avatar' in request.FILES:
                    avatar = request.FILES['avatar']
                    # 验证文件大小
                    if avatar.size > 2 * 1024 * 1024:
                        return JsonResponse({'success': False, 'message': '头像文件太大，请选择2MB以内的图片'})
                    profile.avatar = avatar
                
                profile.save()
                
                data['success'] = True
                data['message'] = '个人信息更新成功'
                data['username'] = user.username
                data['email'] = user.email
                if profile.avatar:
                    data['avatar'] = profile.avatar.url
                
                return JsonResponse(data)
            except Exception as e:
                return JsonResponse({'success': False, 'message': f'更新失败：{str(e)}'})
        
    return JsonResponse({'success': False, 'message': '无效请求'})

# 仪表盘数据API
@login_required
def dashboard_data(request):
    """获取仪表盘数据的API"""
    user = request.user
    now = timezone.now()
    
    # 计算本月的开始和结束日期
    month_start = datetime(now.year, now.month, 1)
    # 使用replace方法处理月份溢出，避免12月+1月的问题
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    month_end = next_month - timedelta(seconds=1)
    
    # 计算上月的开始和结束日期
    last_month_start, last_month_end = previous_month_bounds(month_start)
    
    # 计算总余额（收入-支出）
    total_income = confirmed_bills(user).filter(bill_type='income').aggregate(total=models.Sum('amount'))['total'] or 0
    total_expense = confirmed_bills(user).filter(bill_type='expense').aggregate(total=models.Sum('amount'))['total'] or 0
    total_balance = total_income - total_expense
    
    # 计算本月收入和支出
    month_income = confirmed_bills(user).filter(bill_type='income', trade_time__range=(month_start, month_end)).aggregate(total=models.Sum('amount'))['total'] or 0
    month_expense = confirmed_bills(user).filter(bill_type='expense', trade_time__range=(month_start, month_end)).aggregate(total=models.Sum('amount'))['total'] or 0
    
    # 计算上月收入和支出
    last_month_income = confirmed_bills(user).filter(bill_type='income', trade_time__range=(last_month_start, last_month_end)).aggregate(total=models.Sum('amount'))['total'] or 0
    last_month_expense = confirmed_bills(user).filter(bill_type='expense', trade_time__range=(last_month_start, last_month_end)).aggregate(total=models.Sum('amount'))['total'] or 0
    
    # 计算余额变化
    last_month_balance = last_month_income - last_month_expense
    balance_change = total_balance - last_month_balance
    
    # 准备返回数据
    data = {
        'balance': total_balance,
        'balance_change': balance_change,
        'income': month_income,
        'expense': month_expense,
        'month_income': month_income,
        'month_expense': month_expense,
        'total_income': total_income,
        'total_expense': total_expense
    }
    
    return JsonResponse(data)


