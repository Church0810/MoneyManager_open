from django import forms
from .models import Note

class NoteForm(forms.ModelForm):
    class Meta:
        model = Note
        fields = ['title', 'content', 'date', 'time', 'start_time', 'end_time', 'category']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'),
            'time': forms.TimeInput(attrs={'type': 'time', 'class': 'form-control', 'placeholder': '单一时间点'}),
            'start_time': forms.TimeInput(attrs={'type': 'time', 'class': 'form-control', 'placeholder': '开始时间（可选）'}),
            'end_time': forms.TimeInput(attrs={'type': 'time', 'class': 'form-control', 'placeholder': '结束时间（可选）'}),
            'category': forms.Select(attrs={'class': 'form-control'}),
            'content': forms.Textarea(attrs={'rows': 4, 'class': 'form-control', 'placeholder': '写下你的小记...'}),
            'title': forms.TextInput(attrs={'class': 'form-control', 'placeholder': '标题（可选）'}),
        }