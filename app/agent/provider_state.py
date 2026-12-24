"""What the provider did to a request, measured from its usage report (provider-state-001).

The host estimates each request it sends (``ContextBuilder.estimate_tokens`` over the serialized
messages and tools, about four characters a token, so slightly high). The ratio of the provider's
reported prompt tokens to that estimate tells three relay states apart that the 4c holdout rerun
showed (docs/provider_state_plan.md): a large hidden addition, a small one, and part of the request
dropped. Only numbers and model names are used; never request or response text.
"""

from __future__ import annotations

# Bands of reported / estimated prompt tokens. The estimate runs high, so a direct endpoint lands
# near or a little under 1; the lower bound leaves room for that. On small first requests (tool
# definitions and Chinese text) it runs about 25% high: a relay that added nothing reported 0.78,
# while requests that really lost content reported 0.52-0.65 (D-121, docs/provider_dropped_plan.md).
DROPPED_BELOW = 0.7      # the provider counted much less than we sent: content was probably dropped
PLAIN_BELOW = 1.5        # about what we sent
PADDED_BELOW = 4.0       # a small hidden addition (about 4,000 tokens on a 2,500-token request)
STATES = ('dropped', 'plain', 'padded', 'heavy', 'unknown')
ANOMALIES = ('dropped',)
MAX_REPORTED_NAMES = 3
MAX_NAME_CHARS = 60


def ratio(reported, estimate) -> float | None:
    """Reported over estimated prompt tokens, two decimals; None when either is missing."""
    if type(reported) is not int or type(estimate) is not int or reported < 0 or estimate <= 0:
        return None
    return round(reported / estimate, 2)


def band(value: float | None) -> str:
    if value is None:
        return 'unknown'
    if value < DROPPED_BELOW:
        return 'dropped'
    if value < PLAIN_BELOW:
        return 'plain'
    if value < PADDED_BELOW:
        return 'padded'
    return 'heavy'


def different_model(requested, reported) -> bool:
    """True when the provider named another model. A dated or versioned name of the same model
    (requested gpt-4o, reported gpt-4o-2024-08-06) is the same model; missing names never count."""
    if not requested or not reported:
        return False
    asked, got = requested.strip().lower(), reported.strip().lower()
    return not (got == asked or got.startswith(asked + '-') or got.startswith(asked + '@')
                or got.endswith('/' + asked))


def substituted(requested, reported, accepted=()) -> bool:
    """True when the provider named another model outside the accepted list (D-107)."""
    if not different_model(requested, reported):
        return False
    for item in accepted or ():
        if item and not different_model(item, reported):
            return False
    return True


def _names(values) -> list[str]:
    """Deduplicated short model names in appearance order, bounded for notices and reports."""
    seen: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text:
            continue
        text = text[:MAX_NAME_CHARS]
        if text not in seen:
            seen.append(text)
            if len(seen) >= MAX_REPORTED_NAMES:
                break
    return seen


def hidden_tokens(reported, estimate) -> int | None:
    """Reported minus estimated prompt tokens (what a relay added; negative when the estimate ran
    high); None when either is missing (D-121)."""
    if type(reported) is not int or type(estimate) is not int or reported < 0 or estimate <= 0:
        return None
    return reported - estimate


def comparable_estimate(reported, estimate, tools_estimate) -> int | None:
    """The estimate to compare with the report of a request whose tools were withheld (D-145).

    Such a request still carries the tool definitions (for the prompt cache, D-057) with tool_choice
    'none', and a provider may or may not count them. Any report between the messages alone and the
    messages plus the tools is right, so the nearest number of that range is compared: inside it the
    ratio is 1; below it only the messages count, so dropped content still shows; above it the whole
    estimate counts, as in any other request."""
    if type(estimate) is not int or type(reported) is not int or type(tools_estimate) is not int \
            or reported < 0 or tools_estimate <= 0:
        return estimate
    return min(estimate, max(reported, estimate - tools_estimate))


def _median(values) -> int | None:
    numbers = sorted(value for value in values if type(value) is int)
    if not numbers:
        return None
    middle = len(numbers) // 2
    if len(numbers) % 2:
        return numbers[middle]
    return int((numbers[middle - 1] + numbers[middle]) / 2)


def summary(ratios, requested_models, response_models, accepted=None, hidden=None) -> dict:
    """The run's provider state: the first call's band (it carries the provider's fixed addition
    before caches and tool results), every band seen in order, and whether any response named an
    unaccepted model different from the one requested (names only, no judgement).

    hidden: per-call reported minus estimated prompt tokens. Recorded with its median only; it never
    changes the bands, the anomaly or the notice, since a direct endpoint adds nothing (D-121)."""
    states = [band(value) for value in ratios]
    seen = list(dict.fromkeys(states))
    accepted_list = list(accepted) if accepted is not None else []
    requested_sub, response_sub = [], []
    for index, (asked, got) in enumerate(zip(requested_models, response_models)):
        allow = accepted_list[index] if index < len(accepted_list) else ()
        if substituted(asked, got, allow):
            requested_sub.append(asked)
            response_sub.append(got)
    mismatch = bool(response_sub)
    result = {'state': states[0] if states else 'unknown', 'states': seen,
              'ratios': list(ratios), 'model_mismatch': mismatch,
              'requested_names': _names(requested_sub),
              'response_names': _names(response_sub),
              'anomaly': mismatch or any(state in ANOMALIES for state in seen)}
    hidden_list = [value if type(value) is int else None for value in hidden or ()]
    result['hidden'] = hidden_list
    result['hidden_median'] = _median(hidden_list)
    # Host-authored Chinese text for the web page, which cannot call notice() itself.
    result['notice'] = notice(result)
    return result


def notice(provider: dict | None) -> str | None:
    """One line for the command line and the web page when something looks wrong, else None."""
    if not isinstance(provider, dict) or not provider.get('anomaly'):
        return None
    parts = []
    if 'dropped' in (provider.get('states') or ()):
        parts.append('服务商报告的提示令牌少于本机发出的内容，部分请求可能被丢弃')
    if provider.get('model_mismatch'):
        asked = _names(provider.get('requested_names') or ())
        got = _names(provider.get('response_names') or ())
        if asked and got:
            parts.append(f'请求的是 {"、".join(asked)}，服务商用 {"、".join(got)} 回答')
        else:
            parts.append('服务商回答所用的模型和请求的不同')
    return '注意：' + '；'.join(parts) + '，本次结果可能不可靠。' if parts else None
