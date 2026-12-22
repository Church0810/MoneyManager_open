from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.http import Http404, JsonResponse
from django.views.decorators.http import require_POST
from django.db.models import Sum, Count, Q
from django.db.models.functions import TruncDate, TruncMonth, TruncWeek, ExtractHour
from django.utils import timezone
from django.utils.encoding import escape_uri_path
from datetime import datetime, timedelta
import json
import logging
import io
import pandas as pd
from django.conf import settings

from bills.models import BillRecord, IncomeCategory, ExpenseCategory, NeutralCategory
from ai_assistant.services import classifier, forecast
from ai_assistant.services.llm_client import LLMUnavailable
from bills.selectors import confirmed_bills, visible_bills, expense_qs, income_qs
from core.forms import DateRangeFilter
from bills.services.default_categories import CATEGORY_MODELS
from decimal import Decimal
from smart_suggestions.services.suggestion_engine import SuggestionEngine

logger = logging.getLogger(__name__)


def _report_summary(bills, start_datetime, end_datetime, bill_type):
    bills = bills.filter(trade_time__range=(start_datetime, end_datetime))
    return {
        'total_' + bill_type: float(bills.aggregate(total=Sum('amount'))['total'] or 0),
        'category_breakdown': {
            item['category']: float(item['total'])
            for item in bills.order_by().values('category').annotate(total=Sum('amount'))
        },
    }


def _calculate_dashboard_totals(user, start_datetime, end_datetime):
    """
    内部辅助函数：计算仪表盘核心统计指标 (统一口径)
    """
    valid_status_q = ~Q(status__in=['交易失败', '支付失败', '已退款', '已注销'])
    
    # 1. 基础收支统计 (排除中性交易)
    income_total = income_qs(user).filter(
        user=user, bill_type='income', trade_time__range=(start_datetime, end_datetime)
    ).filter(valid_status_q).aggregate(total=Sum('amount'))['total'] or 0
    
    expense_total = expense_qs(user).filter(
        user=user, bill_type='expense', trade_time__range=(start_datetime, end_datetime)
    ).filter(valid_status_q).aggregate(total=Sum('amount'))['total'] or 0
    
    income_f = float(income_total)
    expense_f = float(expense_total)
    
    # 2. 卡片余额 (线上/线下) - 统一口径：仅计入有效收支，排除中性转账
    online_payment_methods = ['alipay', 'wechat', 'huabei']
    offline_payment_methods = ['cash', 'bank_card', 'credit_card', 'transfer']
    
    online_total = Decimal('0.00')
    offline_total = Decimal('0.00')
    
    # 获取有效记录并按支付渠道汇总
    records = confirmed_bills(user).filter(
        user=user, 
        bill_type__in=['income', 'expense'], # 核心：统计卡片只看收支
        trade_time__range=(start_datetime, end_datetime)
    ).filter(valid_status_q)
    
    for record in records:
        if record.payment_method:
            amt = record.amount
            val = amt if record.bill_type == 'income' else -amt
            if record.payment_method in online_payment_methods:
                online_total += val
            elif record.payment_method in offline_payment_methods:
                offline_total += val
                
    # 3. 财务健康度计算
    savings = max(income_f - expense_f, 0)
    total_flow = savings + expense_f
    
    if total_flow > 0:
        savings_rate = round((savings / total_flow) * 100, 2)
        debt_rate = round((expense_f / total_flow) * 100, 2)
    else:
        savings_rate = 0
        debt_rate = 0
        
    # 评价等级
    if savings_rate >= 50 and debt_rate <= 15:
        status, color = '极佳', '#43e97b'
    elif savings_rate >= 40 and debt_rate <= 20:
        status, color = '优秀', '#66d97e'
    elif savings_rate >= 35 and debt_rate <= 25:
        status, color = '很好', '#72dd83'
    elif (savings_rate >= 25 and debt_rate <= 35) or (savings_rate >= 0 and debt_rate == 0):
        status, color = '良好', '#72ccff'
    elif (savings_rate >= 15 and debt_rate <= 45) or (savings_rate >= -5 and debt_rate == 0):
        status, color = '稳定', '#9fd3ff'
    elif (savings_rate >= 10 and debt_rate <= 50) or (savings_rate >= -8 and debt_rate == 0):
        status, color = '中等', '#ffd43b'
    elif (savings_rate >= 5 and debt_rate <= 60) or (savings_rate >= -10 and debt_rate == 0):
        status, color = '尚可', '#ffde61'
    elif (savings_rate >= 0 and debt_rate <= 70) or (savings_rate >= -15 and debt_rate == 0):
        status, color = '一般', '#ffa500'
    elif (savings_rate >= -10 and debt_rate <= 80) or (savings_rate >= -20 and debt_rate == 0):
        status, color = '较差', '#ff8c42'
    else:
        status, color = '很差', '#fa709a'
        
    return {
        'online_total': float(online_total),
        'offline_total': float(offline_total),
        'income_total': income_f,
        'total_expense': expense_f,
        'financial_status': status,
        'financial_status_color': color,
        'savings_rate': savings_rate,
        'debt_rate': debt_rate
    }


