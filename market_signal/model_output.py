"""Bounded schema repair shared by live ratings and historical research."""
import json
import logging
from pydantic import ValidationError
from .resource_store import ResourceUnavailable

log=logging.getLogger('market_signal.model-output')

# Only apply to reader-facing prose. Keep data extraction and registered experiments unchanged.
PLAIN_ZH = (
    '写给平时关注市场的中文读者。只调整文字表达，保留要求的字段、评级规则、引用和字数限制。'
    '先用一句短话回答问题，再挑最关键的事实，说明它为什么会影响判断。'
    '写清谁在涨跌、和谁比、看多长时间。把专业术语解释为对企业或市场的具体影响，'
    '区分高于预期与比上期增长。不要堆术语或在正文罗列内部编号。'
    '有分歧就写哪两点不一致，资料不足就说缺什么。需要反证时写“如果……，我会重新考虑”，'
    '给出能观察到的具体变化，别只写“持续关注”。不要编造数字、因果关系或买卖建议。'
)


def json_instructions(instructions,model):
    return instructions+'\n输出必须符合此 JSON Schema：'+json.dumps(model.model_json_schema(),ensure_ascii=False)


def validated_json(request,agent,instructions,packet,model,max_tokens,context):
    instructions=json_instructions(instructions,model)
    for attempt in range(2):
        model_name,content=request(agent,instructions,packet,max_tokens,temperature=0)
        try:return model_name,model.model_validate_json(content)
        except ValidationError as exc:
            fields=sorted({'.'.join(map(str,error['loc'])) or ('JSON' if error['type']=='json_invalid' else '评级契约')
                           for error in exc.errors(include_input=False)})
            messages=[error['msg'][:240] for error in exc.errors(include_input=False)[:6]]
            log.warning('%s format validation failed fields=%s reasons=%s',context,','.join(fields),';'.join(messages))
            if attempt:raise ResourceUnavailable(context+'输出字段格式未通过校验：'+','.join(fields)+'。') from None
            instructions+='\n上次输出以下字段未通过校验：'+','.join(fields)+'；原因：'+'；'.join(messages)+'。请按允许编号修正引用、类型、枚举或长度。'
