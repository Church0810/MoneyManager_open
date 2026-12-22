from bills.models import BillRecord
from budget.models import Budget, BudgetAdjustment, SavingsGoal
from django.db.models import Sum, Count


class DataAnalyzer:
    """数据分析模块，用于提取用户消费模式和预算执行情况"""
    
    @staticmethod
    def get_expense_summary(user, start_date, end_date):
        """获取指定时间段的支出汇总"""
        bills = BillRecord.objects.filter(
            user=user,
            bill_type='expense',
            trade_time__range=(start_date, end_date),
            is_deleted=False
        )
        
        # 计算总支出
        total_expense = bills.aggregate(total=Sum('amount'))['total'] or 0
        total_expense = float(total_expense)
        
        # 按分类统计
        category_breakdown = bills.values('category').annotate(total=Sum('amount'))
        category_breakdown = {item['category']: float(item['total']) for item in category_breakdown}
        
        # 计算平均每日支出
        days = (end_date - start_date).days + 1
        average_daily_expense = float(total_expense) / days if days > 0 else 0
        
        # 计算每月趋势
        from django.db.models.functions import ExtractYear, ExtractMonth
        from django.db.models import F
        
        # 使用Django ORM的原生功能替代extra方法
        monthly_trend = bills.annotate(
            year=ExtractYear('trade_time'),
            month=ExtractMonth('trade_time')
        ).values('year', 'month').annotate(total=Sum('amount')).order_by('year', 'month')
        
        # 转换为YYYY-MM格式的字典
        monthly_trend_dict = {}
        for item in monthly_trend:
            year = item['year']
            month = item['month']
            month_key = f"{year:04d}-{month:02d}"
            monthly_trend_dict[month_key] = float(item['total'])
        
        monthly_trend = monthly_trend_dict
        
        return {
            'total_expense': total_expense,
            'category_breakdown': category_breakdown,
            'monthly_trend': monthly_trend,
            'average_daily_expense': average_daily_expense,
            'bill_count': bills.count()
        }
    
    @staticmethod
    def get_budget_execution(user, start_date, end_date):
        """获取预算执行情况"""
        try:
            from datetime import date
            today = date.today()
            
            budgets = Budget.objects.filter(
                user=user,
                start_date__lte=end_date,
                end_date__gte=start_date,
                is_active=True
            )
            
            execution_data = []
            # 只处理前10个预算，避免查询过多
            for budget in budgets[:10]:
                try:
                    # 检查预算是否有分类
                    if budget.category is None:
                        continue
                    
                    # 计算该预算期间的实际支出
                    actual_expense = BillRecord.objects.filter(
                        user=user,
                        bill_type='expense',
                        category=budget.category.code,  # 使用分类代码
                        trade_time__date__range=(budget.start_date, budget.end_date),
                        is_deleted=False
                    ).aggregate(total=Sum('amount'))['total'] or 0
                    
                    actual_expense = float(actual_expense)
                    budget_amount = float(budget.amount)
                    execution_rate = actual_expense / budget_amount if budget_amount > 0 else 0
                    
                    # 计算进度百分比（时间进度）
                    total_days = (budget.end_date - budget.start_date).days + 1
                    elapsed_days = (today - budget.start_date).days + 1
                    time_progress = min(max(elapsed_days / total_days, 0), 1) if total_days > 0 else 0
                    
                    # 风险预测：如果执行率超过时间进度，则存在风险
                    risk_level = 'low'
                    if execution_rate > 1:
                        risk_level = 'critical'  # 已超支
                    elif execution_rate > time_progress * 1.2:
                        risk_level = 'high'     # 支出过快
                    elif execution_rate > time_progress:
                        risk_level = 'medium'   # 略高于时间进度
                    
                    execution_data.append({
                        'budget_id': budget.id,
                        'name': budget.name,
                        'category': budget.category.name,
                        'category_code': budget.category.code,
                        'budget_amount': budget_amount,
                        'actual_expense': actual_expense,
                        'execution_rate': execution_rate,
                        'time_progress': time_progress,
                        'risk_level': risk_level,
                        'period': budget.period,
                        'days_left': (budget.end_date - today).days if budget.end_date >= today else 0
                    })
                except Exception as e:
                    print(f"处理预算 {budget.id} 时出错: {e}")
                    continue
            
            return execution_data
        except Exception as e:
            print(f"获取预算执行情况时出错: {e}")
            return []
    
    @staticmethod
    def get_income_summary(user, start_date, end_date):
        """获取指定时间段的收入汇总"""
        bills = BillRecord.objects.filter(
            user=user,
            bill_type='income',
            trade_time__range=(start_date, end_date),
            is_deleted=False
        )
        
        total_income = bills.aggregate(total=Sum('amount'))['total'] or 0
        total_income = float(total_income)
        
        category_breakdown = bills.values('category').annotate(total=Sum('amount'))
        category_breakdown = {item['category']: float(item['total']) for item in category_breakdown}
        
        return {
            'total_income': total_income,
            'category_breakdown': category_breakdown,
            'income_count': bills.count()
        }
    
    @staticmethod
    def identify_spending_patterns(user, months=3, start_date=None, end_date=None):
        """识别用户消费模式"""
        try:
            from datetime import datetime, timedelta
            
            # 如果提供了start_date和end_date，直接使用
            if start_date and end_date:
                pass
            else:
                # 否则使用当前时间往前推指定月份
                end_date = datetime.now()
                start_date = end_date - timedelta(days=months * 30)
            
            # 获取这段时间的支出数据
            bills = BillRecord.objects.filter(
                user=user,
                bill_type='expense',
                trade_time__range=(start_date, end_date),
                is_deleted=False
            )
            
            patterns = {
                'high_expense_categories': [],
                'daily_spending_median': 0,
                'frequent_expense_days': [],
                'average_transaction_amount': 0
            }
            
            # 计算高支出分类
            category_expenses = bills.values('category').annotate(total=Sum('amount')).order_by('-total')
            patterns['high_expense_categories'] = [
                {'category': item['category'], 'amount': float(item['total'])} 
                for item in category_expenses[:3]
            ]
            
            # 计算平均交易金额
            total_amount = bills.aggregate(total=Sum('amount'))['total'] or 0
            patterns['average_transaction_amount'] = float(total_amount) / bills.count() if bills.count() > 0 else 0
            
            return patterns
        except Exception as e:
            print(f"识别消费模式时出错: {e}")
            # 返回默认值，确保系统能正常运行
            return {
                'high_expense_categories': [],
                'daily_spending_median': 0,
                'frequent_expense_days': [],
                'average_transaction_amount': 0
            }
    
    @staticmethod
    def get_budget_recommendations(user):
        """获取基于历史数据的预算推荐金额"""
        from django.utils import timezone
        from datetime import timedelta
        from bills.models import ExpenseCategory
        
        categories = ExpenseCategory.objects.filter(user=user)
        three_months_ago = timezone.now().date() - timedelta(days=90)
        
        recommendations = {}
        for cat in categories:
            # 获取最近三个月的月均支出
            total_spent = BillRecord.objects.filter(
                user=user,
                bill_type='expense',
                category=cat.code,
                trade_time__date__gte=three_months_ago,
                is_deleted=False
            ).aggregate(total=Sum('amount'))['total'] or 0
            
            avg_monthly = float(total_spent) / 3
            
            # 获取上个月的支出作为对比
            last_month_start = (timezone.now().date().replace(day=1) - timedelta(days=1)).replace(day=1)
            last_month_end = timezone.now().date().replace(day=1) - timedelta(days=1)
            
            last_month_spent = BillRecord.objects.filter(
                user=user,
                bill_type='expense',
                category=cat.code,
                trade_time__date__range=(last_month_start, last_month_end),
                is_deleted=False
            ).aggregate(total=Sum('amount'))['total'] or 0
            last_month_spent = float(last_month_spent)
            
            # 策略：取平均值和上月支出的加权，并稍微下调（鼓励节省）
            if last_month_spent > 0:
                recommended = (avg_monthly * 0.4 + last_month_spent * 0.6) * 0.95
            else:
                recommended = avg_monthly * 0.95
                
            recommendations[cat.id] = {
                'name': cat.name,
                'avg_monthly': avg_monthly,
                'last_month_spent': last_month_spent,
                'recommended_amount': round(recommended, 2)
            }
            
        return recommendations

    @staticmethod
    def get_complete_financial_data(user, start_date, end_date, **filters):
        """获取用户完整的财务数据，用于API分析"""
        # 首先检查是否有未筛选的收支数据，这是判断has_data的关键
        unfiltered_bills = BillRecord.objects.filter(
            user=user,
            trade_time__range=(start_date, end_date),
            is_deleted=False
        )
        unfiltered_total_income = unfiltered_bills.filter(bill_type='income').aggregate(total=Sum('amount'))['total'] or 0
        unfiltered_total_expense = unfiltered_bills.filter(bill_type='expense').aggregate(total=Sum('amount'))['total'] or 0
        
        # 先计算has_data，确保即使后续步骤出错，也能正确返回
        has_data = len(unfiltered_bills) > 0 or unfiltered_total_income > 0 or unfiltered_total_expense > 0
        
        try:
            from datetime import datetime
            
            # 定义中文分类名称到数据库代码的映射
            CATEGORY_MAPPING = {
                # 支出分类映射
                '购物消费': 'shopping',
                '餐饮美食': 'food',
                '交通出行': 'transport',
                '生活缴费': 'utilities',
                '酒店旅游': 'hotel_travel',
                '娱乐休闲': 'entertainment',
                '医疗健康': 'medical',
                '教育缴费': 'education',
                '金融保险': 'finance_insurance',
                '转账还款': 'transfer_repayment',
                '二维码收款': 'scan_payment',
                '其他支出': 'other',
                # 收入分类映射
                '转账收款': 'transfer',
                '工资': 'salary',
                '奖金': 'bonus',
                '投资收益': 'investment_income',
                '红包收入': 'red_packet',
                '退款': 'refund',
                '其他收入': 'other_income'
            }
            
            # 提取筛选条件
            income_types = filters.get('income_types', [])
            expense_categories = filters.get('expense_categories', [])
            budget_types = filters.get('budget_types', [])
            budget_periods = filters.get('budget_periods', [])
            savings_periods = filters.get('savings_periods', [])
            
            # 将前端传递的中文分类名称转换为数据库中的英文代码
            mapped_income_types = []
            for income_type in income_types:
                mapped_type = CATEGORY_MAPPING.get(income_type, income_type)
                mapped_income_types.append(mapped_type)
            
            mapped_expense_categories = []
            for expense_cat in expense_categories:
                mapped_cat = CATEGORY_MAPPING.get(expense_cat, expense_cat)
                mapped_expense_categories.append(mapped_cat)
            
            # 获取所有账单记录，应用筛选条件
            all_bills = BillRecord.objects.filter(
                user=user,
                trade_time__range=(start_date, end_date),
                is_deleted=False
            )
            
            # 应用收入类型或支出类别筛选，避免矛盾条件
            from django.db.models import Q
            if mapped_income_types and mapped_expense_categories:
                # 如果同时选择了收入类型和支出类别，使用OR条件
                all_bills = all_bills.filter(
                    Q(bill_type='income', category__in=mapped_income_types) |
                    Q(bill_type='expense', category__in=mapped_expense_categories)
                )
            elif mapped_income_types:
                # 只选择了收入类型
                all_bills = all_bills.filter(bill_type='income', category__in=mapped_income_types)
            elif mapped_expense_categories:
                # 只选择了支出类别
                all_bills = all_bills.filter(bill_type='expense', category__in=mapped_expense_categories)
            
            # 按交易时间降序排列
            all_bills = all_bills.order_by('-trade_time')
            
            # 将账单记录转换为字典列表，包含所有字段
            bills_data = []
            for bill in all_bills:
                bills_data.append({
                    'id': bill.id,
                    'trade_time': bill.trade_time.isoformat(),
                    'bill_type': bill.bill_type,
                    'amount': float(bill.amount),
                    'category': bill.category,
                    'sub_category': bill.sub_category,
                    'counterparty': bill.counterparty,
                    'product_desc': bill.product_desc,
                    'payment_method': bill.payment_method,
                    'status': bill.status,
                    'source_platform': bill.source_platform,
                    'record_type': bill.record_type,
                    'tags': bill.tags,
                    'description': bill.description,
                    'location': bill.location,
                    'wechat_transaction_id': bill.wechat_transaction_id,
                    'wechat_merchant_id': bill.wechat_merchant_id,
                    'alipay_transaction_id': bill.alipay_transaction_id,
                    'alipay_merchant_id': bill.alipay_merchant_id,
                    'data_hash': bill.data_hash,
                    'created_at': bill.created_at.isoformat(),
                    'updated_at': bill.updated_at.isoformat(),
                })
            
            # 获取所有预算信息
            budgets = Budget.objects.filter(
                user=user,
                start_date__lte=end_date,
                end_date__gte=start_date
            )
            
            budgets_data = []
            for budget in budgets:
                try:
                    # 获取该预算的调整记录
                    adjustments = BudgetAdjustment.objects.filter(budget=budget)
                    adjustment_data = [{
                        'id': adj.id,
                        'adjust_amount': float(adj.adjust_amount),
                        'adjust_type': adj.adjust_type,
                        'reason': adj.reason,
                        'adjusted_by': adj.adjusted_by.username if adj.adjusted_by else None,
                        'adjusted_at': adj.adjusted_at.isoformat()
                    } for adj in adjustments]
                    
                    budgets_data.append({
                        'id': budget.id,
                        'name': budget.name,
                        'amount': float(budget.amount),
                        'category': budget.category.code if budget.category else None,
                        'category_name': budget.category.name if budget.category else None,
                        'period': budget.period,
                        'start_date': budget.start_date.isoformat(),
                        'end_date': budget.end_date.isoformat(),
                        'is_active': budget.is_active,
                        'created_at': budget.created_at.isoformat(),
                        'updated_at': budget.updated_at.isoformat(),
                        'adjustments': adjustment_data
                    })
                except Exception as e:
                    print(f"处理预算 {budget.id} 时出错: {e}")
                    continue
            
            # 获取所有储蓄目标
            savings_goals = SavingsGoal.objects.filter(
                user=user,
                start_date__lte=end_date,
                end_date__gte=start_date
            )
            
            savings_data = []
            for goal in savings_goals:
                try:
                    savings_data.append({
                        'id': goal.id,
                        'name': goal.name,
                        'target_amount': float(goal.target_amount),
                        'current_amount': float(goal.current_amount),
                        'disposable_amount': float(goal.disposable_amount),
                        'category': goal.category.code if goal.category else None,
                        'category_name': goal.category.name if goal.category else None,
                        'period': goal.period,
                        'start_date': goal.start_date.isoformat(),
                        'end_date': goal.end_date.isoformat(),
                        'is_active': goal.is_active,
                        'created_at': goal.created_at.isoformat(),
                        'updated_at': goal.updated_at.isoformat(),
                        'progress': goal.get_progress()
                    })
                except Exception as e:
                    print(f"处理储蓄目标 {goal.id} 时出错: {e}")
                    continue
            
            # 获取收支汇总数据
            # 注意：这里需要根据筛选条件获取收支汇总
            # 先获取筛选后的账单
            filtered_expense_bills = all_bills.filter(bill_type='expense')
            filtered_income_bills = all_bills.filter(bill_type='income')
            
            # 计算筛选后的收支汇总
            total_expense = filtered_expense_bills.aggregate(total=Sum('amount'))['total'] or 0
            total_expense = float(total_expense)
            total_income = filtered_income_bills.aggregate(total=Sum('amount'))['total'] or 0
            total_income = float(total_income)
            
            # 按分类统计支出
            expense_category_breakdown = filtered_expense_bills.values('category').annotate(total=Sum('amount'))
            expense_category_breakdown = {item['category']: float(item['total']) for item in expense_category_breakdown}
            
            # 按分类统计收入
            income_category_breakdown = filtered_income_bills.values('category').annotate(total=Sum('amount'))
            income_category_breakdown = {item['category']: float(item['total']) for item in income_category_breakdown}
            
            # 构建收支汇总数据
            expense_summary = {
                'total_expense': total_expense,
                'category_breakdown': expense_category_breakdown,
                'monthly_trend': {},
                'average_daily_expense': 0,
                'bill_count': filtered_expense_bills.count()
            }
            
            income_summary = {
                'total_income': total_income,
                'category_breakdown': income_category_breakdown,
                'income_count': filtered_income_bills.count()
            }
            
            # 获取预算执行情况和消费模式
            budget_execution = DataAnalyzer.get_budget_execution(user, start_date, end_date)
            spending_patterns = DataAnalyzer.identify_spending_patterns(user, start_date=start_date, end_date=end_date)
            
            # 计算总体财务状况
            net_savings = total_income - total_expense
            
            # 返回完整的财务数据，包含has_data标识
            return {
                'user_id': user.id,
                'username': user.username,
                'has_data': has_data,
                'time_range': {
                    'start_date': start_date.isoformat(),
                    'end_date': end_date.isoformat()
                },
                'summary': {
                    'total_income': float(total_income),
                    'total_expense': float(total_expense),
                    'net_savings': float(net_savings),
                    'bill_count': len(bills_data),
                    'budget_count': len(budgets_data),
                    'savings_goal_count': len(savings_data)
                },
                'income_summary': income_summary,
                'expense_summary': expense_summary,
                'budget_execution': budget_execution,
                'spending_patterns': spending_patterns,
                'detailed_data': {
                    'bills': bills_data,
                    'budgets': budgets_data,
                    'savings_goals': savings_data
                }
            }
        except Exception as e:
            print(f"获取完整财务数据时出错: {e}")
            # 发生异常时，仍然返回has_data=True，因为我们已经确认有数据
            return {
                'error': str(e),
                'data': None,
                'has_data': has_data
            }