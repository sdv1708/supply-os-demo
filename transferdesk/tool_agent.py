import json

import httpx

from .extraction import chat_message


class ToolCallError(Exception):
    pass


def tool(name, description, **allowed_arguments):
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
    def __init__(self, notice_id, claim):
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
        self.pending_call = None

    def choose(self, *tools):
        offered = [*tools, REVIEW]
        try:
            message = chat_message(self.messages, tools=offered, tool_choice='required', parallel_tool_calls=False)
            call, = message['tool_calls']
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
        return name, arguments, call_id

    def return_result(self, result):
        self.messages.append({'role': 'tool', 'tool_call_id': self.pending_call, 'content': json.dumps(result)})
        self.pending_call = None


def simulation_summary(result):
    return {
        'outcome': result['outcome'], 'existing_transfer_ids': [item['id'] for item in result['existing_transfers']],
        'keep_plan': {'unmet_units': result['delayed_shortage'], 'freight_cents': 0},
        'options': [{'id': option['id'], 'unmet_units': option['remaining_shortage'], **option['draft']}
                    for option in result['options']],
    }