@login_required
def analytics_dashboard(request):
    """
    统计分析首页
    """
    user = request.user
    now = datetime.now()

    # 获取日期范围或快速选择参数
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    quick_range = request.GET.get('quick_range')
    selected_category = request.GET.get('category')
    selected_bill_type = request.GET.get('bill_type')
    # 处理payment_type参数，确保空字符串被视为None
    selected_payment_type = request.GET.get('payment_type')
    if selected_payment_type == '':
        selected_payment_type = None
    # 处理快速时间范围
    if quick_range:
        # 根据快速范围设置日期
        if quick_range == 'today':
            start_date = now.strftime('%Y-%m-%d')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'yesterday':
            yesterday = now - timedelta(days=1)
            start_date = yesterday.strftime('%Y-%m-%d')
            end_date = yesterday.strftime('%Y-%m-%d')
        elif quick_range == 'this_week':
            # 计算本周一
            monday = now - timedelta(days=now.weekday())
            start_date = monday.strftime('%Y-%m-%d')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'last_week':
            # 计算上周
            last_week = now - timedelta(days=now.weekday() + 7)
            start_date = last_week.strftime('%Y-%m-%d')
            end_date = (now - timedelta(days=now.weekday() + 1)).strftime('%Y-%m-%d')
        elif quick_range == 'this_month':
            # 本月
            start_date = now.strftime('%Y-%m-01')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'last_month':
            # 上月
            first_day_current_month = datetime(now.year, now.month, 1)
            last_day_last_month = first_day_current_month - timedelta(days=1)
            start_date = datetime(last_day_last_month.year, last_day_last_month.month, 1).strftime('%Y-%m-%d')
            end_date = last_day_last_month.strftime('%Y-%m-%d')
        elif quick_range == 'this_year':
            # 今年
            start_date = now.strftime('%Y-01-01')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'last_3_months':
            # 近3个月
            three_months_ago = now - timedelta(days=90)
            start_date = three_months_ago.strftime('%Y-%m-%d')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'last_6_months':
            # 近6个月
            six_months_ago = now - timedelta(days=180)
            start_date = six_months_ago.strftime('%Y-%m-%d')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'last_year':
            # 近一年
            one_year_ago = now - timedelta(days=365)
            start_date = one_year_ago.strftime('%Y-%m-%d')
            end_date = now.strftime('%Y-%m-%d')
    else:
        # 没有快速选择，使用默认值（本月的第一天至当天）
        if not start_date:
            start_date = now.strftime('%Y-%m-01')
        if not end_date:
            end_date = now.strftime('%Y-%m-%d')

    # 转换为日期对象，支持多种格式
    def parse_date(date_str):
        """解析多种格式的日期字符串"""
        for fmt in ['%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d']:
            try:
                return datetime.strptime(date_str, fmt)
            except ValueError:
                continue
        # 如果所有格式都失败，返回默认日期
        return now
    
    start_date_obj = parse_date(start_date)
    end_date_obj = parse_date(end_date)

    # 转换为datetime对象以便查询
    start_datetime = datetime.combine(start_date_obj, datetime.min.time())
    end_datetime = datetime.combine(end_date_obj, datetime.max.time())

    # 使用统一函数计算核心指标
    dashboard_data = _calculate_dashboard_totals(user, start_datetime, end_datetime)
    
    income = dashboard_data['income_total']
    expense = dashboard_data['total_expense']
    online_total = dashboard_data['online_total']
    offline_total = dashboard_data['offline_total']
    financial_status = dashboard_data['financial_status']
    financial_status_color = dashboard_data['financial_status_color']
    savings_rate = dashboard_data['savings_rate']
    debt_rate = dashboard_data['debt_rate']
    
    # 余额变化
    balance_change = round(income - expense, 2)
    month_income = income
    month_expense = expense

    # 有效交易的过滤条件 (用于后续图表查询)
    valid_status_q = ~Q(status__in=['交易失败', '支付失败', '已退款', '已注销'])

    # 1. 收入支出对比图表
    # 按天分组统计 - 使用Django内置的TruncDate函数确保跨数据库兼容性
    
    day_data = confirmed_bills(user).filter(
        user=user,
        trade_time__range=(start_datetime, end_datetime)
    ).filter(valid_status_q).annotate(
        day=TruncDate('trade_time')  # 使用Django内置函数，确保跨数据库兼容
    ).values('day').annotate(
        income=Sum('amount', filter=models.Q(bill_type='income')),
        expense=Sum('amount', filter=models.Q(bill_type='expense'))
    ).order_by('day')

    # 构建收入支出对比数据
    income_expense_data = {
        'labels': [],
        'income_values': [],
        'expense_values': []
    }

    # 初始化日期范围列表
    current_date = start_date_obj
    date_list = []
    while current_date <= end_date_obj:
        date_list.append(current_date.strftime('%Y-%m-%d'))
        current_date += timedelta(days=1)

    # 初始化日期数据映射 - 将日期对象转换为字符串格式
    day_data_map = {item['day'].strftime('%Y-%m-%d'): {
        'income': float(item['income']) if item['income'] else 0,
        'expense': float(item['expense']) if item['expense'] else 0
    } for item in day_data}

    # 填充数据，确保每个日期都有值
    for date in date_list:
        income_expense_data['labels'].append(date)
        data = day_data_map.get(date, {'income': 0, 'expense': 0})
        income_expense_data['income_values'].append(data['income'])
        income_expense_data['expense_values'].append(data['expense'])

    # 2. 支出分类占比
    # 按照用户要求的8个大类进行归类
    # 1. 定义大类及其包含的原始分类代码
    virtual_categories = {
        'income': {'name': '收益', 'codes': ['salary', 'bonus', 'investment_income', 'red_packet', 'refund', 'other_income', 'transfer'], 'type': ['income']},
        'shopping': {'name': '购物', 'codes': ['shopping'], 'type': ['expense']},
        'entertainment': {'name': '娱乐', 'codes': ['entertainment', 'hotel_travel'], 'type': ['expense']},
        'education': {'name': '教育', 'codes': ['education'], 'type': ['expense']},
        'food': {'name': '餐饮', 'codes': ['餐饮', 'food'], 'type': ['expense']},
        'services': {'name': '服务', 'codes': ['utilities', 'medical', 'finance_insurance', 'transport', 'investment_allocation'], 'type': ['expense', 'neutral']},
        'transfer': {'name': '转账', 'codes': ['transfer_repayment', 'internal_transfer', 'credit_card_repayment', 'loan_repayment'], 'type': ['expense', 'neutral']},
        'other': {'name': '其他', 'codes': ['other', 'scan_payment', 'reimbursement_advance', 'other_neutral'], 'type': ['expense', 'neutral']}
    }

    # 处理筛选
    if selected_category:
        # 如果是虚拟分类筛选
        if selected_category in virtual_categories:
            v_cat = virtual_categories[selected_category]
            if isinstance(v_cat['type'], list):
                bill_query = Q(user=user, bill_type__in=v_cat['type'], category__in=v_cat['codes'])
            else:
                bill_query = Q(user=user, bill_type=v_cat['type'], category__in=v_cat['codes'])
        else:
            # 普通分类筛选
            bill_query = Q(user=user, category=selected_category)
    else:
        bill_query = Q(user=user)

    # 计算 8 个大类的总额
    virtual_category_totals = []
    for key, v_cat in virtual_categories.items():
        query_params = {
            'user': user,
            'category__in': v_cat['codes'],
            'trade_time__range': (start_datetime, end_datetime)
        }
        if isinstance(v_cat['type'], list):
            query_params['bill_type__in'] = v_cat['type']
        else:
            query_params['bill_type'] = v_cat['type']
            
        category_bills = income_qs(user) if key == 'income' else expense_qs(user)
        total = category_bills.filter(**query_params).filter(valid_status_q).aggregate(total=Sum('amount'))['total'] or 0
        virtual_category_totals.append({
            'key': key,
            'name': v_cat['name'],
            'total': float(total)
        })

    # 自定义/历史分类未映射到现有导航组时，仍计入“其他”支出，保持占比完整。
    mapped_codes = {
        code for key, category in virtual_categories.items() if key != 'income'
        for code in category['codes']
    }
    ungrouped = expense_qs(user).filter(
        trade_time__range=(start_datetime, end_datetime)
    ).filter(valid_status_q).exclude(category__in=mapped_codes).aggregate(total=Sum('amount'))['total'] or 0
    virtual_category_totals[-1]['total'] += float(ungrouped)

    # 支出占比仅使用支出数据；八个导航分类仍用于明细筛选。
    expense_category_labels = [v['name'] for v in virtual_category_totals if v['key'] != 'income']
    expense_category_values = [v['total'] for v in virtual_category_totals if v['key'] != 'income']
    
    # 保留模板变量契约，饼图和中心金额使用相同支出口径。
    all_category_labels = expense_category_labels
    all_category_values = expense_category_values

    # 3. 收入类型数据
    income_type_data = income_qs(user).filter(
        user=user,
        bill_type='income',
        trade_time__range=(start_datetime, end_datetime)
    ).filter(valid_status_q).values('category').annotate(
        total=Sum('amount')
    ).order_by('-total')

    # 构建收入类型数据
    income_type_labels = []
    income_type_values = []
    for item in income_type_data:
        # 获取分类显示名称
        category_display = dict(BillRecord.CATEGORY_CHOICES).get(item['category'], '其他')
        income_type_labels.append(category_display)
        income_type_values.append(float(item['total']))

    # 4. 消费趋势图 - 按类别分组
    # 获取所有支出类别（确保显示所有支出分类，即使没有数据）
    all_expense_categories = {
        'shopping': '购物消费',
        'food': '餐饮美食',
        'transport': '交通出行',
        'utilities': '生活缴费',
        'hotel_travel': '酒店旅游',
        'entertainment': '娱乐休闲',
        'medical': '医疗健康',
        'education': '教育缴费',
        'finance_insurance': '金融保险',
        'transfer_repayment': '转账还款',
        'scan_payment': '二维码收款',
        'other': '其他'
    }
    
    # 构建消费趋势数据
    category_trend_data = {
        'labels': date_list,
        'datasets': []
    }

    # 颜色配置
    colors = [
        'rgba(255, 99, 132, 1)',
        'rgba(54, 162, 235, 1)',
        'rgba(255, 206, 86, 1)',
        'rgba(75, 192, 192, 1)',
        'rgba(255, 182, 193, 1)',
        'rgba(255, 159, 64, 1)',
        'rgba(67, 233, 123, 1)',
        'rgba(102, 126, 234, 1)',
        'rgba(79, 172, 254, 1)',
        'rgba(250, 112, 154, 1)',
        'rgba(254, 225, 64, 1)',
        'rgba(255, 0, 0, 1.0)'  # 其他类别：使用完全不透明的鲜艳红色，确保醒目
    ]

    # 遍历所有支出分类，确保每个分类都显示在图表中
    for i, (category_code, category_name) in enumerate(all_expense_categories.items()):
        # 获取该类别的每日支出数据 - 使用Django内置的TruncDate函数确保跨数据库兼容性
        category_day_data = expense_qs(user).filter(
            user=user,
            bill_type='expense',
            category=category_code,
            trade_time__range=(start_datetime, end_datetime)
        ).filter(valid_status_q).annotate(
            day=TruncDate('trade_time')  # 使用Django内置函数，确保跨数据库兼容
        ).values('day').annotate(
            total=Sum('amount')
        ).order_by('day')

        # 构建类别数据映射 - 将日期对象转换为字符串格式
        category_day_data_map = {item['day'].strftime('%Y-%m-%d'): float(item['total']) if item['total'] else 0 for item in category_day_data}

        # 填充每日数据
        category_values = [category_day_data_map.get(date, 0) for date in date_list]

        # 即使没有数据也添加到数据集，确保所有分类都显示
        category_trend_data['datasets'].append({
            'label': category_name,
            'data': category_values,
            'borderColor': colors[i % len(colors)],
            'backgroundColor': colors[i % len(colors)].replace('1)', '0.1)'),
            'tension': 0.1
        })

    # 5. 支付方式分布（雷达图）
    # 定义支付方式映射
    payment_channel_map = {
        'wechat': 'wechat',
        'alipay': 'alipay',
        'huabei': 'huabei',
        'cash': 'cash',
        'bank_card': 'bank_card',
        'credit_card': 'credit_card',
        'transfer': 'transfer',
        'other': 'other',
    }
    
    payment_method_data = expense_qs(user).filter(
        user=user,
        bill_type='expense',
        trade_time__range=(start_datetime, end_datetime),
        payment_method__isnull=False  # 只包含有支付方式的记录
    ).filter(valid_status_q).values('payment_method').annotate(
        total_amount=Sum('amount'),
        count=Count('id')
    ).order_by('-total_amount')

    # 将查询结果转换为字典，便于查找，并进行支付方式映射
    mapped_payment_method_dict = {}
    for code in [item[0] for item in BillRecord.PAYMENT_METHOD_CHOICES]:
        mapped_payment_method_dict[code] = 0
    
    for item in payment_method_data:
        original_method = item['payment_method']
        if original_method:
            # 映射到系统支付方式代码
            mapped_method = payment_channel_map.get(original_method, 'other')
            # 累加金额
            amount = float(item['total_amount']) if item['total_amount'] else 0
            mapped_payment_method_dict[mapped_method] += amount
    
    # 创建支付方式代码到显示名称的映射
    payment_method_map = dict(BillRecord.PAYMENT_METHOD_CHOICES)
    
    # 准备雷达图数据
    payment_method_labels = []
    payment_method_amounts = []
    
    # 遍历定义的支付方式，获取对应金额
    for code, display_name in BillRecord.PAYMENT_METHOD_CHOICES:
        payment_method_labels.append(display_name)
        payment_method_amounts.append(mapped_payment_method_dict.get(code, 0))

    # 6. 收入类型图表数据
    # 定义所有需要显示的收入分类（按照要求的7个分类）
    all_income_categories = [
        '转账收款',
        '工资',
        '奖金',
        '投资收益',
        '红包收入',
        '退款',
        '其他收入'
    ]
    
    # 只显示收入相关分类，将支出分类映射到收入分类
    income_category_map = {
        # 真正的收入分类
        'transfer': '转账收款',  # 转账收款
        'salary': '工资',  # 工资
        'bonus': '奖金',  # 奖金
        'investment_income': '投资收益',  # 投资收益
        'red_packet': '红包收入',  # 红包收入
        'refund': '退款',  # 退款
        'other_income': '其他收入',  # 其他收入
        'investment': '投资收益',  # 投资理财收入归为投资收益
        'other': '其他收入',  # 其他收入归为其他收入
        # 将支出分类的收入记录映射到合适的收入分类
        'food': '其他收入',  # 餐饮美食是支出分类，收入记录归为其他收入
        'shopping': '其他收入',  # 购物是支出分类，收入记录归为其他收入
        'transport': '其他收入',  # 交通出行是支出分类，收入记录归为其他收入
        'entertainment': '其他收入',  # 娱乐旅游是支出分类，收入记录归为其他收入
        'daily': '其他收入',  # 生活日用是支出分类，收入记录归为其他收入
        'education': '其他收入',  # 教育学习是支出分类，收入记录归为其他收入
        'medical': '其他收入',  # 医疗健康是支出分类，收入记录归为其他收入
    }

    income_type_data = income_qs(user).filter(
        user=user,
        bill_type='income',
        trade_time__range=(start_datetime, end_datetime)
    ).filter(valid_status_q).values('category').annotate(
        total=models.Sum('amount')
    ).order_by('-total')

    # 合并相同分类的收入数据
    merged_income_data = {}
    for item in income_type_data:
        # 获取收入分类名称
        category_display = income_category_map.get(item['category'], '其他小额零星')
        category_display = str(category_display)
        amount = float(item['total']) if item['total'] is not None else 0
        
        # 合并相同分类的数据
        if category_display in merged_income_data:
            merged_income_data[category_display] += amount
        else:
            merged_income_data[category_display] = amount
    
    # 确保所有收入分类都显示，没有数据的分类显示为0
    income_type_labels = all_income_categories
    income_type_values = []
    for category in all_income_categories:
        income_type_values.append(merged_income_data.get(category, 0))

    # 7. 财务健康指数计算
    # 重新定义：储蓄率和负债率总和为100%
    # 储蓄率 = 储蓄 / (储蓄 + 支出) * 100
    # 负债率 = 支出 / (储蓄 + 支出) * 100
    # 其中：储蓄 = max(收入 - 支出, 0)
    
    savings = max(income - expense, 0)
    total = savings + expense
    
    if total > 0:
        savings_rate = round((savings / total) * 100, 2)
        debt_rate = round((expense / total) * 100, 2)
    else:
        savings_rate = 0
        debt_rate = 0
    
    # 整体财务状况评价 - 综合考虑储蓄率和负债率，细分为10个等级
    if savings_rate >= 50 and debt_rate <= 15:
        financial_status = '极佳'
        financial_status_color = '#43e97b'  # 深绿色
    elif savings_rate >= 40 and debt_rate <= 20:
        financial_status = '优秀'
        financial_status_color = '#66d97e'  # 浅绿色
    elif savings_rate >= 35 and debt_rate <= 25:
        financial_status = '很好'
        financial_status_color = '#72dd83'  # 淡绿色
    elif (savings_rate >= 25 and debt_rate <= 35) or (savings_rate >= 0 and debt_rate == 0):
        financial_status = '良好'
        financial_status_color = '#72ccff'  # 蓝色
    elif (savings_rate >= 15 and debt_rate <= 45) or (savings_rate >= -5 and debt_rate == 0):
        financial_status = '稳定'
        financial_status_color = '#9fd3ff'  # 淡蓝色
    elif (savings_rate >= 10 and debt_rate <= 50) or (savings_rate >= -8 and debt_rate == 0):
        financial_status = '中等'
        financial_status_color = '#ffd43b'  # 黄色
    elif (savings_rate >= 5 and debt_rate <= 60) or (savings_rate >= -10 and debt_rate == 0):
        financial_status = '尚可'
        financial_status_color = '#ffde61'  # 浅黄色
    elif (savings_rate >= 0 and debt_rate <= 70) or (savings_rate >= -15 and debt_rate == 0):
        financial_status = '一般'
        financial_status_color = '#ffa500'  # 橙色
    elif (savings_rate >= -10 and debt_rate <= 80) or (savings_rate >= -20 and debt_rate == 0):
        financial_status = '较差'
        financial_status_color = '#ff8c42'  # 深橙色
    else:
        financial_status = '很差'
        financial_status_color = '#fa709a'  # 红色

    # 8. 最近导入的账单记录（支持日期范围过滤和支付类型过滤）
    # 获取账单搜索的日期范围
    bill_start_date = request.GET.get('bill_start_date')
    bill_end_date = request.GET.get('bill_end_date')
    
    # 重新构建 all_bills 查询以包含时间范围（如果用户没指定具体的 bill_start_date）
    final_bill_query = bill_query
    if not (bill_start_date or bill_end_date):
        # 如果没有指定具体的账单搜索范围，默认使用 dashboard 的时间范围
        final_bill_query &= Q(trade_time__range=(start_datetime, end_datetime))
    elif bill_start_date or bill_end_date:
        # 解析日期格式
        def parse_bill_date(date_str):
            if not date_str:
                return None
            for fmt in ['%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d']:
                try:
                    return datetime.strptime(date_str, fmt)
                except ValueError:
                    continue
            return None
        
        # 获取开始和结束日期
        bill_start = parse_bill_date(bill_start_date)
        bill_end = parse_bill_date(bill_end_date)
        
        # 添加日期过滤条件
        if bill_start:
            final_bill_query &= Q(trade_time__gte=bill_start.replace(hour=0, minute=0, second=0))
        if bill_end:
            final_bill_query &= Q(trade_time__lte=bill_end.replace(hour=23, minute=59, second=59))
    
    if selected_bill_type:
        final_bill_query &= Q(bill_type=selected_bill_type)
    if request.GET.get('source_platform') or request.GET.get('source'):
        final_bill_query &= Q(source_platform=request.GET.get('source_platform') or request.GET.get('source'))

    # 执行查询，获取所有符合条件的数据
    all_bills = confirmed_bills(user).filter(final_bill_query).order_by('-trade_time')
    
    # 根据支付类型过滤
    if selected_payment_type:
        filtered_bills = []
        online_payment_methods = ['alipay', 'wechat', 'huabei']
        offline_payment_methods = ['cash', 'bank_card', 'credit_card', 'transfer']
        
        for bill in all_bills:
            payment_method = bill.payment_method
            if payment_method:
                mapped_method = payment_channel_map.get(payment_method, 'other')
                if selected_payment_type == 'online' and mapped_method in online_payment_methods:
                    filtered_bills.append(bill)
                elif selected_payment_type == 'offline' and mapped_method in offline_payment_methods:
                    filtered_bills.append(bill)
        
        recent_imports_data = filtered_bills
    else:
        recent_imports_data = all_bills

    # 构建清除过滤器后的URL参数
    clear_filter_params = request.GET.copy()
    # 清除分类和账单类型过滤器
    clear_filter_params.pop('category', None)
    clear_filter_params.pop('bill_type', None)
    clear_filter_url = f"{reverse('analytics:dashboard')}{'?' + clear_filter_params.urlencode() if clear_filter_params else ''}"

    # 准备上下文数据
    context = {
        'start_date': start_date,
        'end_date': end_date,
        'balance_change': balance_change,
        'month_income': month_income,
        'month_expense': month_expense,
        'income_expense_data': json.dumps(income_expense_data),
        'expense_category_labels': json.dumps(expense_category_labels),
        'expense_category_values': json.dumps(expense_category_values),
        'all_category_labels': json.dumps(all_category_labels),
        'all_category_values': json.dumps(all_category_values),
        'virtual_category_totals': virtual_category_totals,
        'income_type_labels': json.dumps(income_type_labels),
        'income_type_values': json.dumps(income_type_values),
        'payment_method_labels': json.dumps(payment_method_labels),
        'payment_method_amounts': json.dumps(payment_method_amounts),
        'category_trend_data': json.dumps(category_trend_data),
        'financial_status': financial_status,
        'financial_status_color': financial_status_color,
        'savings_rate': savings_rate,
        'debt_rate': debt_rate,
        'recent_imports_data': recent_imports_data,
        'selected_category': selected_category,
        'selected_bill_type': selected_bill_type,
        'selected_payment_type': selected_payment_type,  # 将selected_payment_type传递给模板
        'total_expense': expense,
        'quick_range': quick_range or 'this_month',
        'online_payment_total': online_total,
        'offline_payment_total': offline_total,
        'neutral_bills': confirmed_bills(user).filter(bill_type='neutral', trade_time__range=(start_datetime, end_datetime)),
        'clear_filter_url': clear_filter_url  # 传递清除过滤器后的URL
    }

    # 处理导出数据请求
    action = request.GET.get('action')
    if action == 'export':
        from django.http import HttpResponse
        
        # 1. 准备明细账单数据
        data_list = []
        for bill in recent_imports_data:
            data_list.append({
                '交易时间': bill.trade_time.strftime('%Y-%m-%d %H:%M:%S'),
                '收支类型': '收入' if bill.bill_type == 'income' else ('支出' if bill.bill_type == 'expense' else '其他'),
                '交易分类': bill.get_category_display_name(),
                '交易对方': bill.counterparty or '-',
                '商品说明': bill.product_desc or '-',
                '金额': float(bill.amount),
                '支付方式': bill.get_payment_method_display() or '-',
                '当前状态': bill.status or '成功',
                '备注': bill.description or '-'
            })
        df_detail = pd.DataFrame(data_list)
        if df_detail.empty:
            df_detail = pd.DataFrame(columns=['交易时间', '收支类型', '交易分类', '交易对方', '商品说明', '金额', '支付方式', '当前状态', '备注'])

        # 2. 准备财务概览数据
        summary_data = [
            ['财务分析报告摘要', ''],
            ['统计周期', f"{start_date} 至 {end_date}"],
            ['导出时间', datetime.now().strftime('%Y-%m-%d %H:%M:%S')],
            ['', ''],
            ['核心指标', '金额 (元)'],
            ['总收入', float(income)],
            ['总支出', float(expense)],
            ['净收支 (结余)', float(income - expense)],
            ['线上支付总额', float(online_total)],
            ['线下支付总额', float(offline_total)],
            ['', ''],
            ['财务健康度', '评分/比例'],
            ['状况评价', financial_status],
            ['储蓄率', f"{savings_rate}%"],
            ['负债率', f"{debt_rate}%"],
            ['', ''],
            ['分析结论与建议', '内容'],
        ]
        
        # 3. 智能分析结论建议
        conclusions = []
        if expense > income and income > 0:
            conclusions.append(["⚠️ 警告", "本期支出超过收入，出现了入不敷出的情况，请关注财务安全。"])
        elif income > 0 and (expense / income) > 0.8:
            conclusions.append(["💡 提示", "本期支出占收入比例较高，储蓄空间较小。"])
        
        if debt_rate > 50:
            conclusions.append(["🚨 风险", "负债率超过50%，建议审视消费习惯，减少不必要开支。"])
        
        # 找到最大支出项
        expense_cats = [v for v in virtual_category_totals if v['key'] != 'income']
        if expense_cats:
            top_expense = max(expense_cats, key=lambda x: x['total'])
            if top_expense['total'] > 0:
                conclusions.append(["📊 洞察", f"本期最主要的支出分类是【{top_expense['name']}】，共计 ¥{top_expense['total']:.2f}。"])
        
        if not conclusions:
            conclusions.append(["✅ 评价", "财务状况表现平稳，请继续保持良好的记账习惯。"])
            
        for c in conclusions:
            summary_data.append(c)
            
        df_summary = pd.DataFrame(summary_data)

        # 4. 准备分类统计数据
        cat_list = []
        total_val = sum(item['total'] for item in virtual_category_totals if item['key'] != 'income')
        for item in virtual_category_totals:
            perc = (item['total'] / total_val * 100) if total_val > 0 and item['key'] != 'income' else 0
            cat_list.append({
                '分类名称': item['name'],
                '收支方向': '收入' if item['key'] == 'income' else '支出',
                '总金额': float(item['total']),
                '支出占比': f"{perc:.2f}%" if item['key'] != 'income' else '-'
            })
        df_cat = pd.DataFrame(cat_list)

        # 5. 写入 Excel
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df_summary.to_excel(writer, index=False, header=False, sheet_name='财务分析概览')
            df_cat.to_excel(writer, index=False, sheet_name='收支分类统计')
            df_detail.to_excel(writer, index=False, sheet_name='明细账单数据')
            
            # 简单的列宽调整
            for sheetname in writer.sheets:
                worksheet = writer.sheets[sheetname]
                for col in worksheet.columns:
                    max_length = 0
                    column = col[0].column_letter
                    for cell in col:
                        try:
                            if len(str(cell.value)) > max_length:
                                max_length = len(str(cell.value))
                        except:
                            pass
                    adjusted_width = (max_length + 2) * 1.2
                    worksheet.column_dimensions[column].width = min(adjusted_width, 50)
        
        output.seek(0)
        filename = f"财务分析报告_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        
        response = HttpResponse(
            output.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = f'attachment; filename="{escape_uri_path(filename)}"'
        return response
    
    # 添加日期范围到上下文
    context['start_date'] = start_date
    context['end_date'] = end_date
    
    context['spending_forecast'] = forecast.spending_forecast(user)
    if request.method == 'POST' and request.POST.get('forecast_action') == 'explain':
        status = forecast.interpretation_status(user, context['spending_forecast'])
        context['forecast_interpretation'] = forecast.explain_forecast(status)

    return render(request, 'analytics/dashboard.html', context)


@login_required
def overview(request):
    """
    概览仪表盘 - 重构版：包含真实健康评分、环比分析和AI建议
    """
    user = request.user
    now = datetime.now()

    # 1. 处理日期范围
    start_date_str = request.GET.get('custom_start_date')
    end_date_str = request.GET.get('custom_end_date')
    time_dimension = request.GET.get('time_dimension', 'month')

    def parse_date(date_str, default):
        if not date_str: return default
        for fmt in ['%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d']:
            try:
                return datetime.strptime(date_str, fmt)
            except ValueError:
                continue
        return default

    # 默认当前月
    default_end = now
    default_start = datetime(now.year, now.month, 1)
    
    start_date = parse_date(start_date_str, default_start)
    end_date = parse_date(end_date_str, default_end)
    
    # 先确定有效时间范围，确保汇总、占比和趋势同步。
    data_limited = False
    if time_dimension == 'day':
        group_field = TruncDate('trade_time')
        fmt = '%Y-%m-%d'
        # 限制天数，最多显示90天的数据
        days_diff = (end_date - start_date).days
        if days_diff > 90:
            start_date = end_date - timedelta(days=90)
            start_datetime = datetime.combine(start_date, datetime.min.time())
            data_limited = True
    elif time_dimension == 'week':
        group_field = TruncWeek('trade_time')
        fmt = '%Y-W%W'
        # 限制周数，最多显示52周的数据
        weeks_diff = (end_date - start_date).days // 7
        if weeks_diff > 52:
            start_date = end_date - timedelta(weeks=52)
            start_datetime = datetime.combine(start_date, datetime.min.time())
            data_limited = True
    else:
        group_field = TruncMonth('trade_time')
        fmt = '%Y-%m'
        # 限制月数，最多显示36个月的数据
        months_diff = (end_date.year - start_date.year) * 12 + (end_date.month - start_date.month)
        if months_diff > 36:
            start_date = datetime(end_date.year - 3, end_date.month, 1)
            start_datetime = datetime.combine(start_date, datetime.min.time())
            data_limited = True

    start_datetime = datetime.combine(start_date, datetime.min.time())
    end_datetime = datetime.combine(end_date, datetime.max.time())

    # 2. 基础数据统计（与报表共用用户/软删除口径）
    expense_summary = _report_summary(expense_qs(user), start_datetime, end_datetime, "expense")
    income_summary = _report_summary(income_qs(user), start_datetime, end_datetime, "income")
    
    total_income = income_summary.get('total_income', 0)
    total_expense = expense_summary.get('total_expense', 0)
    balance = float(Decimal(str(total_income)) - Decimal(str(total_expense)))
    
    # 3. 环比分析 (与上一个相同长度的时间段对比)
    delta = end_datetime - start_datetime
    prev_end = start_datetime - timedelta(seconds=1)
    prev_start = prev_end - delta
    
    prev_expense = expense_qs(user).filter(
        user=user, bill_type='expense', trade_time__range=(prev_start, prev_end)
    ).aggregate(total=Sum('amount'))['total'] or 0
    prev_income = income_qs(user).filter(
        user=user, bill_type='income', trade_time__range=(prev_start, prev_end)
    ).aggregate(total=Sum('amount'))['total'] or 0
    
    def calc_growth(current, previous):
        if previous == 0: return 0
        return (float(current) - float(previous)) / float(previous) * 100

    income_growth = calc_growth(total_income, prev_income)
    expense_growth = calc_growth(total_expense, prev_expense)

    # 4. 财务健康指数真实计算
    # 储蓄率
    real_savings_rate = (balance / total_income * 100) if total_income > 0 else 0
    
    # 获取一些额外统计信息
    max_expense_record = expense_qs(user).filter(
        user=user, bill_type='expense', trade_time__range=(start_datetime, end_datetime)
    ).order_by('-amount').first()
    
    avg_daily_exp = total_expense / (delta.days + 1) if delta.days >= 0 else 0

    # 支出稳定性 (计算每日支出的波动率)
    daily_expenses = expense_qs(user).filter(
        user=user, bill_type='expense', trade_time__range=(start_datetime, end_datetime)
    ).annotate(date=TruncDate('trade_time')).values('date').annotate(total=Sum('amount'))
    
    if daily_expenses.count() > 1:
        amounts = [float(d['total']) for d in daily_expenses]
        avg = sum(amounts) / len(amounts)
        variance = sum((x - avg) ** 2 for x in amounts) / len(amounts)
        std_dev = variance ** 0.5
        # 稳定性 = 1 - (标准差/平均值)，限制在0-1之间
        stability = max(0, min(1, 1 - (std_dev / avg if avg > 0 else 0))) * 100
    else:
        stability = 100 if daily_expenses.count() == 1 else 0

    # 收入多元化 (不同分类的数量评分)
    income_cats_count = income_qs(user).filter(
        user=user, bill_type='income', trade_time__range=(start_datetime, end_datetime)
    ).values('category').distinct().count()
    diversity = min(100, income_cats_count * 20) # 5个分类即满分

    # 财务自由度 (非工资收入占比)
    passive_income = income_qs(user).filter(
        user=user, 
        bill_type='income', 
        trade_time__range=(start_datetime, end_datetime)
    ).exclude(category='salary').aggregate(total=Sum('amount'))['total'] or 0
    freedom = (float(passive_income) / total_income * 100) if total_income > 0 else 0

    financial_health_data = {
        'savings_rate': real_savings_rate,
        'expense_stability': stability,
        'income_diversity': diversity,
        'financial_freedom': freedom,
    }

    # 5. AI 智能建议 - 改为由前端异步获取，避免初始页面加载卡顿
    top_suggestion = "正在通过 AI 分析您的账单，请稍候..."

    trend_data = confirmed_bills(user).filter(
        user=user, trade_time__range=(start_datetime, end_datetime)
    ).annotate(period=group_field).values('period').annotate(
        income=Sum('amount', filter=Q(bill_type='income')),
        expense=Sum('amount', filter=Q(bill_type='expense'))
    ).order_by('period')

    income_expense_data = {
        'periods': [d['period'].strftime(fmt) if hasattr(d['period'], 'strftime') else str(d['period']) for d in trend_data],
        'income': [float(d['income'] or 0) for d in trend_data],
        'expense': [float(d['expense'] or 0) for d in trend_data]
    }

    # 分类饼图数据
    expense_cats = expense_summary['category_breakdown']
    income_cats = income_summary['category_breakdown']
    
    category_map = dict(BillRecord.CATEGORY_CHOICES)
    
    # 处理支出分类显示
    expense_category_labels = [category_map.get(k, k) for k in expense_cats.keys()]
    expense_category_values = [float(v) for v in expense_cats.values()]
    
    # 处理收入分类显示
    income_category_labels = [category_map.get(k, k) for k in income_cats.keys()]
    income_category_values = [float(v) for v in income_cats.values()]

    # 构建模板所需的分类列表（带显示名称）
    expense_categories_dict = {category_map.get(k, k): float(v) for k, v in expense_cats.items()}
    income_categories_dict = {category_map.get(k, k): float(v) for k, v in income_cats.items()}

    # 支付方式 - 聚合处理“其他”分类，避免雷达图出现重复标签
    payment_data_raw = confirmed_bills(user).filter(
        bill_type__in=['income', 'expense'], trade_time__range=(start_datetime, end_datetime)
    ).values('payment_method').annotate(total=Sum('amount'))
    payment_map = dict(BillRecord.PAYMENT_METHOD_CHOICES)
    
    payment_stats = {}
    for d in payment_data_raw:
        method = d['payment_method']
        label = payment_map.get(method, '其他')
        if not method or label == '其他':
            label = '其他'
        payment_stats[label] = payment_stats.get(label, 0) + float(d['total'] or 0)
    
    # 过滤掉金额为0的项（如果有），并按金额排序
    payment_items = sorted([{'name': k, 'value': v} for k, v in payment_stats.items() if v > 0], key=lambda x: x['value'], reverse=True)
    payment_labels = [item['name'] for item in payment_items]
    payment_amounts = [item['value'] for item in payment_items]

    context = {
        'start_date': start_date.strftime('%Y-%m-%d'),
        'end_date': end_date.strftime('%Y-%m-%d'),
        'time_dimension': time_dimension,
        'total_income': total_income,
        'total_expense': total_expense,
        'balance': balance,
        'income_growth': income_growth,
        'expense_growth': expense_growth,
        'savings_rate': real_savings_rate,
        'financial_health_data': financial_health_data,
        'ai_suggestion': top_suggestion,
        'data_limited': data_limited,
        'income_expense_data': income_expense_data,
        'income_expense_json': json.dumps(income_expense_data),
        'expense_categories': expense_categories_dict,
        'income_categories': income_categories_dict,
        'expense_category_labels': expense_category_labels,
        'expense_category_values': expense_category_values,
        'income_category_labels': income_category_labels,
        'income_category_values': income_category_values,
        'category_data_json': json.dumps({
            'expense_labels': expense_category_labels,
            'expense_values': expense_category_values,
            'income_labels': income_category_labels,
            'income_values': income_category_values,
        }),
        'payment_labels': payment_labels,
        'payment_amounts': payment_amounts,
        'payment_data_json': json.dumps({
            'labels': payment_labels,
            'values': payment_amounts,
        }),
        'max_expense': max_expense_record,
        'avg_daily_expense': avg_daily_exp,
        'neutral_bills': confirmed_bills(user).filter(bill_type='neutral', trade_time__range=(start_datetime, end_datetime)),
        'has_data': confirmed_bills(user).filter(user=user, trade_time__range=(start_datetime, end_datetime)).exists(),
    }

    return render(request, 'analytics/overview.html', context)


@login_required
def get_ai_analysis(request):
    """
    异步获取 AI 财务分析建议
    """
    from django.http import JsonResponse
    user = request.user
    start_date_str = request.GET.get('start_date')
    end_date_str = request.GET.get('end_date')

    now = datetime.now()
    default_end = now
    default_start = datetime(now.year, now.month, 1)

    def parse_date(date_str, default):
        if not date_str: return default
        for fmt in ['%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d']:
            try:
                return datetime.strptime(date_str, fmt)
            except ValueError:
                continue
        return default

    start_date = parse_date(start_date_str, default_start)
    end_date = parse_date(end_date_str, default_end)
    start_datetime = datetime.combine(start_date, datetime.min.time())
    end_datetime = datetime.combine(end_date, datetime.max.time())

    engine = SuggestionEngine(user)
    try:
        ai_suggestions = engine.generate_suggestions(
            "请基于我的财务概览给出简短且有价值的建议，重点关注异常支出或储蓄机会", 
            start_date=start_datetime, 
            end_date=end_datetime
        )
        if ai_suggestions and len(ai_suggestions) > 0:
            suggestion = ai_suggestions[0].get('content', '保持记账，财务更健康。')
        else:
            suggestion = "暂无数据可分析，多记几笔账单吧。"
    except Exception as e:
        logger.error(f"Async AI Suggestion error: {e}")
        suggestion = "AI 分析服务暂时不可达，请稍后刷新重试。"

    return JsonResponse({'suggestion': suggestion})


@login_required
def financial_standard(request):
    """
    财务状况评定标准页面
    """
    return render(request, 'analytics/financial_standard.html')


@login_required
def get_transactions_api(request):
    """
    获取交易数据的API视图，用于AJAX异步更新
    """
    from django.http import JsonResponse
    user = request.user
    now = datetime.now()

    # 获取过滤参数
    bill_id = request.GET.get('id')
    
    # 如果指定了 ID，直接返回该记录，忽略其他过滤条件
    if bill_id:
        try:
            bill = visible_bills(user).get(id=bill_id, user=user)
            return JsonResponse({
                'success': True,
                'transactions': [{
                    'id': bill.id,
                    'version': bill.version,
                    'description': bill.description or '',
                    'product_desc': bill.product_desc or '',
                    'counterparty': bill.counterparty or '-',
                    'trade_time': bill.trade_time.strftime('%Y-%m-%d %H:%M:%S'),
                    'amount': float(bill.amount),
                    'bill_type': bill.bill_type,
                    'category': bill.category,
                    'need_review': bill.need_review,
                    'category_display': bill.get_category_display_name(),
                    'payment_method_code': bill.payment_method,
                    'payment_method_display': bill.get_payment_method_display() if bill.payment_method else '-',
                    'status': bill.status,
                }]
            })
        except BillRecord.DoesNotExist:
            return JsonResponse({'success': False, 'message': '未找到该记录'}, status=404)
        except (TypeError, ValueError):
            return JsonResponse({'success': False, 'message': '无效的账单编号'}, status=400)

    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    quick_range = request.GET.get('quick_range')
    selected_category = request.GET.get('category')
    selected_bill_type = request.GET.get('bill_type')
    selected_payment_type = request.GET.get('payment_type')
    if selected_payment_type == '':
        selected_payment_type = None

    # 处理快速时间范围
    if quick_range:
        if quick_range == 'today':
            start_date = now.strftime('%Y-%m-%d')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'yesterday':
            yesterday = now - timedelta(days=1)
            start_date = yesterday.strftime('%Y-%m-%d')
            end_date = yesterday.strftime('%Y-%m-%d')
        elif quick_range == 'this_week':
            monday = now - timedelta(days=now.weekday())
            start_date = monday.strftime('%Y-%m-%d')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'last_week':
            last_week = now - timedelta(days=now.weekday() + 7)
            start_date = last_week.strftime('%Y-%m-%d')
            end_date = (now - timedelta(days=now.weekday() + 1)).strftime('%Y-%m-%d')
        elif quick_range == 'this_month':
            start_date = now.strftime('%Y-%m-01')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'last_month':
            first_day_current_month = datetime(now.year, now.month, 1)
            last_day_last_month = first_day_current_month - timedelta(days=1)
            start_date = datetime(last_day_last_month.year, last_day_last_month.month, 1).strftime('%Y-%m-%d')
            end_date = last_day_last_month.strftime('%Y-%m-%d')
        elif quick_range == 'this_year':
            start_date = now.strftime('%Y-01-01')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'last_3_months':
            three_months_ago = now - timedelta(days=90)
            start_date = three_months_ago.strftime('%Y-%m-%d')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'last_6_months':
            six_months_ago = now - timedelta(days=180)
            start_date = six_months_ago.strftime('%Y-%m-%d')
            end_date = now.strftime('%Y-%m-%d')
        elif quick_range == 'last_year':
            one_year_ago = now - timedelta(days=365)
            start_date = one_year_ago.strftime('%Y-%m-%d')
            end_date = now.strftime('%Y-%m-%d')
    else:
        if not start_date:
            start_date = now.strftime('%Y-%m-01')
        if not end_date:
            end_date = now.strftime('%Y-%m-%d')

    # 转换为日期对象
    def parse_date(date_str):
        for fmt in ['%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d']:
            try:
                return datetime.strptime(date_str, fmt)
            except ValueError:
                continue
        return now

    start_date_obj = parse_date(start_date)
    end_date_obj = parse_date(end_date)
    start_datetime = datetime.combine(start_date_obj, datetime.min.time())
    end_datetime = datetime.combine(end_date_obj, datetime.max.time())

    # 处理筛选
    if selected_category:
        # 定义虚拟分类映射
        virtual_categories = {
            'income': {'name': '收益', 'codes': ['salary', 'bonus', 'investment_income', 'red_packet', 'refund', 'other_income', 'transfer'], 'type': ['income']},
            'shopping': {'name': '购物', 'codes': ['shopping'], 'type': ['expense']},
            'entertainment': {'name': '娱乐', 'codes': ['entertainment', 'hotel_travel'], 'type': ['expense']},
            'education': {'name': '教育', 'codes': ['education'], 'type': ['expense']},
            'food': {'name': '餐饮', 'codes': ['餐饮', 'food'], 'type': ['expense']},
            'services': {'name': '服务', 'codes': ['utilities', 'medical', 'finance_insurance', 'transport', 'investment_allocation'], 'type': ['expense', 'neutral']},
            'transfer': {'name': '转账', 'codes': ['transfer_repayment', 'internal_transfer', 'credit_card_repayment', 'loan_repayment'], 'type': ['expense', 'neutral']},
            'other': {'name': '其他', 'codes': ['other', 'scan_payment', 'reimbursement_advance', 'other_neutral'], 'type': ['expense', 'neutral']}
        }

        # 如果是虚拟分类筛选
        if selected_category in virtual_categories:
            v_cat = virtual_categories[selected_category]
            if isinstance(v_cat['type'], list):
                bill_query = Q(user=user, bill_type__in=v_cat['type'], category__in=v_cat['codes'])
            else:
                bill_query = Q(user=user, bill_type=v_cat['type'], category__in=v_cat['codes'])
        else:
            # 普通分类筛选
            bill_query = Q(user=user, category=selected_category)
    else:
        bill_query = Q(user=user)

    if selected_bill_type:
        bill_query &= Q(bill_type=selected_bill_type)
    if request.GET.get('source_platform') or request.GET.get('source'):
        bill_query &= Q(source_platform=request.GET.get('source_platform') or request.GET.get('source'))

    # 基本时间过滤
    bill_query &= Q(trade_time__range=(start_datetime, end_datetime))

    # 支付方式过滤
    if selected_payment_type:
        online_payment_methods = ['alipay', 'wechat', 'huabei']
        offline_payment_methods = ['cash', 'bank_card', 'credit_card', 'transfer']
        payment_channel_map = {
            'wechat': 'wechat',
            'alipay': 'alipay',
            'huabei': 'huabei',
            'cash': 'cash',
            'bank_card': 'bank_card',
            'credit_card': 'credit_card',
            'transfer': 'transfer',
            'other': 'other',
        }

        filtered_bills = []
        all_bills = confirmed_bills(user).filter(bill_query).order_by('-trade_time')
        for bill in all_bills:
            payment_method = bill.payment_method
            if payment_method:
                mapped_method = payment_channel_map.get(payment_method, 'other')
                if selected_payment_type == 'online' and mapped_method in online_payment_methods:
                    filtered_bills.append(bill)
                elif selected_payment_type == 'offline' and mapped_method in offline_payment_methods:
                    filtered_bills.append(bill)
        recent_imports_data = filtered_bills
    else:
        recent_imports_data = confirmed_bills(user).filter(bill_query).order_by('-trade_time')

    # 转换为JSON格式
    transactions = []
    for bill in recent_imports_data[:50]:
        # 确定支付方式图标
        payment_icon = 'fas fa-wallet'
        icon_color = '#A3AED0'
        if bill.payment_method == 'alipay' or bill.source_platform == 'alipay':
            payment_icon = 'fab fa-alipay'
            icon_color = '#1677FF'
        elif bill.payment_method == 'wechat' or bill.source_platform == 'wechat':
            payment_icon = 'fab fa-weixin'
            icon_color = '#07C160'
        elif bill.payment_method == 'cash' or bill.source_platform == 'manual':
            payment_icon = 'fas fa-money-bill-wave'
            icon_color = '#FF9F43'
        elif bill.payment_method == 'bank_card' or bill.payment_method == 'credit_card':
            payment_icon = 'fas fa-credit-card'
            icon_color = '#4318FF'

        # 确定状态
        status_pill = 'success'
        if bill.status == '交易处理中':
            status_pill = 'process'
        elif bill.status == '交易失败' or bill.status == '支付失败':
            status_pill = 'failed'

        transaction = {
            'id': bill.id,
            'version': bill.version,
            'description': bill.description or '',
            'product_desc': bill.product_desc or '',
            'counterparty': bill.counterparty or '-',
            'trade_time': bill.trade_time.strftime('%b %d, %Y'),
            'amount': float(bill.amount),
            'bill_type': bill.bill_type,
            'category_display': bill.get_category_display_name(),
            'payment_method_display': bill.get_payment_method_display() if bill.payment_method else '-',
            'status': bill.status,
            'payment_icon': payment_icon,
            'icon_color': icon_color,
            'status_pill': status_pill,
        }
        transactions.append(transaction)

    return JsonResponse({
        'transactions': transactions,
        'selected_category': selected_category,
        'has_data': len(transactions) > 0
    })


def _bill_edit_version_error(bill, version):
    # The row must already be locked inside the save transaction.
    if type(version) is not int or version < 0:
        return JsonResponse({'success': False, 'message': '缺少或无效的账单版本，请刷新后再编辑。'}, status=400)
    if bill.version != version:
        return JsonResponse({
            'success': False,
            'message': '账单已在其他设备或页面更新，请刷新查看最新并合并。',
            'refresh_url': reverse('analytics:api_transactions') + f'?id={bill.pk}',
        }, status=409)
    return None


@login_required
def update_transaction_status(request):
    """
    更新交易状态的API
    """
    from django.http import JsonResponse
    import json
    
    if request.method != 'POST':
        return JsonResponse({'success': False, 'message': '仅支持POST请求'}, status=405)
    
    try:
        data = json.loads(request.body)
        bill_id = data.get('id')
        new_status = data.get('status')
        start_date_str = data.get('start_date')
        end_date_str = data.get('end_date')
        
        if not bill_id or not new_status:
            return JsonResponse({'success': False, 'message': '参数不完整'}, status=400)
            
        with transaction.atomic():
            bill = visible_bills(request.user).select_for_update().get(pk=bill_id)
            conflict = _bill_edit_version_error(bill, data.get('version'))
            if conflict is not None:
                return conflict
            bill.status = new_status
            bill.version += 1
            bill.save(update_fields=['status', 'version', 'updated_at'])
        
        # 计算新的仪表盘总额 (基于当前页面的时间范围)
        now = datetime.now()
        def parse_d(s, default):
            if not s: return default
            try: return datetime.strptime(s, '%Y-%m-%d')
            except: return default
            
        start_dt = datetime.combine(parse_d(start_date_str, datetime(now.year, now.month, 1)), datetime.min.time())
        end_dt = datetime.combine(parse_d(end_date_str, now), datetime.max.time())
        
        totals = _calculate_dashboard_totals(request.user, start_dt, end_dt)
        
        # 确定新的 status_pill
        status_pill = 'success'
        if bill.status == '交易处理中' or bill.status == '进行中':
            status_pill = 'process'
        elif bill.status in ['交易失败', '支付失败']:
            status_pill = 'failed'
            
        return JsonResponse({
            'success': True, 
            'message': '状态更新成功',
            'status': bill.status,
            'version': bill.version,
            'status_pill': status_pill,
            'totals': totals
        })
    except BillRecord.DoesNotExist:
        return JsonResponse({'success': False, 'message': '账单不存在'}, status=404)
    except Exception as e:
        return JsonResponse({'success': False, 'message': str(e)}, status=500)


@login_required
@require_POST
def recommend_transaction_category(request, bill_id):
    bills = visible_bills(request.user)
    try:
        bill = bills.get(pk=bill_id)
        recommendation = classifier.recommend_category(request.user, bill)
        code = recommendation['category_code']
        confidence = recommendation['confidence']
        with transaction.atomic():
            latest = bills.select_for_update().get(pk=bill_id)
            category_name = CATEGORY_MODELS[bill.bill_type].objects.filter(
                user=request.user, code=code,
            ).values_list('name', flat=True).first()
            if latest.updated_at != bill.updated_at or category_name is None:
                return JsonResponse({'success': False, 'message': '账单或类目已变更，请刷新后重试。'}, status=409)
            latest.category = code
            latest.ai_confidence = confidence
            latest.ai_category_confirmed = False
            latest.need_review = classifier.needs_review(confidence)
            latest.version += 1
            latest.save(update_fields=['category', 'ai_confidence', 'ai_category_confirmed', 'need_review',
                                       'version', 'updated_at'])
    except BillRecord.DoesNotExist:
        return JsonResponse({'success': False, 'message': '未找到该记录。'}, status=404)
    except LLMUnavailable:
        return JsonResponse({'success': False, 'message': 'AI 分类暂不可用，请手动选择类目。'}, status=503)
    except ValueError as error:
        return JsonResponse({'success': False, 'message': str(error)}, status=400)

    return JsonResponse({
        'success': True, **recommendation, 'category_name': category_name, 'need_review': latest.need_review,
    })


@login_required
def edit_transaction_api(request):
    """
    完全编辑交易信息的API
    """
    from django.http import JsonResponse
    import json
    from datetime import datetime
    
    if request.method != 'POST':
        return JsonResponse({'success': False, 'message': '仅支持POST请求'}, status=405)
    
    try:
        data = json.loads(request.body)
        bill_id = data.get('id')
        
        if not bill_id:
            return JsonResponse({'success': False, 'message': '参数不完整'}, status=400)
            
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=request.user.pk)
            bill = visible_bills(request.user).select_for_update().get(id=bill_id)
            conflict = _bill_edit_version_error(bill, data.get('version'))
            if conflict is not None:
                return conflict
            old_category = (bill.bill_type, bill.category)

            from bills.services.validation import validate_bill
            amount, when = validate_bill(request.user, data.get('amount',bill.amount),
                data.get('trade_time',bill.trade_time), data.get('bill_type',bill.bill_type), data.get('category',bill.category))
            bill.amount, bill.trade_time = amount, when
            bill.bill_type, bill.category = data.get('bill_type',bill.bill_type), data.get('category',bill.category)
            if (bill.need_review or bill.ai_confidence is not None) and 'category' in data:
                bill.need_review = False
                bill.ai_category_confirmed = True

            if 'counterparty' in data:
                bill.counterparty = data['counterparty']

            if 'product_desc' in data:
                bill.product_desc = data['product_desc']

            if 'description' in data:
                bill.description = data['description']

            if 'status' in data:
                bill.status = data['status']

            if 'payment_method' in data:
                bill.payment_method = data['payment_method']

            bill.version += 1
            bill.save()
            if 'category' in data and old_category != (bill.bill_type, bill.category):
                from ai_assistant.services.category_preferences import record_correction

                record_correction(request.user, bill)

        return JsonResponse({
            'success': True, 
            'message': '账单更新成功',
            'bill': {**bill.to_dict(), 'version': bill.version}
        })
    except ValueError as error:
        return JsonResponse({'success': False, 'message': str(error)}, status=422)
    except BillRecord.DoesNotExist:
        return JsonResponse({'success': False, 'message': '账单不存在'}, status=404)
    except Exception as e:
        return JsonResponse({'success': False, 'message': str(e)}, status=500)


