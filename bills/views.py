# bills/views.py
from django.shortcuts import get_object_or_404, render, redirect
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import DatabaseError, IntegrityError, transaction
from django.http import JsonResponse, HttpResponse
from django.views.decorators.http import require_GET, require_POST
from .models import BillRecord, ExpenseCategory, IncomeCategory, NeutralCategory
from .selectors import visible_bills
from bills.services.validation import validate_bill, soft_delete
import pandas as pd
import numpy as np
from datetime import datetime
import hashlib
import os
from uuid import uuid4

# ... 其他视图函数 ...

@login_required
def download_template(request):
    """下载标准账单模板 (Excel格式)"""
    import io
    
    # 创建示例数据
    data = [
        ['2024-01-01 12:00:00', '支出', '餐饮美食', '25.50', '美团外卖', '午餐', '微信支付', 'TX12345678', '自动分类示例'],
        ['2024-01-01 18:30:00', '收入', '工资收入', '10000.00', 'XX公司', '1月工资', '银行卡', 'IN87654321', '月度工资']
    ]
    columns = ['交易时间', '收/支', '分类', '金额', '交易对方', '商品', '支付方式', '交易单号', '备注']
    
    df = pd.DataFrame(data, columns=columns)
    
    # 将 DataFrame 转换为 Excel 字节流
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='账单模板')
    
    output.seek(0)
    
    # 设置响应头
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="bill_template.xlsx"'
    
    return response

@login_required
def import_bill(request):
    """导入账单页面"""
    report = None
    # 获取GET请求中的payment_type参数
    payment_type = request.GET.get('payment_type')
    
    if request.method == 'POST':
        files = request.FILES.getlist('file')
        if not files:
            messages.error(request, '请选择要上传的文件')
            return redirect('bills:import_bill')
        
        from bills.services.importer import import_files, ImportFailure, blank_report
        try:
            report = import_files(files, request.user)
            notify = messages.success if report['success_count'] else messages.info
            notify(request, f"新增 {report['success_count']}、跳过重复 {report['duplicate_count']}、过滤 {report['filtered_count']}")
        except ImportFailure as error:
            message = str(error)
            report = blank_report()
            report.update(error_count=1, errors=[message])
            if '整批已回滚' not in message:
                message = f'导入失败，整批已回滚：{message}'
            messages.error(request, message)

    records = visible_bills(request.user).order_by('-created_at', '-pk').values(
        'pk', 'record_type', 'source_platform', 'created_at', 'import_batch'
    )
    batches = {}
    total_bill_count = 0
    last_import_at = '无记录'
    for record in records:
        created_at = record['created_at']
        platform = record['source_platform']
        imported = record['record_type'] == 'import'
        batch = record['import_batch'] if imported else ''
        bill_id = record['pk'] if record['record_type'] == 'manual' else None
        if not total_bill_count:
            last_import_at = created_at.strftime('%Y-%m-%d %H:%M')
        total_bill_count += 1
        if batch:
            key = ('import', batch)
        elif imported:
            key = ('legacy', created_at.strftime('%Y-%m-%d %H:%M'), platform)
        else:
            key = ('single', record['pk'])
        entry = batches.setdefault(key, {
            'type': '文件导入' if imported else '手动记账',
            'platform': platform,
            'total_records': 0,
            'latest_import': created_at.strftime('%Y-%m-%d %H:%M:%S'),
            'import_batch': batch,
            'bill_id': bill_id,
        })
        entry['total_records'] += 1
        if entry['platform'] != platform:
            entry['platform'] = 'mixed'
    recent_imports = list(batches.values())

    # 获取最常使用的导入来源
    from django.db.models import Count
    top_source_record = visible_bills(request.user).values('source_platform').annotate(count=Count('id')).order_by('-count').first()
    top_source = "无数据"
    if top_source_record:
        source_map = {'wechat': '微信', 'alipay': '支付宝', 'manual': '手动/模板'}
        top_source = source_map.get(top_source_record['source_platform'], top_source_record['source_platform'])

    context = {
        'report': report,
        'recent_imports': recent_imports,
        'payment_type': payment_type,
        'total_bill_count': total_bill_count,
        'last_import_at': last_import_at,
        'top_source': top_source
    }
    
    return render(request, 'import_bill.html', context)

@login_required
@require_GET
def import_classification_status(request, job_id):
    from ai_assistant.models import ClassificationJob
    from ai_assistant.services.batch_classification import job_status

    job = get_object_or_404(ClassificationJob, pk=job_id, user=request.user)
    return JsonResponse(job_status(job))


@login_required
@require_POST
def delete_import_batch(request):
    """Delete only the caller's identified import batch or manual bill."""
    import json
    import re

    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict):
        return JsonResponse({'success': False, 'message': '删除参数无效。'}, status=400)
    records = visible_bills(request.user)
    if set(data) == {'bill_id'} and re.fullmatch(r'[1-9][0-9]{0,18}', str(data['bill_id'])):
        records = records.filter(record_type='manual', pk=int(data['bill_id']))
    elif (set(data) == {'import_batch'} and isinstance(data['import_batch'], str)
          and re.fullmatch(r'[0-9a-f]{32}', data['import_batch'])):
        records = records.filter(record_type='import', import_batch=data['import_batch'])
    else:
        return JsonResponse({'success': False, 'message': '旧批次不支持整批删除，请到账单列表单笔删除。'}, status=400)
    deleted_count = soft_delete(records, request.user)
    if deleted_count:
        message = f'成功删除 {deleted_count} 条记录。'
        messages.success(request, message)
    else:
        message = '未删除：记录不存在或已删除'
        messages.warning(request, message)
    return JsonResponse({'success': bool(deleted_count), 'deleted_count': deleted_count, 'message': message})


