"""Atomic import of exported files; no model calls and no partial batches."""
import csv
import hashlib
from uuid import uuid4
from io import StringIO
from decimal import Decimal, InvalidOperation
from pathlib import Path
import pandas as pd
from django.contrib.auth import get_user_model
from django.db import transaction
from bills.models import BillRecord
from ai_assistant.services.batch_classification import FALLBACK, apply_rules, job_status, start_job
from ai_assistant.hooks import budget_recalculation_requested


class ImportFailure(ValueError):
    pass


def read_file(file):
    suffix = Path(file.name).suffix.lower()
    if file.size > 10 * 1024 * 1024: raise ImportFailure('文件超过10MB。')
    if suffix == '.csv':
        raw = file.read(); text = None
        for encoding in ('utf-8-sig', 'gb18030'):
            try: text = raw.decode(encoding); break
            except UnicodeDecodeError: pass
        if text is None or '\x00' in text: raise ImportFailure('编码无效，请重新导出CSV。')
        lines = text.splitlines(keepends=True); header = None
        for i, line in enumerate(lines):
            if '交易时间' in line and ('金额' in line) and ('交易对方' in line): header = i; break
        if header is None: raise ImportFailure('缺少账单表头。')
        sep = '\t' if lines[header].count('\t') > lines[header].count(',') else ','
        content = ''.join(lines[header:])
        reader = csv.reader(StringIO(content, newline=''), delimiter=sep, strict=True)
        try:
            columns = [value.strip() for value in next(reader)]
            row_lines = []
            rows = []
            while True:
                line_no = header + reader.line_num + 1
                row = next(reader, None)
                if row is None:
                    break
                if not any(value.strip() for value in row) or is_footer(row[0]):
                    continue
                if len(row) != len(columns):
                    raise ImportFailure(f'第 {line_no} 行列数不完整或超出，请检查表头与数据行。')
                row_lines.append(line_no)
                rows.append(row)
        except csv.Error:
            raise ImportFailure(f'第 {header + reader.line_num} 行 CSV 格式无效，请检查引号与分隔符。') from None
        frame = pd.DataFrame(rows, columns=columns)
        frame.attrs['source_lines'] = row_lines
    elif suffix == '.xlsx':
        raw = pd.read_excel(file, header=None, dtype=str, keep_default_na=False)
        header = next((i for i, row in raw.iterrows() if '交易时间' in row.values), None)
        if header is None: raise ImportFailure('缺少账单表头。')
        frame = raw.iloc[header + 1:].copy(); frame.columns = raw.iloc[header].values
        frame.attrs['source_lines'] = [index + 1 for index in frame.index]
    elif suffix == '.pdf':
        raise ImportFailure('暂不支持 PDF，请导出 CSV 或 XLSX。')
    else:
        raise ImportFailure('格式不支持，请重新导出CSV或XLSX。')
    frame.columns = [str(c).strip().lstrip('\ufeff') for c in frame.columns]
    columns = set(frame.columns)
    kind = ('alipay' if '交易订单号' in columns else
            'wechat' if {'当前状态', '商户单号'} & columns else 'standard')
    status_column = {'alipay': '交易状态', 'wechat': '当前状态'}.get(kind)
    if status_column and status_column not in columns:
        raise ImportFailure(f'账单表头缺少必要字段「{status_column}」。')
    required = {'交易时间','交易对方','收/支'}
    if not required <= columns or not ({'金额','金额(元)'} & columns): raise ImportFailure('账单字段不完整。')
    return frame, kind


def is_footer(first_cell):
    return str(first_cell).lstrip().startswith(('---', '支出：', '收入：', '合计', '特别提示'))


def blank_report():
    return dict(total_records=0, success_count=0, duplicate_count=0, filtered_count=0,
                filtered_by_amount=0, filtered_by_status=0, duplicate_notice='',
                error_count=0, errors=[], other_count=0, other_percentage='0.00')


