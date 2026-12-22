from .data_analyzer import DataAnalyzer
from .api_integrator import APIIntegrator
from ai_assistant.services.privacy import minimize_text
from datetime import datetime, timedelta
import logging

# 配置日志
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


class SuggestionEngine:
    """智能建议引擎核心逻辑"""
    
    def __init__(self, user):
        self.user = user
        self.data_analyzer = DataAnalyzer()
        self.api_integrator = APIIntegrator(user=user)
    
    def generate_suggestions(self, 指令, start_date=None, end_date=None, budget_range=None, **kwargs):
        """生成智能建议 - 支持多种指令模式"""
        指令 = minimize_text(self.user, 指令)
        logger.info(f"开始为用户 {self.user.username} 生成智能建议，指令: {指令}")
        
        # 识别指令模式
        is_budget_diagnostic = any(word in 指令 for word in ['预算诊断', '预算分析', '预算健康', '简报', '总结', 'budget diagnostic'])
        
        # 获取所有筛选条件
        income_types = kwargs.get('income_types', [])
        expense_categories = kwargs.get('expense_categories', [])
        budget_types = kwargs.get('budget_types', [])
        budget_periods = kwargs.get('budget_periods', [])
        savings_periods = kwargs.get('savings_periods', [])
        time_range = kwargs.get('time_range', None)
        
        # 1. 设置时间范围
        if not end_date:
            end_date = datetime.now()
        if not start_date:
            if is_budget_diagnostic:
                # 预算诊断默认看本月
                start_date = datetime(end_date.year, end_date.month, 1)
            else:
                start_date = end_date - timedelta(days=90)
        
        # 处理快捷选择
        if time_range:
            logger.info(f"用户选择了快捷时间范围：{time_range}")
            # 根据快捷选择生成前缀
            time_range_map = {
                'today': '今天',
                'yesterday': '昨天',
                'this_week': '本周',
                'last_week': '上周',
                'this_month': '本月',
                'last_month': '上月',
                'this_year': '今年',
                'last_3_months': '近3个月',
                'last_6_months': '近6个月'
            }
            suggestion_prefix = f"{time_range_map.get(time_range, time_range)}的智能财务建议："
            
            # 根据time_range调整开始日期
            if time_range == 'today':
                start_date = end_date
            elif time_range == 'yesterday':
                start_date = end_date - timedelta(days=1)
            elif time_range == 'this_week':
                # 计算本周一
                day_of_week = end_date.weekday()  # 0 = 周一, 6 = 周日
                start_date = end_date - timedelta(days=day_of_week)
            elif time_range == 'last_week':
                # 计算上周
                day_of_week = end_date.weekday()
                start_date = end_date - timedelta(days=day_of_week + 7)
                end_date = end_date - timedelta(days=day_of_week + 1)
            elif time_range == 'this_month':
                start_date = datetime(end_date.year, end_date.month, 1)
            elif time_range == 'last_month':
                # 计算上月
                if end_date.month == 1:
                    start_date = datetime(end_date.year - 1, 12, 1)
                    end_date = datetime(end_date.year, 1, 0)
                else:
                    start_date = datetime(end_date.year, end_date.month - 1, 1)
                    end_date = datetime(end_date.year, end_date.month, 0)
            elif time_range == 'this_year':
                start_date = datetime(end_date.year, 1, 1)
            elif time_range == 'last_3_months':
                start_date = end_date - timedelta(days=90)
            elif time_range == 'last_6_months':
                start_date = end_date - timedelta(days=180)
        else:
            # 处理具体的开始和结束日期
            logger.info(f"使用默认时间范围：{start_date} 至 {end_date}")
            # 生成开始日期-结束日期前缀
            suggestion_prefix = f"{start_date.strftime('%Y-%m-%d')}-{end_date.strftime('%Y-%m-%d')}的智能财务建议："
        
        logger.info(f"最终建议时间范围：{start_date.strftime('%Y-%m-%d')} 至 {end_date.strftime('%Y-%m-%d')}")
        logger.info(f"建议前缀：{suggestion_prefix}")
        
        # 1. 获取用户完整财务数据，传递筛选条件
        logger.info(f"获取用户完整财务数据，用户ID: {self.user.id}, 用户名: {self.user.username}")
        logger.info(f"时间范围: {start_date} 至 {end_date}")
        logger.info(f"筛选条件: income_types={income_types}, expense_categories={expense_categories}, budget_types={budget_types}, budget_periods={budget_periods}, savings_periods={savings_periods}")
        financial_data = self.data_analyzer.get_complete_financial_data(
            self.user, 
            start_date, 
            end_date,
            income_types=income_types,
            expense_categories=expense_categories,
            budget_types=budget_types,
            budget_periods=budget_periods,
            savings_periods=savings_periods
        )
        
        logger.info(f"财务数据获取结果: has_data={financial_data.get('has_data')}, 包含summary: {'summary' in financial_data}, 包含income_summary: {'income_summary' in financial_data}, 包含expense_summary: {'expense_summary' in financial_data}")
        
        # 2. 如果是预算诊断模式，构建专门的 Prompt
        if is_budget_diagnostic:
            budget_execution = financial_data.get('budget_execution', [])
            if not budget_execution:
                return [{
                    'type': 'budget',
                    'title': '财务黑猫的怒吼',
                    'content': '你喵的，连个预算都没设，还好意思来找我要诊断？你是打算让你的钱像水一样流走吗？赶紧滚去设置一个预算，别在这儿浪费本喵的时间！',
                    'source': 'system',
                    'enhanced': False
                }]
            
            # 构建诊断提示词
            diag_prompt = "你是一名专业的财务风险管理师。请根据以下预算执行数据，识别出最急需关注的3个预算项（超支或支出过快），并给出具体的“省钱降本”行动建议。\n\n"
            diag_prompt += "预算执行数据如下：\n"
            for b in budget_execution:
                diag_prompt += f"- {b['name']} ({b['category']}): 已用{b['actual_expense']} / 总额{b['budget_amount']} ({b['execution_rate']*100:.1f}%)。时间进度：{b['time_progress']*100:.1f}%。风险等级：{b['risk_level']}。\n"
            
            diag_prompt += "\n请以 JSON 格式返回，包含 'suggestions' 数组，每个建议包含 'type' (固定为'budget'), 'title', 'content', 'risk_level' (与输入匹配)。"
            
            # 调用 API
            api_suggestions = self.api_integrator.enhance_suggestions([], diag_prompt, financial_data)
            return api_suggestions

        # 3. 分析用户选择的快捷栏类型
        selected_types = []
        if income_types:
            selected_types.append('income')
        if expense_categories:
            selected_types.append('expense')
        if budget_types or budget_periods:
            selected_types.append('budget')
        if savings_periods:
            selected_types.append('savings')
        
        # 如果没有选择任何类型，默认生成所有类型
        if not selected_types:
            selected_types = ['income', 'expense', 'budget', 'savings']
        
        logger.info(f"用户选择的建议类型：{selected_types}")
        
        # 4. 生成数据库字段映射的筛选条件
        logger.info("生成数据库字段映射的筛选条件")
        db_filter_conditions = {
            'income_types': income_types,
            'expense_categories': expense_categories,
            'budget_types': budget_types,
            'budget_periods': budget_periods,
            'savings_periods': savings_periods,
            'time_range': time_range,
            'start_date': start_date.strftime('%Y-%m-%d'),
            'end_date': end_date.strftime('%Y-%m-%d')
        }
        
        # 5. 获取数据库字段信息，用于API调用
        logger.info("获取数据库字段信息")
        db_fields = self._get_database_fields()
        
        # 6. 生成基础建议 - 基于用户实际财务数据
        logger.info("生成基础建议")
        
        # 获取用户实际财务数据
        total_income = financial_data.get('summary', {}).get('total_income', 0)
        total_expense = financial_data.get('summary', {}).get('total_expense', 0)
        net_savings = financial_data.get('summary', {}).get('net_savings', 0)
        
        # 获取更详细的财务数据，用于生成更具体的建议
        income_summary = financial_data.get('income_summary', {})
        expense_summary = financial_data.get('expense_summary', {})
        expense_breakdown = expense_summary.get('category_breakdown', {})
        
        # 根据用户实际数据生成详细的基础建议
        basic_content = f"{suggestion_prefix}\n"
        basic_content += f"根据您 {start_date.strftime('%Y-%m-%d')} 至 {end_date.strftime('%Y-%m-%d')} 的财务数据分析：\n\n"
        
        # 添加详细的收支分析
        basic_content += f"1. 收支概况：\n"
        basic_content += f"   - 总收入：{total_income} 元\n"
        basic_content += f"   - 总支出：{total_expense} 元\n"
        basic_content += f"   - 净储蓄：{net_savings} 元\n"
        
        if total_income > 0:
            savings_rate = (net_savings / total_income) * 100
            basic_content += f"   - 储蓄率：{savings_rate:.1f}%\n\n"
        
        # 添加收入分析
        if income_summary:
            income_breakdown = income_summary.get('category_breakdown', {})
            if income_breakdown:
                basic_content += f"2. 收入分析：\n"
                for category, amount in income_breakdown.items():
                    percentage = (amount / total_income) * 100 if total_income > 0 else 0
                    basic_content += f"   - {category}：{amount} 元 ({percentage:.1f}%)\n"
                basic_content += "\n"
        
        # 添加支出分析
        if expense_breakdown:
            basic_content += f"3. 支出分析：\n"
            for category, amount in expense_breakdown.items():
                percentage = (amount / total_expense) * 100 if total_expense > 0 else 0
                basic_content += f"   - {category}：{amount} 元 ({percentage:.1f}%)\n"
            basic_content += "\n"
        
        # 添加基于实际数据的初步建议
        basic_content += f"4. 财务黑猫的初步警告：\n"
        if net_savings > 0:
            basic_content += "   - 哼，居然还有点剩钱？别以为这就安全了，如果你喵的不去好好规划，这些钱迟早会被你莫名其妙地花光。滚去投资或者存起来，别让本喵看到你乱买东西！\n"
        else:
            basic_content += "   - 看看你的财务惨相！入不敷出！你喵的到底在干什么？你的钱都长翅膀飞了吗？立刻、马上，滚去削减那些愚蠢的支出，否则你下个月就得喝西北风了！\n"
        
        basic_content += "   - 听着，死人类，定期看报表是你的义务，不是本喵给你的恩赐。\n"
        basic_content += "   - 还没破产就赶紧去存钱，别等饿死的时候才来求我。\n"
        
        basic_suggestions = [{ 
            'type': selected_types[0] if selected_types else 'other',
            'title': f'{suggestion_prefix}',
            'content': basic_content,
            'source': 'system',
            'enhanced': False,
            'data': {
                'total_income': total_income,
                'total_expense': total_expense,
                'net_savings': net_savings,
                'income_summary': income_summary,
                'expense_summary': expense_summary
            }
        }]
        
        # 7. 调用通义千问API生成建议 - 直接返回API原始内容
        logger.info("调用通义千问API生成建议 - 直接返回原始内容")
        try:
            # 构建API调用的数据，包含数据库字段信息
            api_data = {
                'financial_data': financial_data,
                'filter_conditions': db_filter_conditions,
                'db_fields': db_fields,
                'selected_types': selected_types
            }
            
            # 详细记录调用前的准备信息
            print(f"\n===== API调用前准备 =====")
            print(f"基础建议：{basic_suggestions}")
            print(f"用户指令：{指令}")
            print(f"API数据：{api_data}")
            logger.info(f"API调用准备完成，用户指令：{指令}")
            
            # 调用API生成建议
            api_suggestions = self.api_integrator.enhance_suggestions(basic_suggestions, 指令, api_data)
            
            # 详细记录API返回结果
            print(f"\n===== API返回结果 =====")
            print(f"API返回类型：{type(api_suggestions)}")
            print(f"API返回内容：{api_suggestions}")
            logger.info(f"API调用成功，返回类型：{type(api_suggestions)}")
            
            # 确保api_suggestions是列表
            if not isinstance(api_suggestions, list):
                print(f"API返回的不是列表，转换为列表")
                logger.info(f"API返回的不是列表，转换为列表")
                # 简单转换为列表格式
                if isinstance(api_suggestions, dict):
                    # 如果是字典，直接作为单个建议
                    api_suggestions = [api_suggestions]
                else:
                    # 其他类型，转换为字符串建议
                    api_suggestions = [{"type": "other", "title": "API建议", "content": str(api_suggestions), "source": "tongyi"}]
            
            # 简单处理，确保每个建议都有基本字段
            for suggestion in api_suggestions:
                if isinstance(suggestion, dict):
                    # 确保基本字段存在
                    if 'type' not in suggestion:
                        suggestion['type'] = 'other'
                    if 'title' not in suggestion:
                        suggestion['title'] = '智能财务建议'
                    if 'content' not in suggestion:
                        suggestion['content'] = '暂无建议内容'
                    if 'source' not in suggestion:
                        suggestion['source'] = 'tongyi'
                else:
                    # 如果不是字典，转换为字典
                    api_suggestions[api_suggestions.index(suggestion)] = {
                        "type": "other",
                        "title": "API建议",
                        "content": str(suggestion),
                        "source": "tongyi"
                    }
            
            return api_suggestions
        except Exception as e:
            logger.error(f"API调用异常：{e}，将生成基于用户实际数据的建议")
            print(f"API调用异常：{e}")
            # 发生异常时，直接使用基于用户实际数据的基础建议
            print(f"使用基于用户实际数据的基础建议：{basic_suggestions}")
            return basic_suggestions
    
    def _get_database_fields(self):
        """获取数据库字段信息，根据实际模型定义返回准确的字段信息"""
        # 基于实际模型定义的数据库字段信息
        db_fields = [
            {'table': 'bills_billrecord', 'field': 'id', 'type': 'integer', 'description': '账单记录ID'},
            {'table': 'bills_billrecord', 'field': 'trade_time', 'type': 'datetime', 'description': '交易时间'},
            {'table': 'bills_billrecord', 'field': 'bill_type', 'type': 'string', 'description': '收支类型（income/expense/neutral）'},
            {'table': 'bills_billrecord', 'field': 'amount', 'type': 'decimal', 'description': '交易金额'},
            {'table': 'bills_billrecord', 'field': 'category', 'type': 'string', 'description': '交易类别，收入类别包括：工资(salary)、奖金(bonus)等；支出类别包括：购物消费(shopping)、餐饮美食(food)等'},
            {'table': 'bills_billrecord', 'field': 'record_type', 'type': 'string', 'description': '记录类型（import/manual）'},
            {'table': 'bills_billrecord', 'field': 'source_platform', 'type': 'string', 'description': '来源平台（wechat/alipay/manual）'},
            {'table': 'bills_billrecord', 'field': 'payment_method', 'type': 'string', 'description': '支付方式'},
            {'table': 'bills_incomecategory', 'field': 'id', 'type': 'integer', 'description': '收入分类ID'},
            {'table': 'bills_incomecategory', 'field': 'name', 'type': 'string', 'description': '收入分类名称（如：工资、奖金）'},
            {'table': 'bills_incomecategory', 'field': 'code', 'type': 'string', 'description': '收入分类代码（如：salary、bonus）'},
            {'table': 'bills_budget', 'field': 'id', 'type': 'integer', 'description': '预算ID'},
            {'table': 'bills_budget', 'field': 'category', 'type': 'string', 'description': '预算类别'},
            {'table': 'bills_budget', 'field': 'amount', 'type': 'decimal', 'description': '预算金额'},
            {'table': 'bills_budget', 'field': 'period', 'type': 'string', 'description': '预算周期（每日/每周/每月/每季度/每年）'},
            {'table': 'bills_budget', 'field': 'start_date', 'type': 'date', 'description': '预算开始日期'},
            {'table': 'bills_budget', 'field': 'end_date', 'type': 'date', 'description': '预算结束日期'},
            {'table': 'bills_savingplan', 'field': 'id', 'type': 'integer', 'description': '储蓄计划ID'},
            {'table': 'bills_savingplan', 'field': 'amount', 'type': 'decimal', 'description': '储蓄金额'},
            {'table': 'bills_savingplan', 'field': 'period', 'type': 'string', 'description': '储蓄周期（每日/每周/每月/每季度/每年）'},
            {'table': 'bills_savingplan', 'field': 'goal', 'type': 'string', 'description': '储蓄目标'}
        ]
        
        # 转换为适合API使用的格式
        return [{f"{field['table']}.{field['field']}": field['description']} for field in db_fields]