@login_required
def delete_bill(request, bill_id):
    """删除单条账单记录"""
    import json
    from django.http import JsonResponse
    
    if request.method == 'POST':
        try:
            # 查找并删除指定的账单记录
            deleted_count = soft_delete(visible_bills(request.user).filter(
                id=bill_id,
                user=request.user
            ), request.user)
            
            if deleted_count > 0:
                return JsonResponse({'success': True, 'message': '成功删除1条记录'})
            else:
                return JsonResponse({'success': False, 'message': '账单记录不存在或已删除'}, status=404)
        except Exception as e:
            return JsonResponse({'success': False, 'message': f'删除失败: {str(e)}'})
    else:
        return JsonResponse({'success': False, 'message': '仅支持POST请求'})


@login_required
def batch_delete_bills(request):
    """批量删除账单记录"""
    import json
    from django.http import JsonResponse
    
    if request.method == 'POST':
        try:
            # 获取请求数据
            data = json.loads(request.body)
            bill_ids = data.get('bill_ids', [])
            
            # 验证必要参数
            if not bill_ids or not isinstance(bill_ids, list):
                return JsonResponse({'success': False, 'message': '缺少必要参数或参数格式错误'})
            
            # 查找并删除所有指定的账单记录
            deleted_count = soft_delete(visible_bills(request.user).filter(
                id__in=bill_ids,
                user=request.user
            ), request.user)
            
            return JsonResponse({'success': True, 'message': f'成功删除{deleted_count}条记录'})
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'message': '无效的JSON格式'})
        except Exception as e:
            return JsonResponse({'success': False, 'message': f'删除失败: {str(e)}'})
    else:
        return JsonResponse({'success': False, 'message': '仅支持POST请求'})


@login_required
def batch_delete_bills_by_date(request):
    """按日期范围批量删除账单记录"""
    import json
    from django.http import JsonResponse
    from datetime import datetime
    
    if request.method == 'POST':
        try:
            # 获取请求数据
            data = json.loads(request.body)
            start_date_str = data.get('start_date')
            end_date_str = data.get('end_date')
            
            # 验证必要参数
            if not start_date_str or not end_date_str:
                return JsonResponse({'success': False, 'message': '缺少必要参数'})
            
            # 解析日期格式
            def parse_date(date_str):
                for fmt in ['%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d']:
                    try:
                        return datetime.strptime(date_str, fmt)
                    except ValueError:
                        continue
                raise ValueError(f'无效的日期格式: {date_str}')
            
            start_date = parse_date(start_date_str)
            end_date = parse_date(end_date_str)
            
            # 计算时间范围
            start_datetime = datetime.combine(start_date, datetime.min.time())
            end_datetime = datetime.combine(end_date, datetime.max.time())
            
            # 查找并删除指定日期范围内的所有账单记录
            deleted_count = soft_delete(visible_bills(request.user).filter(
                user=request.user,
                trade_time__range=(start_datetime, end_datetime)
            ), request.user)
            
            return JsonResponse({'success': True, 'message': f'成功删除{deleted_count}条记录'})
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'message': '无效的JSON格式'})
        except ValueError as e:
            return JsonResponse({'success': False, 'message': f'日期格式错误: {str(e)}'})
        except Exception as e:
            return JsonResponse({'success': False, 'message': f'删除失败: {str(e)}'})
    else:
        return JsonResponse({'success': False, 'message': '仅支持POST请求'})

@login_required
def manual_entry(request):
    """手动记账页面"""
    user = request.user
    
    # 幂等补齐，兼容旧账户只初始化了一部分分类的情况。
    from bills.services.default_categories import initialize_default_categories
    initialize_default_categories(user)

    duplicate = False
    if request.method == 'POST':
        # 获取表单数据
        trade_time_str = request.POST.get('trade_time')
        bill_type = request.POST.get('bill_type', 'expense')
        amount = request.POST.get('amount')
        category = request.POST.get('category')
        counterparty = request.POST.get('counterparty', '')
        product_desc = request.POST.get('product_desc', '')
        payment_method = request.POST.get('payment_method', '')
        status = request.POST.get('status', '交易成功')
        description = request.POST.get('description', '')
        
        try:
            amount, trade_time = validate_bill(user, amount, trade_time_str, bill_type, category)
        except ValueError as error:
            messages.error(request, f'记账失败：{error}')
        else:
            bill = BillRecord(
                user=user, record_type='manual', source_platform='manual',
                trade_time=trade_time, bill_type=bill_type, amount=amount,
                category=category, counterparty=counterparty, product_desc=product_desc,
                payment_method=payment_method, status=status, description=description,
            )
            if request.POST.get('confirm_new_bill') == '1':
                bill.data_hash = bill.manual_data_hash(override_token=uuid4().hex)
            else:
                # Match visible legacy records by their current fields as well as new hashes.
                same_trade = visible_bills(user).filter(
                    record_type='manual', trade_time=trade_time, amount=amount,
                    category=category, bill_type=bill_type,
                )
                detail = (counterparty, product_desc, description)
                duplicate = detail in same_trade.values_list('counterparty', 'product_desc', 'description')

            if not duplicate:
                try:
                    with transaction.atomic():
                        bill.save(force_insert=True)
                except IntegrityError as error:
                    # The only user-supplied unique index on this insert is (user, data_hash).
                    duplicate = bool(error.args) and error.args[0] == 1062
                    if not duplicate:
                        messages.error(request, '记账失败，请稍后重试。')
                except DatabaseError:
                    messages.error(request, '记账失败，请稍后重试。')
                else:
                    messages.success(request, '记账成功！')
                    return redirect('bills:manual_entry')
    
    # 获取当前时间，用于表单默认值
    from datetime import datetime
    current_datetime = datetime.now().strftime('%Y-%m-%dT%H:%M')
    
    # 获取分类和支付方式选项
    expense_categories = ExpenseCategory.objects.filter(user=user)
    income_categories = IncomeCategory.objects.filter(user=user)
    neutral_categories = NeutralCategory.objects.filter(user=user)
    
    payment_methods = BillRecord.PAYMENT_METHOD_CHOICES
    
    context = {
        'current_datetime': current_datetime,
        'expense_categories': expense_categories,
        'income_categories': income_categories,
        'neutral_categories': neutral_categories,
        'payment_methods': payment_methods
    }
    
    if duplicate:
        context['duplicate_entry'] = request.POST

    return render(request, 'manual_entry.html', context)

