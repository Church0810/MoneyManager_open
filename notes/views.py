from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from .models import Note, NoteImage
from .forms import NoteForm
from PIL import Image
import io
import datetime
from django.utils import timezone
from django.core.files.base import ContentFile

@login_required
def note_list(request):
    selected_date_str = request.GET.get('date')
    view_type = request.GET.get('view', 'week')  # 默认周视图
    
    if selected_date_str:
        try:
            selected_date = datetime.datetime.strptime(selected_date_str, '%Y-%m-%d').date()
        except ValueError:
            selected_date = timezone.now().date()
    else:
        selected_date = timezone.now().date()
    
    # 根据视图类型计算日期范围和生成日期列表
    if view_type == 'month':
        # 月视图：获取整个月的日期
        first_day_of_month = selected_date.replace(day=1)
        # 计算下个月的第一天
        if selected_date.month == 12:
            next_month = selected_date.replace(year=selected_date.year + 1, month=1, day=1)
        else:
            next_month = selected_date.replace(month=selected_date.month + 1, day=1)
        last_day_of_month = next_month - datetime.timedelta(days=1)
        
        # 获取整个月的笔记
        notes = Note.objects.filter(
            user=request.user, 
            date__range=[first_day_of_month, last_day_of_month]
        ).order_by('start_time')
        
        # 生成月日期列表
        dates = []
        current_day = first_day_of_month
        while current_day <= last_day_of_month:
            dates.append({
                'date': current_day,
                'day_name': current_day.strftime('%a'),
                'day_num': current_day.day,
                'is_today': current_day == timezone.now().date(),
                'is_selected': current_day == selected_date
            })
            current_day += datetime.timedelta(days=1)
        
        # 计算导航日期
        prev_month = first_day_of_month - datetime.timedelta(days=1)
        next_month = last_day_of_month + datetime.timedelta(days=1)
        
        nav_prev = prev_month.strftime('%Y-%m-%d')
        nav_next = next_month.strftime('%Y-%m-%d')
        
    elif view_type == 'day':
        # 日视图：只显示选中的日期
        notes = Note.objects.filter(
            user=request.user, 
            date=selected_date
        ).order_by('start_time')
        
        # 生成日日期列表（只包含1天）
        dates = [{
            'date': selected_date,
            'day_name': selected_date.strftime('%a'),
            'day_num': selected_date.day,
            'is_today': selected_date == timezone.now().date(),
            'is_selected': True
        }]
        
        # 计算导航日期
        nav_prev = (selected_date - datetime.timedelta(days=1)).strftime('%Y-%m-%d')
        nav_next = (selected_date + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
        
    else:  # 周视图
        # 计算当前周的起始和结束（周一到周日）
        start_of_week = selected_date - datetime.timedelta(days=selected_date.weekday())
        end_of_week = start_of_week + datetime.timedelta(days=6)
        
        # 获取整周的笔记
        notes = Note.objects.filter(
            user=request.user, 
            date__range=[start_of_week, end_of_week]
        ).order_by('start_time')
        
        # 生成周日期列表
        dates = []
        for i in range(7):
            day = start_of_week + datetime.timedelta(days=i)
            dates.append({
                'date': day,
                'day_name': day.strftime('%a'),
                'day_num': day.day,
                'is_today': day == timezone.now().date(),
                'is_selected': day == selected_date
            })
        
        # 计算导航日期
        nav_prev = (start_of_week - datetime.timedelta(days=7)).strftime('%Y-%m-%d')
        nav_next = (start_of_week + datetime.timedelta(days=7)).strftime('%Y-%m-%d')
    
    if request.method == 'POST':
        form = NoteForm(request.POST, request.FILES)
        if form.is_valid():
            note = form.save(commit=False)
            note.user = request.user
            
            # 处理单一时间字段
            if note.time and not (note.start_time or note.end_time):
                # 如果只填写了time字段，将其设置为开始时间和结束时间
                note.start_time = note.time
                note.end_time = note.time
            
            note.save()
            
            images = request.FILES.getlist('images')
            for image in images:
                img = Image.open(image)
                orig_format = img.format
                width, height = img.size
                new_width = max(1, width // 2)
                new_height = max(1, height // 2)
                img = img.resize((new_width, new_height), Image.LANCZOS)
                
                save_format = orig_format if orig_format else 'JPEG'
                if save_format.upper() == 'JPEG' and img.mode in ('RGBA', 'P'):
                    img = img.convert('RGB')
                
                buffer = io.BytesIO()
                img.save(buffer, format=save_format)
                buffer.seek(0)
                
                compressed_img = ContentFile(buffer.read(), name=image.name)
                NoteImage.objects.create(note=note, image=compressed_img)
            
            return redirect(f"{request.path}?date={note.date.strftime('%Y-%m-%d')}&view={view_type}")
    else:
        form = NoteForm(initial={'date': selected_date})
        
    context = {
            'notes': notes,
            'form': form,
            'selected_date': selected_date,
            'week_days': dates,  # 保持变量名不变，避免修改模板
            'hours': [str(h) for h in range(8, 21, 3)],  # 每3小时一个时间槽
            'view_type': view_type,
            'current_month': selected_date.strftime('%B %Y'),
            'prev_week': nav_prev,  # 保持变量名不变，避免修改模板
            'next_week': nav_next  # 保持变量名不变，避免修改模板
        }
    return render(request, 'notes/note_list.html', context)

@login_required
def note_edit(request, pk):
    note = get_object_or_404(Note, pk=pk, user=request.user)
    
    # 获取来源页面，用于成功后的跳转
    next_url = request.POST.get('next') or request.GET.get('next') or request.META.get('HTTP_REFERER')
    
    if request.method == 'POST':
        form = NoteForm(request.POST, request.FILES, instance=note)
        if form.is_valid():
            note = form.save(commit=False)
            
            # 处理单一时间字段同步
            if note.time and not (note.start_time or note.end_time):
                note.start_time = note.time
                note.end_time = note.time
            
            note.save()
            
            # 处理多张图片上传
            images = request.FILES.getlist('images')
            for image in images:
                # 压缩图片为原来的一半
                img = Image.open(image)
                orig_format = img.format
                width, height = img.size
                new_width = max(1, width // 2)
                new_height = max(1, height // 2)
                img = img.resize((new_width, new_height), Image.LANCZOS)
                
                # 处理透明通道问题（JPEG不支持RGBA）
                save_format = orig_format if orig_format else 'JPEG'
                if save_format.upper() == 'JPEG' and img.mode in ('RGBA', 'P'):
                    img = img.convert('RGB')
                
                # 保存压缩后的图片
                buffer = io.BytesIO()
                img.save(buffer, format=save_format)
                buffer.seek(0)
                
                # 创建新的文件名
                img_name = image.name
                compressed_img = ContentFile(buffer.read(), name=img_name)
                
                # 创建NoteImage实例
                NoteImage.objects.create(note=note, image=compressed_img)
            
            # 如果有 next_url 且不是当前编辑页本身，则跳转回来源页
            if next_url and '/edit/' not in next_url:
                return redirect(next_url)
            return redirect('notes:note_list')
    else:
        form = NoteForm(instance=note)
    return render(request, 'notes/note_edit.html', {
        'form': form, 
        'note': note,
        'next_url': next_url
    })

@login_required
def note_delete(request, pk):
    note = get_object_or_404(Note, pk=pk, user=request.user)
    # 先删除所有相关图片
    for img in note.images.all():
        img.image.delete()
    note.delete()
    return redirect('notes:note_list')

@login_required
def note_image_delete(request, image_id):
    from django.http import JsonResponse
    image = get_object_or_404(NoteImage, pk=image_id)
    # 检查图片是否属于当前用户
    if image.note.user != request.user:
        return JsonResponse({'status': 'error', 'message': '无权操作'}, status=403)
    
    # 删除图片文件
    image.image.delete()
    # 删除数据库记录
    image.delete()
    
    # 检查是否通过AJAX请求
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'status': 'success'})
    else:
        # 如果不是AJAX请求，重定向回笔记列表
        return redirect('notes:note_list')
