import json

import httpx

from . import llm


class ToolCallError(Exception):
    pass


def tool(name: str, description: str, **allowed_arguments: list[str]) -> dict:
    return {'type': 'function', 'function': {
        'name': name, 'description': description, 'strict': True,
        'parameters': {'type': 'object', 'additionalProperties': False, 'required': list(allowed_arguments),
                       'properties': {key: {'type': 'string', 'enum': values} for key, values in allowed_arguments.items()}},
    }}


REVIEW = tool(
    'request_review', 'Pause before drafting when the validated evidence or planning result needs operator review.',
    reason=['unclear_evidence', 'unclear_planning_result'],
)


class TransferAgent:
    def __init__(self, notice_id: str, claim):
        self.messages = [{
            'role': 'system',
            'content': (
                'Work one supplier delay case. These are validated case facts and tool results. '
                'First resolve the purchase order, then simulate the delay when the match is unique. '
                'After simulation, compare keeping the plan with the feasible transfer timings. '
                'Prefer the fewest missed units, then the lowest freight cost, then the earliest dispatch. '
                'Draft the best feasible improvement for the operator to approve. Close without a transfer '
                'when the simulation shows that no useful transfer is available. Use the review tool '
                'only when evidence or the outcome needs human interpretation.'
            ),
        }, {'role': 'user', 'content': json.dumps({
            'notice_id': notice_id,
            'claim': claim.model_dump(exclude={'evidence', 'reason'}),
        })}]
        self.pending_call: str | None = None

    def choose(self, *tools: dict) -> tuple[str, dict, str, dict]:
        offered = [*tools, REVIEW]
        try:
            response = llm.complete(
                self.messages, task='agent', tools=offered, tool_choice='required', parallel_tool_calls=False,
            )
            calls = response.message.get('tool_calls') or []
            if len(calls) != 1:
                raise ValueError('Expected exactly one tool call')
            call = calls[0]
            name = call['function']['name']
            call_id = call['id']
            arguments = json.loads(call['function']['arguments'])
            parameters = next(item['function']['parameters'] for item in offered if item['function']['name'] == name)
            if (call.get('type') != 'function' or not isinstance(call_id, str) or not call_id
                    or not isinstance(arguments, dict) or set(arguments) != set(parameters['required'])
                    or any(value not in parameters['properties'][key]['enum'] for key, value in arguments.items())):
                raise ValueError('Invalid call arguments')
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, StopIteration) as exc:
            raise ToolCallError('The AI could not return an allowed tool call. Analyze the email again to retry.') from exc
        self.pending_call = call_id
        self.messages.append({'role': 'assistant', 'content': None, 'tool_calls': [call]})
        return name, arguments, call_id, response.meta

    def return_result(self, result: dict) -> None:
        self.messages.append({'role': 'tool', 'tool_call_id': self.pending_call, 'content': json.dumps(result)})
        self.pending_call = None