def identify_bill_type(df):
    """识别账单类型"""
    # 微信账单特征列
    wechat_columns = ['交易时间', '交易类型', '交易对方', '商品', '收/支', '金额(元)', '支付方式', '当前状态', '交易单号', '商户单号', '备注']
    wechat_columns_lower = [col.lower() for col in wechat_columns]
    
    # 支付宝账单特征列
    alipay_columns = ['交易时间', '交易分类', '交易对方', '对方账号', '商品说明', '收/支', '金额', '收/付款方式', '交易状态', '交易订单号', '商家订单号', '备注']
    alipay_columns_lower = [col.lower() for col in alipay_columns]

    # 标准账单特征列
    standard_columns = ['交易时间', '收/支', '分类', '金额', '交易对方', '商品', '支付方式', '交易单号', '备注']
    standard_columns_lower = [col.lower() for col in standard_columns]
    
    # 尝试直接识别当前列名
    columns = df.columns.tolist()
    # 清理列名中的杂质（如支付宝导出文件中的短横线和元数据前缀）
    clean_columns = []
    for col in columns:
        col_str = str(col).strip()
        if '---' in col_str:
            # 如果包含长短横线，取最后一部分（通常是真正的列名）
            if ',' in col_str:
                col_str = col_str.split(',')[-1].strip()
            elif '\t' in col_str:
                col_str = col_str.split('\t')[-1].strip()
            else:
                # 尝试通过关键词截取
                for kw in ['交易时间', '时间', '金额']:
                    if kw in col_str:
                        col_str = kw
                        break
        clean_columns.append(col_str)
        
    columns_lower = [col.lower() for col in clean_columns]
    
    # 计算匹配度
    wechat_match = 0
    alipay_match = 0
    standard_match = 0
    
    # 1. 检查标准特征列匹配 (最高优先级)
    if all(col in columns_lower for col in standard_columns_lower):
        return 'standard'

    # 2. 检查微信/支付宝特征列匹配
    for col in columns_lower:
        for wechat_col in wechat_columns_lower:
            if wechat_col in col:
                wechat_match += 1
                break
        for alipay_col in alipay_columns_lower:
            if alipay_col in col:
                alipay_match += 1
                break
    
    # 3. 如果匹配度较低，尝试检查数据行特征（应对带有大量表头元数据的账单）
    if wechat_match < 3 and alipay_match < 3:
        for i in range(min(30, len(df))):  # 检查前30行，因为支付宝/微信可能有20多行表头
            try:
                row_list = [str(x).strip() for x in df.iloc[i].tolist()]
                row_str = ' '.join(row_list).lower()
                
                # 检查是否是标准模板行
                if all(col in row_str for col in standard_columns_lower):
                    return 'standard'
                
                # 检查微信特征
                if '微信支付' in row_str or '商户单号' in row_str or ('交易时间' in row_str and '交易类型' in row_str and '商品' in row_str):
                    return 'wechat'
                
                # 检查支付宝特征
                if '支付宝' in row_str or '商家订单号' in row_str or ('交易时间' in row_str and '交易分类' in row_str and '金额' in row_str):
                    return 'alipay'
            except:
                continue
    
    if wechat_match >= 3:
        return 'wechat'
    elif alipay_match >= 3:
        return 'alipay'
    
    return 'unknown'

def import_bill_data(df, bill_type, user):
    """Legacy helper delegates to the same atomic importer."""
    from django.db import transaction
    from bills.services.importer import import_frames
    report = import_frames([(df, bill_type)], user)
    notes = list(report['errors'])
    if report['filtered_by_amount']:
        notes.append(f"金额小于或等于 0：{report['filtered_by_amount']} 条")
    if report['filtered_by_status']:
        notes.append(f"状态未标为交易成功：{report['filtered_by_status']} 条")
    if report['duplicate_notice']:
        notes.append(report['duplicate_notice'])
    return report['success_count'], report['filtered_count'], report['total_records'], report['duplicate_count'], notes


