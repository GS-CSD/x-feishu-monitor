"""Shared model failures with local, credential-free provider diagnostics."""
from __future__ import annotations


class TranslationError(RuntimeError):
    def __init__(self, message, *, code='model_error', retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


_MESSAGES = {
    'network_error': ('模型服务网络连接失败或超时，请稍后重试。', True),
    'server_error': ('模型服务暂时故障，请稍后重试。', True),
    'service_error': ('模型服务返回失败事件，未完成本次请求；不等于网络断开。', True),
    'analysis_invalid_json': ('模型已返回文本，但分析结果不是有效 JSON。', True),
    'analysis_invalid_fields': ('分析结果缺少有效的判断或依据字段。', True),
    'analysis_invalid_confidence': ('分析置信度必须为 low、medium 或 high。', True),
    'analysis_invalid_probabilities': ('分析概率必须是 0～100 的数值，不能是字符串或布尔值。', True),
    'analysis_inconsistent_probabilities': ('分析的 24 小时概率不能大于 48 小时概率。', True),
    'rate_limit': ('模型服务请求过于频繁，请稍后重试。', True),
    'authentication_error': ('模型登录已失效，请在原生客户端重新登录。', False),
    'permission_denied': ('当前账号无权使用模型服务，请检查账号权限。', False),
    'model_unavailable': ('所选模型不存在或不受支持，请重新选择模型。', False),
    'invalid_request': ('模型请求配置不受支持，请检查模型及配置。', False),
    'output_limit': ('模型输出达到上限，未得到完整结果；请缩短输入或调整配置。', False),
    'content_filter': ('模型服务安全策略阻止了完整输出。', False),
    'invalid_response': ('模型服务未返回有效的完整文本。', False),
}
_ALIASES = {
    'rate_limit_exceeded': 'rate_limit', 'too_many_requests': 'rate_limit',
    'insufficient_quota': 'permission_denied', 'quota_exceeded': 'permission_denied',
    'invalid_api_key': 'authentication_error', 'token_expired': 'authentication_error',
    'unauthorized': 'authentication_error', 'authentication_error': 'authentication_error',
    'access_denied': 'permission_denied', 'insufficient_permissions': 'permission_denied',
    'model_not_found': 'model_unavailable', 'unsupported_model': 'model_unavailable',
    'model_not_supported': 'model_unavailable',
    'invalid_request_error': 'invalid_request', 'unsupported_parameter': 'invalid_request',
    'invalid_prompt': 'invalid_request', 'bad_request': 'invalid_request',
    'model_error': 'service_error', 'response_error': 'service_error',
    'context_length_exceeded': 'invalid_request',
    'max_output_tokens': 'output_limit', 'max_tokens': 'output_limit',
    'length': 'output_limit', 'content_policy_violation': 'content_filter',
    'internal_server_error': 'server_error', 'service_unavailable': 'server_error',
    **{code: code for code in _MESSAGES},
}


def provider_error(*, code=None, status=None, incomplete_reason=None, error_type=None, failed_event=False) -> TranslationError:
    """Only allowlisted identifiers affect diagnostics; never echo provider text."""
    # Authentication HTTP status is authoritative, even if the body is misleading.
    if status == 401:
        normalized = 'authentication_error'
    elif status == 403:
        normalized = 'permission_denied'
    else:
        normalized = next((_ALIASES[value] for value in (incomplete_reason, code, error_type)
                           if isinstance(value, str) and value in _ALIASES), None)
        if status == 429 and normalized not in ('permission_denied', 'authentication_error'):
            normalized = 'rate_limit'
        if normalized is None:
            if status == 429:
                normalized = 'rate_limit'
            elif isinstance(status, int) and 500 <= status <= 599:
                normalized = 'server_error'
            elif status in (400, 404, 405, 409, 422):
                normalized = 'invalid_request'
            elif status == 408:
                normalized = 'network_error'
            else:
                normalized = 'service_error' if failed_event else 'invalid_response'
    message, retryable = _MESSAGES[normalized]
    return TranslationError(f'{message}（{normalized}）', code=normalized, retryable=retryable)
