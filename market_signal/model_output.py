"""Bounded schema repair shared by live ratings and historical research."""
import json
import logging
from pydantic import ValidationError
from .resource_store import ResourceUnavailable

log=logging.getLogger('market_signal.model-output')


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