def map_standard_bill(row):
    """映射标准账单字段"""
    # 列：交易时间,收/支,分类,金额,交易对方,商品,支付方式,交易单号,备注
    
    try:
        trade_time = str(row.get('交易时间', '')).strip()
        in_out = str(row.get('收/支', '')).strip()
        category_name = str(row.get('分类', '')).strip()
        amount = str(row.get('金额', '')).strip().replace(',', '')
        counterparty = str(row.get('交易对方', '')).strip()
        product = str(row.get('商品', '')).strip()
        payment_method = str(row.get('支付方式', '')).strip()
        transaction_id = str(row.get('交易单号', '')).strip()
        description = str(row.get('备注', '')).strip()
        
        if not trade_time or trade_time == 'nan':
            raise ValueError('交易时间缺失')
            
        # 解析收支类型
        if '入' in in_out:
            bill_type = 'income'
        elif '出' in in_out:
            bill_type = 'expense'
        else:
            bill_type = 'neutral'
            
        # 金额转换
        amount_val = float(amount) if amount and amount != 'nan' else 0.0
        
        # 支付方式映射 (复用 map_wechat_bill 中的逻辑，这里暂简略)
        payment_method_code = 'other'
        method_map = {'微信': 'wechat', '支付宝': 'alipay', '银行卡': 'bank_card', '信用卡': 'credit_card', '现金': 'cash', '花呗': 'huabei'}
        for k, v in method_map.items():
            if k in payment_method:
                payment_method_code = v
                break
                
        # 分类逻辑：如果用户填了分类，尝试匹配，否则自动分类
        final_category = auto_categorize(product, counterparty)
        
        return {
            'trade_time': pd.to_datetime(trade_time),
            'bill_type': bill_type,
            'amount': amount_val,
            'category': final_category,
            'counterparty': counterparty,
            'product_desc': product,
            'payment_method': payment_method_code,
            'status': '交易成功',
            'description': f"{description} (单号:{transaction_id})" if transaction_id else description,
            'transaction_id_for_hash': transaction_id,  # 专用字段，仅用于去重哈希计算
            'data_hash': '', 
            'source_platform': 'manual',
            'record_type': 'import',
        }
    except Exception as e:
        raise ValueError(f"解析失败: {str(e)}")

def map_wechat_bill(row):
    """映射微信账单字段"""
    # 微信账单字段顺序：交易时间,交易类型,交易对方,商品,收/支,金额(元),支付方式,当前状态,交易单号,商户单号,备注
    # 对应的索引：0,1,2,3,4,5,6,7,8,9,10
    
    # 处理交易时间
    trade_time = None
    
    # 对于字典类型的row（来自调试或某些场景）
    if isinstance(row, dict):
        # 尝试直接获取交易时间列
        if '交易时间' in row:
            trade_time = row['交易时间']
        else:
            # 遍历所有键值对，寻找符合时间格式的值
            for key, value in row.items():
                value_str = str(value).strip()
                if (len(value_str) >= 10 and '-' in value_str and 
                    any(char.isdigit() for char in value_str) and 
                    '交易时间' not in value_str):
                    trade_time = value
                    break
    # 对于Series类型的row（正常导入场景）
    else:
        # 直接通过索引获取
        try:
            trade_time = row.iloc[0]
        except:
            pass
    
    # 验证交易时间
    trade_time_str = str(trade_time).strip()
    if not trade_time_str or '交易时间' in trade_time_str or len(trade_time_str) < 10:
        raise ValueError('交易时间不能为空')
    
    # 处理收/支
    in_out = ''
    if isinstance(row, dict):
        if '收/支' in row:
            in_out = row['收/支']
        else:
            for key, value in row.items():
                value_str = str(value).strip()
                if value_str in ['收入', '支出']:
                    in_out = value
                    break
    else:
        try:
            in_out = row.iloc[4]
        except:
            pass
    
    in_out = str(in_out).strip()
    if in_out == '收入':
        bill_type = 'income'
    elif in_out == '支出':
        bill_type = 'expense'
    else:
        bill_type = 'neutral'
    
    # 处理金额
    amount = None
    if isinstance(row, dict):
        if '金额(元)' in row:
            amount = row['金额(元)']
        elif '金额' in row:
            amount = row['金额']
        else:
            for key, value in row.items():
                value_str = str(value).strip()
                if value_str and '¥' in value_str:
                    amount = value
                    break
    else:
        try:
            amount = row.iloc[5]
        except:
            pass
    
    # 处理金额字符串
    amount_str = str(amount).strip().replace('¥', '').replace(',', '')
    if not amount_str or not any(char.isdigit() for char in amount_str):
        raise ValueError('金额不能为空或无效')
    amount = float(amount_str)
    
    # 处理交易类型
    trade_type = ''
    if isinstance(row, dict):
        if '交易类型' in row:
            trade_type = row['交易类型']
        else:
            for key, value in row.items():
                if 'Unnamed: 1' in key:
                    trade_type = value
                    break
    else:
        try:
            trade_type = row.iloc[1]
        except:
            pass
    trade_type = str(trade_type).strip()
    
    # 处理交易对方
    counterparty = ''
    if isinstance(row, dict):
        if '交易对方' in row:
            counterparty = row['交易对方']
        else:
            for key, value in row.items():
                if 'Unnamed: 2' in key:
                    counterparty = value
                    break
    else:
        try:
            counterparty = row.iloc[2]
        except:
            pass
    counterparty = str(counterparty).strip()
    
    # 处理商品
    product = ''
    if isinstance(row, dict):
        if '商品' in row:
            product = row['商品']
        else:
            for key, value in row.items():
                if 'Unnamed: 3' in key:
                    product = value
                    break
    else:
        try:
            product = row.iloc[3]
        except:
            pass
    product = str(product).strip()
    
    # 处理支付方式
    payment_method = ''
    if isinstance(row, dict):
        if '支付方式' in row:
            payment_method = row['支付方式']
        else:
            for key, value in row.items():
                if 'Unnamed: 6' in key:
                    payment_method = value
                    break
    else:
        try:
            payment_method = row.iloc[6]
        except:
            pass
    payment_method = str(payment_method).strip()
    
    # 通用支付方式映射：将各种具体支付渠道映射到系统支付方式代码
    # 优先处理银行卡和转账类型
    general_payment_map = {
        # 银行卡相关（所有平台通用）
        '银行卡': 'bank_card',
        '储蓄卡': 'bank_card',
        '借记卡': 'bank_card',
        '信用卡': 'credit_card',
        '贷记卡': 'credit_card',
        # 转账相关（所有平台通用）
        '转账': 'transfer',
        '微信转账': 'transfer',
        '银行转账': 'transfer',
        '转账给朋友': 'transfer',
        '转账到银行卡': 'transfer',
        '转账到零钱通': 'transfer',
        '支付宝转账': 'transfer',
        '转账到支付宝': 'transfer',
        '转账给亲友': 'transfer',
        # 微信特有支付渠道
        '零钱': 'wechat',
        '零钱通': 'wechat',
        '微信支付': 'wechat',
        '微信红包': 'wechat',
        # 支付宝特有支付渠道
        '余额': 'alipay',
        '余额宝': 'alipay',
        '支付宝': 'alipay',
        # 其他支付方式
        '花呗': 'huabei',
        '现金': 'cash',
        '其他': 'other',
    }
    
    # 映射支付方式
    payment_method = general_payment_map.get(payment_method, payment_method)
    
    # 强制截断支付方式字段，防止数据库超长报错 (max_length=20)
    if payment_method and len(payment_method) > 20:
        payment_method = payment_method[:17] + "..."
    
    # 处理状态
    status = ''
    if isinstance(row, dict):
        if '当前状态' in row:
            status = row['当前状态']
        else:
            for key, value in row.items():
                if 'Unnamed: 7' in key:
                    status = value
                    break
    else:
        try:
            status = row.iloc[7]
        except:
            pass
    status = str(status).strip()
    
    # 处理交易单号
    transaction_id = ''
    if isinstance(row, dict):
        if '交易单号' in row:
            transaction_id = row['交易单号']
        else:
            for key, value in row.items():
                if 'Unnamed: 8' in key:
                    transaction_id = value
                    break
    else:
        try:
            transaction_id = row.iloc[8]
        except:
            pass
    transaction_id = str(transaction_id).strip()
    
    # 处理商户单号
    merchant_id = ''
    if isinstance(row, dict):
        if '商户单号' in row:
            merchant_id = row['商户单号']
        else:
            for key, value in row.items():
                if 'Unnamed: 9' in key:
                    merchant_id = value
                    break
    else:
        try:
            merchant_id = row.iloc[9]
        except:
            pass
    merchant_id = str(merchant_id).strip()
    
    # 处理备注
    description = ''
    if isinstance(row, dict):
        if '备注' in row:
            description = row['备注']
        else:
            for key, value in row.items():
                if 'Unnamed: 10' in key:
                    description = value
                    break
    else:
        try:
            description = row.iloc[10]
        except:
            pass
    description = str(description).strip()
    
    # 处理分类
    category = auto_categorize(product, counterparty)
    if '转账' in trade_type:
        category = 'transfer'
    
    return {
        'trade_time': pd.to_datetime(trade_time_str),
        'bill_type': bill_type,
        'amount': amount,
        'category': category,
        'sub_category': '',
        'counterparty': counterparty,
        'product_desc': product,
        'payment_method': payment_method,
        'status': status,
        'wechat_transaction_id': transaction_id,
        'wechat_merchant_id': merchant_id,
        'description': description,
        'source_platform': 'wechat',
        'record_type': 'import',
    }

