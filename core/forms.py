from django import forms


class DateRangeFilter(forms.Form):
    start_date = forms.DateField(
        required=False, input_formats=['%Y-%m-%d', '%Y/%m/%d'],
        error_messages={'invalid': '请输入有效的开始日期，格式为 YYYY/MM/DD 或 YYYY-MM-DD。'},
    )
    end_date = forms.DateField(
        required=False, input_formats=['%Y-%m-%d', '%Y/%m/%d'],
        error_messages={'invalid': '请输入有效的结束日期，格式为 YYYY/MM/DD 或 YYYY-MM-DD。'},
    )

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get('start_date'), cleaned.get('end_date')
        if start and end and start > end:
            self.add_error('end_date', '结束日期不能早于开始日期。')
        return cleaned
