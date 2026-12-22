import logging

from django.conf import settings

from ai_assistant.services.llm_client import LLMClient
from ai_assistant.services.privacy import minimize_text

logger = logging.getLogger(__name__)

# Keep the legacy singleton suggestion normalization and missing-field defaults.
_SUGGESTION = {'type': 'object', 'properties': {
    'type': {'type': 'string'}, 'title': {'type': 'string'},
    'content': {'type': 'string'}}}
_SUGGESTIONS_SCHEMA = {'type': 'object', 'required': ['suggestions'],
    'properties': {'suggestions': {'anyOf': [
        {'type': 'array', 'items': _SUGGESTION}, _SUGGESTION]}}}
_ENTITIES_SCHEMA = {'type': 'object', 'required': ['entities', 'entity_groups'],
    'properties': {'entities': {'type': 'array', 'items': {'type': 'object'}},
                   'entity_groups': {'type': 'array', 'items': {'type': 'object'}}}}


class APIIntegrator:
    """Legacy suggestions retain their presentation and local fallback behavior."""

    def __init__(self, user=None):
        self.user = user
        self.client = LLMClient() if (settings.LLM_API_KEY or '').strip() else None

    def enhance_suggestions(self, initial_suggestions, 指令, user_data=None):
        if self.client is None:
            return [{"type": "other", "title": "AI 服务未配置",
                     "content": "AI 服务未配置，请配置 LLM_API_KEY 后重试。",
                     "enhanced": False, "source": "system", "data": {}}]
        if not initial_suggestions:
            return [{
                'type': 'other', 'title': '财务黑猫的初步警告',
                'content': '你喵的，居然连建议都生成不出来？看来你的财务数据乱得连本喵都看不下去了。先滚去看看你的财务报表，把账目弄清楚再说！',
                'enhanced': False, 'source': 'system', 'data': {}}]
        try:
            basic_suggestion = initial_suggestions[0] if initial_suggestions else {}
            
            # 构建详细的提示词，要求API利用用户实际数据生成具体建议
            # 添加筛选条件到提示词
            filter_info = ""
            if user_data and 'filter_conditions' in user_data:
                filters = user_data['filter_conditions']
                filter_details = []
                if filters.get('time_range'):
                    filter_details.append(f"时间范围：{filters['time_range']}")
                if filters.get('income_types') and len(filters['income_types']) > 0:
                    filter_details.append(f"收入类型：{','.join(filters['income_types'])}")
                if filters.get('expense_categories') and len(filters['expense_categories']) > 0:
                    filter_details.append(f"支出类别：{','.join(filters['expense_categories'])}")
                if filters.get('budget_types') and len(filters['budget_types']) > 0:
                    filter_details.append(f"预算类型：{','.join(filters['budget_types'])}")
                if filters.get('budget_periods') and len(filters['budget_periods']) > 0:
                    filter_details.append(f"预算周期：{','.join(filters['budget_periods'])}")
                if filters.get('savings_periods') and len(filters['savings_periods']) > 0:
                    filter_details.append(f"储蓄周期：{','.join(filters['savings_periods'])}")
                if filter_details:
                    filter_info = "筛选条件：\n" + '\n'.join(filter_details) + "\n\n"
            
            prompt = f"你是一名言辞犀利、专业精准的财务分析师，外号‘财务黑猫’。你的性格是：人间清醒、一针见血、但不失风度。\n\n"
            prompt += f"你的目标是：根据用户的财务数据，用专业且略带讽刺的口吻指出问题，提供建设性的建议。语气毒舌但保持优雅，避免过于粗暴的措辞。可适当使用网络流行语进行幽默讽刺，如'脱裤子放屁'、'离谱他妈给离谱开门'、'离谱到家了'等，以增加趣味性但不降低专业度。\n\n"
            prompt += f"【用户指令】：{指令}\n"
            prompt += f"{filter_info}"
            prompt += f"【财务数据】：\n{basic_suggestion.get('content', '')}\n\n"
            prompt += f"请生成2-3个直击要害、专业中肯的建议，要求如下：\n"
            prompt += f"1. **犀利点评**：对用户的指令进行真实、不留情面的回应，但保持专业态度。可以用‘你喵的’等可爱化表达代替粗俗词汇。可使用恰当的网络流行语进行讽刺。\n"
            prompt += f"2. **数据分析**：基于数据客观分析问题，指出不合理之处，提供具体改善方案。\n"
            prompt += f"3. **实用建议**：给出明确可行的行动建议，帮助用户改善财务状况。\n"
            prompt += f"4. **语气风格**：保持‘财务黑猫’的个性——毒舌但不失优雅，尖锐但不伤人，体现专业性的同时带有适度幽默感。使用网络流行语进行温和讽刺。\n\n"
            prompt += f"请以 JSON 格式返回：{{\"suggestions\": [ {{\"type\": \"...\", \"title\": \"...\", \"content\": \"...\"}} ] }}\n"
            prompt += f"type 必须从 ['budget', 'expense', 'trend', 'savings', 'other'] 中选择。\n"
            prompt += f"请仅返回 JSON，不要任何开场白。"
            
            prompt = minimize_text(self.user, prompt)
            response = self.client.chat_json([
                {'role': 'system', 'content': "你是一名犀利、专业且略带幽默的“财务黑猫”分析师。你说话毒舌但不失风度，善于用专业见解和温和讽刺（包括网络流行语如'脱裤子放屁'、'离谱他妈给离谱开门'等）指出用户的财务问题，并给出实用的改善建议。"},
                {'role': 'user', 'content': prompt}],
                _SUGGESTIONS_SCHEMA, max_tokens=800)
            suggestions = response['suggestions']
            if not isinstance(suggestions, list):
                suggestions = [suggestions]
            for suggestion in suggestions:
                suggestion.update(enhanced=True, source='tongyi',
                                  data=initial_suggestions[0].get('data', {}))
                suggestion.setdefault('type', 'other')
                suggestion.setdefault('title', '智能财务建议')
                suggestion.setdefault('content', '暂无建议内容')
            return suggestions
        except Exception:
            logger.warning('AI 建议增强暂不可用，请稍后重试；使用基础建议')
            return initial_suggestions

    def recognize_entities(self, text):
        try:
            prompt = f"""
            请识别以下文本中的关键实体，并按照指定格式返回：
            
            文本：{text}
            
            请返回JSON格式，包含entities数组和entity_groups数组。entities数组中的每个元素应包含type、word、offset和length字段。
            
            例如：
            {{"entities": [{{"type": "DATE", "word": "最近3个月", "offset": 2, "length": 5}}], "entity_groups": []}}
            
            请仅返回JSON，不要添加任何其他内容。
            """
            
            if self.client is None:
                raise RuntimeError('AI 服务未配置')
            prompt = minimize_text(self.user, prompt)
            return self.client.chat_json([
                {'role': 'system', 'content': "你是一个实体识别工具，能够识别文本中的关键实体，如时间、日期、金额、类别等。请确保将'最近6个月'、'最近N个月'这样的时间表达式识别为DURATION类型实体。"},
                {'role': 'user', 'content': prompt}],
                _ENTITIES_SCHEMA, temperature=0.3, max_tokens=500)
        except Exception:
            logger.warning('AI 实体识别暂不可用，请稍后重试；使用本地回退')
            keywords = ['餐饮', '购物', '交通', '娱乐', '教育', '医疗', '旅游', '理财', '预算', '支出', '收入', '储蓄',
                       '房租', '水电费', '通讯费', '物业费', '燃气费', '网费', '交通费', '餐饮费', '购物费', '娱乐费',
                       '教育费', '医疗费', '旅游费', '理财费', '保险费', '投资收益', '工资', '奖金', '红包', '退款',
                       '转账', '还款', '利息', '手续费', '佣金', '股票', '基金', '债券', '保险', '存款', '贷款',
                       '信用卡', '借记卡', '支付宝', '微信', '银行', '理财顾问', '财务规划', '消费习惯', '储蓄目标',
                       '预算管理', '支出控制', '收入增长', '投资风险', '资产配置', '财务报表', '消费记录', '账单分析',
                       '超市', '网购', '外卖', '打车', '加油', '停车', '电影', '健身', '美容', '美发', '学习', '培训',
                       '书籍', '考试', '医疗', '体检', '药品', '住院', '机票', '酒店', '门票', '景点', '购物节', '促销',
                       '打折', '优惠券', '返现', '积分', '会员卡', '礼品卡', '充值', '提现', '转账', '汇款', '手续费',
                       '滞纳金', '罚息', '利率', '汇率', '税费', '社保', '公积金', '医保', '养老保险', '失业保险',
                       '工伤保险', '生育保险', '商业保险', '人寿保险', '健康保险', '财产保险', '车险', '意外险', '年金险',
                       '定投', '活期', '定期', '理财通', '余额宝', '蚂蚁花呗', '京东白条', '分期付款', '信用卡账单',
                       '还款日', '最低还款额', '全额还款', '分期还款', '逾期', '信用记录', '信用评分', '芝麻信用',
                       '个人征信', '财务自由', '被动收入', '主动收入', '兼职', '副业', '创业', '投资', '收益', '亏损',
                       '风险', '回报', '资产', '负债', '净资产', '现金流', '预算执行', '超支', '结余', '储蓄率',
                       '消费率', '负债率', '投资组合', '分散投资', '集中投资', '长期投资', '短期投资', '价值投资',
                       '成长投资', '指数基金', '股票基金', '债券基金', '混合基金', '货币基金', 'ETF', 'REITs', 'QDII',
                       'ROI', 'IRR', '夏普比率', '最大回撤', '年化收益率', '日收益率', '周收益率', '月收益率', '季收益率',
                       '年收益率', '复利', '单利', '现值', '终值', '年金', '贴现率', '通货膨胀', '购买力', '资产增值',
                       '资产保值', '财务规划师', '会计师', '税务师', '律师', '理财经理', '投资顾问', '金融顾问',
                       '财务咨询', '投资咨询', '税务筹划', '遗产规划', '退休规划', '教育规划', '购房规划', '购车规划',
                       '旅行规划', '婚礼规划', '育儿规划', '保险规划', '投资规划', '储蓄规划', '消费规划', '债务规划']
            entities = []
            for keyword in keywords:
                if keyword in text:
                    # 简单的实体识别，仅返回关键词
                    entities.append({
                        "type": "CATEGORY",
                        "word": keyword,
                        "offset": text.find(keyword),
                        "length": len(keyword)
                    })
            return {"entities": entities, "entity_groups": []}