def map_alipay_bill(row):
    """映射支付宝账单字段"""
    # 支付宝账单字段：交易时间,交易分类,交易对方,对方账号,商品说明,收/支,金额,收/付款方式,交易状态,交易订单号,商家订单号,备注
    
    # 处理交易时间 - 尝试不同的列名
    trade_time = None
    time_columns = ['交易时间', '时间']
    for col in time_columns:
        if col in row:
            trade_time = row.get(col)
            break
    
    # 如果找不到时间列，尝试使用索引0的列
    if trade_time is None:
        try:
            trade_time = row.iloc[0] if hasattr(row, 'iloc') else list(row.values())[0]
        except:
            raise ValueError('交易时间不能为空')
    
    if pd.isna(trade_time):
        raise ValueError('交易时间不能为空')
    trade_time_str = str(trade_time).strip()
    if not trade_time_str:
        raise ValueError('交易时间不能为空')
    
    # 处理收/支 - 尝试不同的列名
    in_out = None
    in_out_columns = ['收/支', '收支', '类型']
    for col in in_out_columns:
        if col in row:
            in_out = row.get(col)
            break
    
    # 如果找不到收/支列，尝试使用索引5的列
    if in_out is None:
        try:
            in_out = row.iloc[5] if hasattr(row, 'iloc') else list(row.values())[5]
        except:
            in_out = ''
    
    in_out = str(in_out).strip() if not pd.isna(in_out) else ''
    if in_out == '收入':
        bill_type = 'income'
    elif in_out == '支出':
        bill_type = 'expense'
    elif in_out == '不计收支':
        bill_type = 'neutral'
    else:
        bill_type = 'neutral'
    
    # 处理金额 - 尝试不同的列名
    amount = None
    amount_columns = ['金额', '金额(元)', '金额(￥)']
    for col in amount_columns:
        if col in row:
            amount = row.get(col)
            break
    
    # 如果找不到金额列，尝试使用索引6的列
    if amount is None:
        try:
            amount = row.iloc[6] if hasattr(row, 'iloc') else list(row.values())[6]
        except:
            raise ValueError('金额不能为空')
    
    # 无论金额是否为NaN，都先转换为字符串并去除非数字字符
    amount_str = str(amount).strip().replace('¥', '').replace(',', '')
    if not amount_str or not any(char.isdigit() for char in amount_str):
        raise ValueError('金额不能为空或无效')
    amount = float(amount_str)
    
    # 处理交易分类 - 尝试不同的列名
    trade_category = ''
    category_columns = ['交易分类', '分类', '交易类型']
    for col in category_columns:
        if col in row:
            trade_category = row.get(col)
            break
    
    # 如果找不到分类列，尝试使用索引1的列
    if trade_category == '' or pd.isna(trade_category):
        try:
            trade_category = row.iloc[1] if hasattr(row, 'iloc') else list(row.values())[1]
        except:
            trade_category = ''
    
    trade_category = str(trade_category).strip() if not pd.isna(trade_category) else ''
    
    # 处理交易对方 - 尝试不同的列名
    counterparty = ''
    counterparty_columns = ['交易对方', '对方', '收款方', '付款方']
    for col in counterparty_columns:
        if col in row:
            counterparty = row.get(col)
            break
    
    # 如果找不到交易对方列，尝试使用索引2的列
    if counterparty == '' or pd.isna(counterparty):
        try:
            counterparty = row.iloc[2] if hasattr(row, 'iloc') else list(row.values())[2]
        except:
            counterparty = ''
    
    counterparty = str(counterparty).strip() if not pd.isna(counterparty) else ''
    
    # 处理商品说明 - 尝试不同的列名
    product_desc = ''
    product_columns = ['商品说明', '商品', '描述', '备注']
    for col in product_columns:
        if col in row:
            product_desc = row.get(col)
            break
    
    # 如果找不到商品说明列，尝试使用索引4的列
    if product_desc == '' or pd.isna(product_desc):
        try:
            product_desc = row.iloc[4] if hasattr(row, 'iloc') else list(row.values())[4]
        except:
            product_desc = ''
    
    product_desc = str(product_desc).strip() if not pd.isna(product_desc) else ''
    
    # 处理分类
    category = auto_categorize(product_desc, counterparty)
    if trade_category and map_alipay_category(trade_category) != 'other':
        # 只有当支付宝分类不是"其他"时，才使用支付宝的分类，否则使用自动分类
        category = map_alipay_category(trade_category)
    
    # 处理收/付款方式 - 尝试不同的列名
    payment_method = ''
    payment_columns = ['收/付款方式', '支付方式', '付款方式']
    for col in payment_columns:
        if col in row:
            payment_method = row.get(col)
            break
    
    # 如果找不到支付方式列，尝试使用索引7的列
    if payment_method == '' or pd.isna(payment_method):
        try:
            payment_method = row.iloc[7] if hasattr(row, 'iloc') else list(row.values())[7]
        except:
            payment_method = ''
    
    payment_method = str(payment_method).strip() if not pd.isna(payment_method) else ''
    
    # 通用支付方式映射：将各种具体支付渠道映射到系统支付方式代码
    # 优先处理银行卡和转账类型
    general_payment_map = {
        # 银行卡相关（所有平台通用）
        '银行卡': 'bank_card',
        '储蓄卡': 'bank_card',
        '借记卡': 'bank_card',
        '信用卡': 'credit_card',
        '贷记卡': 'credit_card',
        # 转账相关（所有平台通用）
        '转账': 'transfer',
        '微信转账': 'transfer',
        '银行转账': 'transfer',
        '转账给朋友': 'transfer',
        '转账到银行卡': 'transfer',
        '转账到零钱通': 'transfer',
        '支付宝转账': 'transfer',
        '转账到支付宝': 'transfer',
        '转账给亲友': 'transfer',
        # 微信特有支付渠道
        '零钱': 'wechat',
        '零钱通': 'wechat',
        '微信支付': 'wechat',
        '微信红包': 'wechat',
        # 支付宝特有支付渠道
        '余额': 'alipay',
        '余额宝': 'alipay',
        '支付宝': 'alipay',
        # 其他支付方式
        '花呗': 'huabei',
        '现金': 'cash',
        '其他': 'other',
    }
    
    # 映射支付方式
    payment_method = general_payment_map.get(payment_method, payment_method)
    
    # 强制截断支付方式字段，防止数据库超长报错 (max_length=20)
    if payment_method and len(payment_method) > 20:
        payment_method = payment_method[:17] + "..."
    
    # 处理交易状态 - 尝试不同的列名
    status = ''
    status_columns = ['交易状态', '状态']
    for col in status_columns:
        if col in row:
            status = row.get(col)
            break
    
    # 如果找不到状态列，尝试使用索引8的列
    if status == '' or pd.isna(status):
        try:
            status = row.iloc[8] if hasattr(row, 'iloc') else list(row.values())[8]
        except:
            status = ''
    
    status = str(status).strip() if not pd.isna(status) else ''
    
    # 处理交易订单号 - 尝试不同的列名
    transaction_id = ''
    transaction_columns = ['交易订单号', '订单号', '交易单号']
    for col in transaction_columns:
        if col in row:
            transaction_id = row.get(col)
            break
    
    # 如果找不到交易订单号列，尝试使用索引9的列
    if transaction_id == '' or pd.isna(transaction_id):
        try:
            transaction_id = row.iloc[9] if hasattr(row, 'iloc') else list(row.values())[9]
        except:
            transaction_id = ''
    
    transaction_id = str(transaction_id).strip() if not pd.isna(transaction_id) else ''
    
    # 处理商家订单号 - 尝试不同的列名
    merchant_id = ''
    merchant_columns = ['商家订单号', '商户单号']
    for col in merchant_columns:
        if col in row:
            merchant_id = row.get(col)
            break
    
    # 如果找不到商家订单号列，尝试使用索引10的列
    if merchant_id == '' or pd.isna(merchant_id):
        try:
            merchant_id = row.iloc[10] if hasattr(row, 'iloc') else list(row.values())[10]
        except:
            merchant_id = ''
    
    merchant_id = str(merchant_id).strip() if not pd.isna(merchant_id) else ''
    
    # 处理备注 - 尝试不同的列名
    description = ''
    description_columns = ['备注', '说明']
    for col in description_columns:
        if col in row:
            description = row.get(col)
            break
    
    # 如果找不到备注列，尝试使用索引11的列
    if description == '' or pd.isna(description):
        try:
            description = row.iloc[11] if hasattr(row, 'iloc') else list(row.values())[11]
        except:
            description = ''
    
    description = str(description).strip() if not pd.isna(description) else ''
    
    return {
        'trade_time': pd.to_datetime(trade_time_str),
        'bill_type': bill_type,
        'amount': amount,
        'category': category,
        'sub_category': '',
        'counterparty': counterparty,
        'product_desc': product_desc,
        'payment_method': payment_method,
        'status': status,
        'alipay_transaction_id': transaction_id,
        'alipay_merchant_id': merchant_id,
        'description': description,
        'source_platform': 'alipay',
        'record_type': 'import',
    }

