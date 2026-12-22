from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone

class Note(models.Model):
    CATEGORY_CHOICES = [
        ('work', 'Work'),
        ('personal', 'Personal'),
        ('education', 'Education'),
        ('other', 'Other'),
    ]
    
    # 分类到颜色的映射
    CATEGORY_COLOR_MAP = {
        'work': '#3498db',
        'personal': '#05CD99',
        'education': '#FFB547',
        'other': '#E0E7FF',
    }
    
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notes')
    title = models.CharField(max_length=200, blank=True, null=True)
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    date = models.DateField(default=timezone.now)
    start_time = models.TimeField(null=True, blank=True) # 向后兼容
    end_time = models.TimeField(null=True, blank=True) # 向后兼容
    time = models.TimeField(null=True, blank=True) # 新增：单一时间字段
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='other')
    color = models.CharField(max_length=20, default='#E0E7FF') # Default pastel blue
    
    def save(self, *args, **kwargs):
        # 根据分类自动设置颜色
        if self.category in self.CATEGORY_COLOR_MAP:
            self.color = self.CATEGORY_COLOR_MAP[self.category]
        super().save(*args, **kwargs)
    
    def __str__(self):
        return self.title or f'Note {self.id}'
    
    class Meta:
        ordering = ['-updated_at']

class NoteImage(models.Model):
    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name='images')
    image = models.ImageField(upload_to='notes/images/')
    created_at = models.DateTimeField(auto_now_add=True)
    
    def __str__(self):
        return f'Image for {self.note.id}'