@login_required
@require_POST
def approve_category_preference(request, preference_id):
    from ai_assistant.services.category_preferences import approve_preference

    if not approve_preference(request.user, preference_id):
        return JsonResponse({'success': False, 'message': '偏好候选不存在或已失效。'}, status=404)
    return redirect('analytics:imported_bills')


@login_required
def imported_bills(request):
    """导入账单记录 - 增强版支持搜索、过滤和分页"""
    from django.core.paginator import Paginator
    from django.db.models import Q
    
    user = request.user
    
    # 获取搜索和过滤参数
    search_keyword = request.GET.get('q', '')
    category_filter = request.GET.get('category', '')
    bill_type_filter = request.GET.get('bill_type', '')
    date_filter = DateRangeFilter(request.GET)
    start_date = end_date = None
    source_filter = request.GET.get('source', '')
    review_mode = request.GET.get('review', '')
    review_filter = review_mode == 'pending'
    bill_id = request.GET.get('bill_id', '')
    batch_id = request.GET.get('import_batch')
    batch = None
    if batch_id is not None:
        if not (batch_id.isascii() and batch_id.isdecimal() and len(batch_id) <= 18):
            raise Http404
        from ai_assistant.models import ClassificationJob

        batch = get_object_or_404(ClassificationJob, pk=int(batch_id), user=user)
    
    # 基础查询
    query = Q(user=user)
    
    # 应用分类过滤
    if category_filter:
        query &= Q(category=category_filter)
        
    # 应用账单类型过滤
    if bill_type_filter:
        query &= Q(bill_type=bill_type_filter)
        
    # 应用来源过滤
    if source_filter:
        query &= Q(source_platform=source_filter)
        
    # 无效日期不能放宽查询，也不能当作合法的空结果。
    if date_filter.is_valid():
        start_date = date_filter.cleaned_data['start_date']
        end_date = date_filter.cleaned_data['end_date']
        if start_date:
            query &= Q(trade_time__date__gte=start_date)
        if end_date:
            query &= Q(trade_time__date__lte=end_date)
    else:
        query &= Q(pk__in=[])

    if review_filter:
        query &= Q(need_review=True)

    if review_mode == 'confirmed':
        query &= Q(need_review=False)
    if bill_id:
        if bill_id.isascii() and bill_id.isdecimal() and len(bill_id) <= 18:
            query &= Q(pk=int(bill_id))
        else:
            query &= Q(pk__in=[])

    # 执行查询
    imported_records_qs = visible_bills(user).filter(query).order_by('-trade_time')
    if batch is not None:
        imported_records_qs = imported_records_qs.filter(
            pk__in=batch.items.values('bill_id'), record_type='import',
        ).order_by('-trade_time', '-pk')
    if search_keyword:
        # The database stores encrypted merchant and note text. Search only the
        # decrypted rows already scoped to this user and the selected filters.
        from bills.encrypted_fields import UnavailableText

        keyword = search_keyword.casefold()
        imported_records_qs = [
            record for record in imported_records_qs.iterator()
            if any(value and not isinstance(value, UnavailableText) and keyword in value.casefold()
                   for value in (record.counterparty, record.product_desc, record.description))
        ]
    
    # 分页处理
    page_number = request.GET.get('page', 1)
    page_size = request.GET.get('page_size', 20)
    try:
        page_size = max(1, min(100, int(page_size)))
    except ValueError:
        page_size = 20
    paginator = Paginator(imported_records_qs, page_size)
    page_obj = paginator.get_page(page_number)
    
    # 准备分类列表用于下拉框
    # 将分类按类型分组，从数据库获取用户真实的分类
    expense_categories = list(user.expense_categories.values_list('code', 'name'))
    income_categories = list(user.income_categories.values_list('code', 'name'))
    neutral_categories = list(user.neutral_categories.values_list('code', 'name'))
    
    all_categories = expense_categories + income_categories + neutral_categories
    
    bill_types = BillRecord.BILL_TYPE_CHOICES
    sources = BillRecord.SOURCE_PLATFORM_CHOICES
    
    pagination_query = request.GET.copy()
    pagination_query.pop('page', None)
    context = {
        'page_obj': page_obj,
        'search_keyword': search_keyword,
        'category_filter': category_filter,
        'bill_type_filter': bill_type_filter,
        'date_filter': date_filter,
        'start_date': start_date.isoformat() if start_date else '',
        'end_date': end_date.isoformat() if end_date else '',
        'source_filter': source_filter,
        'review_filter': review_filter,
        'review_mode': review_mode,
        'bill_id': bill_id,
        'import_batch': batch.pk if batch else None,
        'batch_reset_query': f'?import_batch={batch.pk}' if batch else '',
        'has_filters': any((search_keyword, category_filter, bill_type_filter, start_date,
                            end_date, source_filter, review_mode, bill_id)),
        'pagination_query': pagination_query.urlencode(),
        'categories': all_categories,
        'expense_categories': expense_categories,
        'income_categories': income_categories,
        'neutral_categories': neutral_categories,
        'bill_types': bill_types,
        'sources': sources,
        'payment_methods': BillRecord.PAYMENT_METHOD_CHOICES,
        'total_count': paginator.count
    }
    
    from ai_assistant.models import CategoryPreference

    from ai_assistant.services.batch_classification import category_catalog

    candidates = list(CategoryPreference.objects.filter(user=user, pending=True).order_by('merchant'))
    if candidates:
        catalog = category_catalog(user)
        context['preference_candidates'] = [
            (candidate, catalog[candidate.bill_type][candidate.category_code]) for candidate in candidates
            if candidate.category_code in catalog.get(candidate.bill_type, {})
        ]
    return render(request, 'analytics/imported_bills.html', context)