def map_alipay_category(alipay_category):
    """映射支付宝分类到系统分类"""
    category_map = {
        '餐饮美食': 'food',
        '购物': 'shopping',
        '交通出行': 'transport',
        '休闲娱乐': 'entertainment',
        '生活服务': 'utilities',
        '教育公益': 'education',
        '医疗健康': 'medical',
        '投资理财': 'finance_insurance',
        '转账': 'transfer',
        '其他': 'other'
    }
    
    return category_map.get(alipay_category, 'other')

def auto_categorize(product_desc, counterparty):
    """自动分类"""
    desc = (product_desc + ' ' + counterparty).lower()
    
    # 餐饮分类
    food_keywords = ['餐饮', '餐厅', '饭店', '奶茶', '咖啡', '麦当劳', '肯德基', '美食', '外卖', '零食', '麻辣烫', '烧鸡', '烧烤', '火锅', '快餐', '小吃', '汉堡', '披萨', '自助餐', '日料', '韩料', '西餐', '中餐', '包子', '面条', '米粉', '粥', '蛋糕', '甜品', '面包', '烘焙', '饮品', '果汁', '茶馆', '酒吧', '美团外卖', '美团到店', '饿了么', '饿了么外卖']
    if any(keyword in desc for keyword in food_keywords):
        return 'food'
    
    # 购物分类
    shopping_keywords = ['购物', '超市', '商场', '百货', '京东', '淘宝', '天猫', '拼多多', '服饰', '鞋包', '化妆品', '电器', '数码', '家居', '得物', '唯品会', '小红书', '苏宁', '国美', '亚马逊', '当当', '蘑菇街', '网易严选', '考拉海购', '小红书', '优衣库', 'ZARA', 'H&M', '屈臣氏', '丝芙兰', '名创优品', '无印良品', '宜家', '家具', '家电', '手机', '电脑', '平板', '手表', '珠宝', '首饰', '眼镜', '运动', '健身', '户外', '玩具', '乐器', '图书', '文具', '礼品', '母婴', '童装', '童鞋', '宠物用品', '汽车用品', '办公用品', '家居装饰', '厨房用品', '床上用品', '洗漱用品', '护肤品', '彩妆', '香水', '美发', '美容', '保健品', '医疗器械', '食品', '饮料', '烟酒', '生鲜', '水果', '蔬菜', '肉类', '海鲜', '零食', '坚果', '糖果', '巧克力', '饼干', '薯片', '方便食品', '速冻食品', '调味品', '粮油', '牛奶', '酸奶', '咖啡', '茶叶', '酒水', '饮料', '冰淇淋', '美团优选', '美团买菜', '京东到家', '京东超市', '天猫超市', '盒马鲜生', '叮咚买菜', '朴朴超市']
    if any(keyword in desc for keyword in shopping_keywords):
        return 'shopping'
    
    # 交通分类
    transport_keywords = ['交通', '地铁', '公交', '打车', '滴滴', '出行', '公共交通', '火车', '高铁', '飞机', '机票', '油费', '停车费', '出租车', '网约车', '共享单车', '共享电动车', '地铁卡', '公交卡', '加油', '高速', '过路费', '停车', '租车', '代驾', '物流', '快递', '货运']
    if any(keyword in desc for keyword in transport_keywords):
        return 'transport'
    
    # 娱乐旅游
    entertainment_keywords = ['娱乐', '电影', '游戏', 'KTV', '游乐', '旅游', '酒店', '公寓', '景点', '门票', '度假', '休闲', '影院', '剧院', '话剧', '歌剧', '演唱会', '音乐会', '展览', '博物馆', '美术馆', '游乐园', '主题公园', '动物园', '植物园', '水族馆', '滑雪场', '温泉', '度假村', '民宿', '客栈', '青旅', '旅行社', '旅游团', '景点门票', '演出票', '游戏', '游戏充值', '游戏装备', '电竞', '直播', '打赏']
    if any(keyword in desc for keyword in entertainment_keywords):
        return 'entertainment'
    
    # 生活服务
    utilities_keywords = ['服务', '缴费', '充值', '维修', '保养', '理发', '洗衣', '清洁', '物业', '水电', '燃气', '通讯', '宽带', '手机充值', '话费', '流量', '宽带费', '水电费', '燃气费', '物业费', '房租', '暖气费', '有线电视', '上网费', '快递费', '物流费', '洗衣费', '干洗', '理发', '美发', '美甲', '美容', '按摩', 'SPA', '健身', '瑜伽', '舞蹈', '培训', '宠物', '宠物美容', '宠物医院', '家政', '保姆', '保洁', '搬家', '维修', '装修', '装饰', '家政服务', '快递', '物流', '配送']
    if any(keyword in desc for keyword in utilities_keywords):
        return 'utilities'
    
    # 教育学习
    education_keywords = ['教育', '学习', '培训', '课程', '书籍', '教材', '学费', '考试', '辅导', '学校', '幼儿园', '小学', '中学', '高中', '大学', '研究生', '博士', '培训机构', '辅导班', '兴趣班', '补习班', '家教', '在线教育', '网课', '远程教育', '职业教育', '技能培训', '证书考试', '资格认证', '留学', '语言学习', '英语', '日语', '韩语', '法语', '德语', '西班牙语', '艺术', '音乐', '绘画', '书法', '舞蹈', '体育', '健身']
    if any(keyword in desc for keyword in education_keywords):
        return 'education'
    
    # 医疗健康
    medical_keywords = ['医疗', '健康', '医院', '诊所', '药品', '保健品', '体检', '挂号', '治疗', '医生', '护士', '药店', '药房', '医疗器械', '医疗用品', '保健品', '营养品', '维生素', '钙片', '中药', '西药', '中成药', '处方药', '非处方药', '疫苗', '注射', '输液', '手术', '住院', '门诊', '急诊', '专科', '内科', '外科', '妇科', '儿科', '眼科', '耳鼻喉科', '口腔科', '皮肤科', '骨科', '神经科', '心理科', '康复科', '理疗', '针灸', '推拿', '按摩', '体检中心', '健康管理', '保险', '医疗保险']
    if any(keyword in desc for keyword in medical_keywords):
        return 'medical'
    
    # 投资理财 - 区分收入和支出
    investment_keywords = ['理财', '投资', '基金', '股票', '余额宝', '收益', '还款', '贷款', '利息', '存款', '银行', '储蓄', '国债', '债券', '期货', '期权', '外汇', '黄金', '白银', '贵金属', '原油', '数字货币', '比特币', '以太坊', '区块链', 'P2P', '网贷', '众筹', '私募基金', '公募基金', '指数基金', '股票基金', '债券基金', '货币基金', '混合基金', '理财通', '零钱通', '余利宝', '定期', '活期', '理财计划', '投资组合', '资产配置', '分红', '股息', '利息', '收益率', '风险', '收益', '亏损', '盈利', '手续费', '佣金', '税费', '印花税', '过户费', '交易费', '管理费', '托管费', '销售服务费', '赎回费', '申购费', '认购费']
    if any(keyword in desc for keyword in investment_keywords):
        # 包含"收益"关键词的是收入，否则是支出
        if '收益' in desc or '分红' in desc or '利息' in desc:
            return 'investment_income'
        else:
            return 'finance_insurance'
    
    # 转账红包
    transfer_keywords = ['转账', '红包', '收款', '付款', '礼金', '转账给', '收到转账', '转出', '汇款', '借款', '还款', '还钱', '借钱', '礼金', '红包', '压岁钱', '份子钱', '捐款', '捐赠', '慈善', '公益', '众筹', '集资', '入股', '出资', '投资', '融资', '贷款', '放款', '还款', '利息', '本金', '罚息', '滞纳金', '违约金', '手续费', '服务费', '佣金', '税费', '印花税', '过户费', '交易费', '管理费', '托管费', '销售服务费', '赎回费', '申购费', '认购费']
    if any(keyword in desc for keyword in transfer_keywords):
        return 'transfer'
    
    # 教育公益
    education_keywords = ['教育', '学习', '培训', '课程', '书籍', '教材', '学费', '考试', '辅导', '公益', '慈善', '捐款', '捐赠', '助学', '助教', '助医', '扶贫', '救灾', '环保', '志愿者', '义工', '基金会', '慈善机构', '公益组织', '社会组织', '非政府组织', 'NGO', 'NPO', '红十字会', '希望工程', '春蕾计划', '西部计划', '支教', '支医', '支农', '法律援助', '心理援助', '灾难救援', '环境保护', '动物保护', '文化保护', '历史保护', '文物保护', '非遗保护', '扶贫开发', '乡村振兴', '社区服务', '老人服务', '儿童服务', '残疾人服务', '妇女服务', '青少年服务', '家庭服务', '婚姻服务', '就业服务', '创业服务', '职业规划', '心理咨询', '法律援助', '健康咨询', '教育咨询', '科技咨询', '文化咨询', '艺术咨询', '体育咨询', '旅游咨询', '金融咨询', '法律咨詢', '会计咨询', '税务咨询', '管理咨询', '营销咨询', '品牌咨询', '战略咨询', '人力资源咨询', '心理咨询', '健康咨询', '教育咨询', '科技咨询', '文化咨询', '艺术咨询', '体育咨询', '旅游咨询', '金融咨询', '法律咨詢', '会计咨询', '税务咨询', '管理咨询', '营销咨询', '品牌咨询', '战略咨询', '人力资源咨询']
    if any(keyword in desc for keyword in education_keywords):
        return 'education'
    
    return 'other'