def import_frame(frame, kind, user, report, imported, import_batch):
    # Import here to retain existing provider field mapping without a cycle.
    from bills.views import map_standard_bill, map_alipay_bill, map_wechat_bill
    mapper = {'standard':map_standard_bill,'alipay':map_alipay_bill,'wechat':map_wechat_bill}.get(kind)
    if mapper is None: raise ImportFailure('无法识别账单格式。')
    for position, (index, row) in enumerate(frame.iterrows()):
        values = [str(v).strip() for v in row.values]
        if not any(values) or is_footer(row.get('交易时间', '')):
            continue
        status_column = next((name for name in ('交易状态', '当前状态') if name in row), None)
        if status_column and not str(row[status_column]).strip():
            source_lines = frame.attrs.get('source_lines')
            line_no = source_lines[position] if source_lines else index + 2
            raise ImportFailure(f'第 {line_no} 行缺少必要字段「{status_column}」。')
        report['total_records'] += 1
        raw_amount = str(row.get('金额',row.get('金额(元)',''))).strip().replace('¥','').replace('￥','').replace(',','')
        try:
            amount = Decimal(raw_amount)
            if not amount.is_finite(): raise InvalidOperation
        except InvalidOperation: raise ImportFailure('金额无法解析，请重新导出标准格式。') from None
        status = str(row.get('交易状态',row.get('当前状态','交易成功'))).strip()
        successful = status == '交易成功' or (kind == 'wechat' and status == '支付成功')
        if amount <= 0 or not successful:
            report['filtered_count'] += 1
            report['filtered_by_amount' if amount <= 0 else 'filtered_by_status'] += 1
            continue
        if amount > Decimal('9999999999.99') or amount != amount.quantize(Decimal('.01')):
            raise ImportFailure('金额超出范围或小数位数无效。')
        # The WeChat mapper uses column names only for dictionaries.
        data = mapper(row.to_dict() if kind == 'wechat' else row)
        tid = data.get('wechat_transaction_id') or data.get('alipay_transaction_id') or data.pop('transaction_id_for_hash',None)
        data.pop('transaction_id_for_hash',None)
        legacy_amount = data['amount']
        # Keep platform transaction-id hashes stable. Fallback notes distinguish
        # two real transactions with identical second/amount/counterparty.
        if tid and str(tid).lower() not in ('nan','none') and len(str(tid)) > 5:
            identity = f'{user.pk}-tid-{tid}'
        else:
            identity = f"{user.pk}-{data['trade_time']}-{legacy_amount}-{data['counterparty']}"
            note = str(row.get('备注','')).strip()
            if note: identity += '-note-' + note
        digest = hashlib.sha256(identity.encode()).hexdigest()
        # Includes deleted history solely for uniqueness; never returns its data.
        if BillRecord.objects.filter(user=user,data_hash=digest).exists():
            report['duplicate_count'] += 1
            continue
        data.update(user=user, amount=amount, data_hash=digest, record_type='import', status='交易成功',
                    import_batch=import_batch)
        bill = BillRecord(**data)
        bill.category = FALLBACK[bill.bill_type]
        bill.save()
        imported.append(bill)
        report['success_count'] += 1


def finish(report):
    report['other_percentage'] = format(Decimal(report['other_count']) / max(1, report['success_count']) * 100,'.2f')
    if report['duplicate_count']:
        report['duplicate_notice'] = ('重复账单已跳过。同秒同金额同对方的不同交易，'
                                      '可修改备注后重新导入；有平台单号时按单号去重。')
    return report


def import_files(files, user):
    return import_frames((read_file(file) for file in files), user)


def import_frames(frames, user):
    report = blank_report()
    imported = []
    import_batch = uuid4().hex
    try:
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=user.pk)
            for frame, kind in frames:
                import_frame(frame, kind, user, report, imported, import_batch)
            if imported:
                job = apply_rules(user, imported)
                report['job_id'] = job.pk
                report.update(job_status(job))
                if job.status == 'queued':
                    transaction.on_commit(lambda: start_job(job.pk, user))
    except ImportFailure:
        raise
    except Exception:
        raise ImportFailure('导入失败，整批已回滚，请重新导出标准CSV/XLSX格式。') from None
    transaction.on_commit(lambda: budget_recalculation_requested.send_robust(sender=import_files, user_id=user.pk, bill_id=None))
    return finish(report)
