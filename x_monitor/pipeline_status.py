"""Read-only, credential-free explanation of the latest post's original pipeline."""
import json
from pathlib import Path

from .delivery import configured_bots, latest_tweet, target_delivery
from .model_retry import public_stage


def pipeline_status(state, root):
    root = Path(root)
    tweet = latest_tweet(state)
    if tweet is None:
        return {name: {'status': 'idle', 'label': '暂无推文'} for name in ('translation', 'analysis', 'delivery')} | {'message': '采集到推文后会显示处理进度。'}
    try:
        path = root / 'translation.json'
        config = json.loads(path.read_text()) if path.exists() else {}
        model_enabled = isinstance(config, dict) and config.get('enabled') is True
        bots = [bot for bot in configured_bots(root / 'delivery.json') if bot['enabled']]
    except (OSError, ValueError, RuntimeError):
        return {name: {'status': 'unknown', 'label': '无法核实'} for name in ('translation', 'analysis', 'delivery')} | {'message': '模型或机器人配置暂时不可读；未修改配置。'}
    translation = public_stage(tweet['translation'])
    analysis = public_stage(tweet.get('analysis', {'status': 'pending'}))
    delivery = {'status': 'pending', 'label': '等待模型处理'}
    result = {'translation': translation, 'analysis': analysis, 'delivery': delivery,
              'tweet_id': tweet['id'], 'message': '正在按最新一条的原有流程处理。'}
    if not model_enabled:
        for stage in (translation, analysis):
            if stage['status'] not in ('done', 'skipped'):
                stage.update(status='disabled', label='模型未启用')
        result['message'] = '模型未启用；保存并启用后才会处理缺少的翻译与分析。'
    elif translation['status'] == 'failed':
        analysis.update(label='等待翻译')
        result['message'] = '翻译：' + translation['message']
    elif translation['status'] not in ('done',):
        analysis.update(label='等待翻译')
    elif analysis['status'] == 'failed':
        result['message'] = '分析：' + analysis['message']
    if not bots:
        delivery.update(status='disabled', label='未启用机器人')
        if analysis['status'] != 'done':
            analysis.update(status='disabled', label='启用机器人后分析')
        result['message'] = '尚未启用飞书机器人；已保存的翻译仍可使用。'
    else:
        try:
            receipts = [target_delivery(tweet, bot)['status'] for bot in bots]
        except (ValueError, KeyError, TypeError):
            delivery.update(status='unknown', label='需要核实旧回执')
            result['message'] = '无法确认旧回执所属目标，不会自动重发。'
            return result
        if all(value == 'sent' for value in receipts):
            delivery.update(status='sent', label='已发送')
            result['message'] = '最新一条已向所有启用的机器人投递成功，不会重复发送。'
        elif 'uncertain' in receipts:
            delivery.update(status='uncertain', label='送达结果待确认')
            result['message'] = '飞书送达结果不明，请先检查群消息；不会自动重发。'
        elif 'sending' in receipts:
            delivery.update(status='sending', label='发送中')
            result['message'] = '正在等待飞书回执；不会并行重复发送。'
        elif 'failed' in receipts:
            delivery.update(status='failed', label='发送失败')
            result['message'] = '飞书明确返回失败，请检查机器人设置后再决定重试。'
        elif translation['status'] == 'done' and analysis['status'] == 'done':
            delivery.update(status='pending', label='等待发送')
        elif analysis['status'] == 'failed':
            delivery['label'] = '等待分析恢复'
    retries = [stage['retry_at'] for stage in (translation, analysis) if stage.get('retry_at')]
    if retries:
        result['retry_at'] = min(retries)
    return result
