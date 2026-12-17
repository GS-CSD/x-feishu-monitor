import asyncio
import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from playwright.async_api import async_playwright, expect
from settings_server import SettingsServer

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH', str(ROOT / '.playwright-browsers'))


class SettingsUITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = SettingsServer(('127.0.0.1', 0))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.playwright = await async_playwright().start()
        self.browser = await self.playwright.chromium.launch()
        self.page = await self.browser.new_page()
        self.requests = []
        self.runtime = {'state': 'attention', 'tweet_count': 6, 'last_success_at': None, 'message': '扫描服务已保护性停止'}
        self.runtime_failure = False
        self.models = [{'source': 'pi-user', 'source_label': 'Pi 用户目录', 'provider': 'demo', 'id': 'native-test',
                        'name': 'Native Test', 'selection_id': 'p'*64, 'native_usable': True, 'importable': True,
                        'wire_protocol': 'openai-chat', 'base_url': 'https://example.com/v1', 'note': '缓存元数据'}]
        self.bots = [{'name': '工作群', 'target_id': 'a'*64, 'enabled': True, 'signing_enabled': False},
                     {'name': '个人通知', 'target_id': 'b'*64, 'enabled': False, 'signing_enabled': False}]
        async def route(request):
            action = request.request.url.rsplit('/', 1)[-1]
            self.requests.append((action, request.request.post_data_json))
            if action == 'runtime-status' and self.runtime_failure:
                await request.fulfill(status=503, json={'error': '临时无法查询'})
                return
            responses = {
                'config': {'backend': 'api', 'provider': 'Demo', 'model': 'saved-model', 'base_url': 'https://example.com/v1', 'key_saved': True, 'enabled': True},
                'scan-config': {'interval_seconds': 120},
                'delivery-config': {'bots': self.bots},
                'delivery-test-status': {'status': 'idle', 'message': '尚未手动测试'},
                'runtime-status': self.runtime,
                'local-models': {'models': self.models, 'warnings': []},
                'models': {'models': ['first', 'second']},
                'test': {'message': '模拟测试成功'},
                'scan-save': {'message': '模拟保存成功'},
                'delivery-test-latest': {'status': 'sent', 'message': '模拟测试发送成功'},
            }
            await request.fulfill(json=responses.get(action, {'message': '模拟保存成功'}))
        await self.page.route('**/api/**', route)
        await self.page.goto(self.server.origin + '/')
        await expect(self.page.locator('#summary_model')).to_have_text('saved-model')

    async def asyncTearDown(self):
        await self.browser.close()
        await self.playwright.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    async def test_configured_account_controls_display_and_link_validation(self):
        with patch.dict(os.environ, {'X_MONITOR_ACCOUNT': 'Demo_Account'}):
            await self.page.goto(self.server.origin + '/')
        await expect(self.page.locator('meta[name="monitor-account"]')).to_have_attribute('content', 'demo_account')
        await expect(self.page.locator('#scan_title').locator('..')).to_contain_text('@demo_account')
        self.runtime['latest_tweet'] = {'id': '123', 'author': 'Demo_Account', 'text': 'Synthetic post',
                                        'source': 'scan', 'url': 'https://evil.test/'}
        await self.page.locator('[data-page="scan"]').click()
        await expect(self.page.locator('#runtime_tweet_link')).to_have_attribute('href', 'https://x.com/demo_account/status/123')
        for author, tweet_id in [('other_account', '123'), ('demo_account', '123/evil')]:
            self.runtime['latest_tweet'].update(author=author, id=tweet_id)
            await self.page.locator('[data-page="scan"]').click()
            await expect(self.page.locator('#runtime_tweet_link')).to_be_hidden()
            await expect(self.page.locator('#runtime_tweet_link')).not_to_have_attribute('href')

    async def test_navigation_preserves_draft_and_does_not_save_automatically(self):
        await self.page.locator('#provider').fill('未保存的名称')
        await self.page.get_by_role('button', name='扫描设置', exact=False).click()
        await expect(self.page.locator('#page-scan')).to_be_visible()
        await self.page.get_by_role('button', name='5 分钟', exact=True).click()
        await expect(self.page.locator('#scan_interval')).to_have_value('300')
        self.assertFalse(any(a.endswith('save') for a, _ in self.requests))
        await self.page.get_by_role('button', name='模型与服务', exact=False).click()
        await expect(self.page.locator('#provider')).to_have_value('未保存的名称')
        await expect(self.page.locator('#runtime_notice')).to_contain_text('保护性停止')

    async def test_cooldown_and_attention_are_not_labeled_as_permanent_stop(self):
        for state, label, message in (
            ('waiting', '自动恢复中', '守护器在线，冷却结束后自动恢复'),
            ('attention', '需要关注', '守护器在线，一小时后正常复查访问限制'),
        ):
            with self.subTest(state=state):
                self.runtime = {'state': state, 'message': message}
                await self.page.locator('[data-page="scan"]').click()
                await expect(self.page.locator('#runtime_state')).to_have_text(label)
                await expect(self.page.locator('#summary_runtime')).to_have_text(label)
                await expect(self.page.locator('#runtime_notice')).to_have_text(message)

    async def test_running_guest_preview_keeps_a_precise_freshness_warning(self):
        self.runtime = {'state': 'running', 'coverage': 'public_preview', 'unique_posts': 5, 'new_posts': 0,
                        'latest_visible_at': '2026-12-04T05:11:24Z', 'warning': '公开预览无法确认最新推文'}
        await self.page.locator('[data-page="scan"]').click()
        await expect(self.page.locator('#runtime_state')).to_have_text('运行中')
        await expect(self.page.locator('#runtime_coverage')).to_contain_text('最新性未确认')
        await expect(self.page.locator('#runtime_notice')).to_contain_text('公开预览无法确认')
        await expect(self.page.locator('#runtime_unique_posts')).to_have_text('5 / 0')
        await expect(self.page.locator('#runtime_latest_visible')).to_contain_text('2026')

    async def test_latest_tweet_preview_text_translation_safe_link_and_mobile_layout(self):
        text = '<img src=x onerror="window.injected=true">\n' + 'longword'*70
        self.runtime.update(latest_tweet={'id': '123', 'author': 'example_account', 'text': text,
                            'published_at': '2026-12-04T05:11:24Z', 'observed_at': '2026-12-07T03:00:00Z',
                            'source': 'scan', 'translation': '已缓存中文译文', 'url': 'javascript:alert(1)'})
        await self.page.set_viewport_size({'width': 320, 'height': 780})
        await self.page.emulate_media(color_scheme='dark')
        await self.page.locator('[data-page="scan"]').click()
        await expect(self.page.locator('#runtime_tweet_text')).to_have_text(text)
        await expect(self.page.locator('#runtime_tweet_source')).to_have_text('最近扫描')
        await expect(self.page.locator('#runtime_tweet_published')).to_contain_text('2026')
        await expect(self.page.locator('#runtime_tweet_link')).to_have_attribute('href', 'https://x.com/example_account/status/123')
        await expect(self.page.locator('#runtime_tweet_text img')).to_have_count(0)
        await self.page.locator('#runtime_tweet_translation_details summary').click()
        await expect(self.page.locator('#runtime_tweet_translation')).to_have_text('已缓存中文译文')
        self.assertFalse(await self.page.evaluate('document.documentElement.scrollWidth > innerWidth'))
        self.assertFalse(any(action in ('test','delivery-test-latest') for action, _ in self.requests))

    async def test_latest_tweet_history_is_not_labeled_as_scanned(self):
        self.runtime['latest_tweet'] = {'id': '123', 'author': 'example_account', 'text': 'Historical tweet',
                                       'published_at': '2026-12-04T00:00:00Z', 'first_seen_at': '2026-12-04T01:00:00Z',
                                       'source': 'history', 'translation': None}
        await self.page.locator('[data-page="scan"]').click()
        await expect(self.page.locator('#runtime_tweet_source')).to_have_text('历史缓存')
        await expect(self.page.locator('#runtime_tweet_context')).to_contain_text('仅为本地历史')
        await expect(self.page.locator('#runtime_tweet_translation_details')).to_be_hidden()

    async def test_latest_tweet_clears_content_and_link_after_query_failure(self):
        self.runtime['latest_tweet'] = {'id': '123', 'author': 'example_account', 'text': 'Previous result',
                                       'published_at': '2026-12-04T00:00:00Z', 'source': 'scan'}
        await self.page.locator('[data-page="scan"]').click()
        await expect(self.page.locator('#runtime_tweet_text')).to_have_text('Previous result')
        self.runtime_failure = True
        await self.page.locator('#runtime_refresh').click()
        await expect(self.page.locator('#runtime_tweet_body')).to_be_hidden()
        await expect(self.page.locator('#runtime_tweet_empty')).to_contain_text('暂时无法核实')
        self.assertIsNone(await self.page.locator('#runtime_tweet_link').get_attribute('href'))

    async def test_returning_to_page_refreshes_old_stopped_notice(self):
        await expect(self.page.locator('#runtime_notice')).to_contain_text('保护性停止')
        self.runtime = {'state': 'running', 'tweet_count': 6, 'last_success_at': None, 'message': '后台运行中'}
        await self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        await expect(self.page.locator('#runtime_notice')).to_be_hidden(timeout=1500)
        await expect(self.page.locator('#summary_runtime')).to_have_text('运行中')

    async def test_late_old_response_cannot_restore_stopped_notice(self):
        received = asyncio.Event()
        release = asyncio.Event()
        calls = 0
        async def route(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                received.set()
                await release.wait()
                await request.fulfill(json={'state': 'attention', 'message': '过时的停机信息'})
            else:
                await request.fulfill(json={'state': 'running', 'message': '运行中'})
        await self.page.route('**/api/runtime-status', route)
        await self.page.evaluate('() => { window.oldRuntimeFinished=false; loadRuntime().finally(()=>window.oldRuntimeFinished=true); }')
        await asyncio.wait_for(received.wait(), timeout=2)
        await self.page.evaluate('() => { void loadRuntime(); }')
        await expect(self.page.locator('#runtime_notice')).to_be_hidden()
        release.set()
        await self.page.wait_for_function('() => window.oldRuntimeFinished')
        await expect(self.page.locator('#runtime_notice')).to_be_hidden()
        await expect(self.page.locator('#summary_runtime')).to_have_text('运行中')

    async def test_failed_status_query_does_not_keep_old_stopped_claim(self):
        await expect(self.page.locator('#runtime_notice')).to_contain_text('保护性停止')
        self.runtime_failure = True
        await self.page.locator('[data-page="scan"]').click()
        await self.page.locator('#runtime_refresh').click()
        await expect(self.page.locator('#runtime_notice')).to_contain_text('无法核实')
        await expect(self.page.locator('#runtime_notice')).not_to_contain_text('保护性停止')
        await expect(self.page.locator('#runtime_last_success')).to_have_text('待重新核实')

    async def test_server_token_rotation_recovers_without_losing_drafts(self):
        await expect(self.page.locator('#runtime_notice')).to_contain_text('保护性停止')
        await self.page.locator('#provider').fill('保留未保存的草稿')
        await self.page.unroute('**/api/**')
        self.server.token = 'new-local-token-after-server-restart'
        with patch('settings_server.runtime_status', return_value={'state': 'running', 'tweet_count': 6, 'message': '后台运行中'}):
            await self.page.evaluate("document.getElementById('runtime_refresh').click()")
            await expect(self.page.locator('#runtime_notice')).to_be_hidden(timeout=2000)
            await expect(self.page.locator('#summary_runtime')).to_have_text('运行中')
        await expect(self.page.locator('#provider')).to_have_value('保留未保存的草稿')

    async def test_native_selection_api_model_list_and_robot_test(self):
        await self.page.locator('[data-engine="pi"]').click()
        await expect(self.page.locator('#local_models_select option')).to_have_count(2)
        await self.page.locator('#local_models_select').select_option('p'*64)
        await expect(self.page.locator('#local_model_native')).to_be_hidden()
        self.assertFalse(any(action == 'save' for action, _ in self.requests))
        await expect(self.page.locator('#native_fields')).to_be_visible()
        await expect(self.page.locator('#api_fields')).to_be_hidden()
        await self.page.locator('#test_button').click()
        await expect(self.page.locator('#status')).to_have_text('模拟测试成功')
        self.assertEqual(next(data for action, data in self.requests if action == 'test')['backend'], 'pi')
        await self.page.locator('[data-engine="api"]').click()
        await self.page.locator('#models_button').click()
        await self.page.locator('#models').select_option('second')
        await expect(self.page.locator('#model')).to_have_value('second')
        await self.page.locator('[data-page="robots"]').click()
        await self.page.locator('[data-robot="'+'b'*64+'"]').click()
        await expect(self.page.locator('#robot_name')).to_have_value('个人通知')
        await self.page.locator('#delivery_test_latest').click()
        await expect(self.page.locator('#delivery_test_status')).to_contain_text('模拟测试发送成功')
        self.assertEqual(next(data for action, data in self.requests if action == 'delivery-test-latest')['target_id'], 'b'*64)
        await self.page.locator('#robot_new').click()
        await expect(self.page.locator('#robot_name')).to_have_value('')
        await expect(self.page.locator('#robot_delete')).to_be_disabled()

    async def test_native_catalog_is_source_scoped_and_has_no_second_apply_step(self):
        pi = dict(self.models[0])
        codex = {**pi, 'selection_id': 'c'*64, 'source': 'codex-user', 'provider': 'openai-codex', 'id': 'codex-model', 'name': 'Codex Model'}
        managed = {**pi, 'selection_id': 'x'*64, 'source': 'pi-cindy', 'id': 'managed-model'}
        self.models = [pi, codex, managed]
        await self.page.locator('[data-engine="pi"]').click()
        await expect(self.page.locator('#local_models_select option')).to_have_count(2)
        await self.page.locator('#local_models_select').select_option('p'*64)
        await expect(self.page.locator('#model')).to_have_value('native-test')
        await expect(self.page.locator('#model_saved_state')).to_have_text('未保存')
        await self.page.locator('[data-engine="codex"]').click()
        await expect(self.page.locator('#local_models_select option')).to_have_count(2)
        await self.page.locator('#local_models_select').select_option('c'*64)
        await expect(self.page.locator('#model')).to_have_value('codex-model')
        await expect(self.page.locator('#backend')).to_have_value('codex')
        self.assertEqual(sum(action == 'local-models' for action, _ in self.requests), 1)
        self.assertFalse(any(action in ('save','test','delivery-test-latest') for action, _ in self.requests))

    async def test_pipeline_progress_is_safe_and_clears_after_query_failure(self):
        self.runtime['pipeline'] = {'translation': {'status': 'done', 'label': '已完成'},
                                    'analysis': {'status': 'failed', 'label': '等待重试'},
                                    'delivery': {'status': 'pending', 'label': '等待分析恢复'},
                                    'message': '<img src=x onerror="window.injected=true">临时服务故障',
                                    'retry_at': '2026-12-14T09:00:00Z'}
        await self.page.locator('#runtime_refresh').evaluate('(n)=>n.click()')
        await expect(self.page.locator('#pipeline_analysis')).to_have_text('等待重试')
        await expect(self.page.locator('#pipeline_message img')).to_have_count(0)
        await expect(self.page.locator('#pipeline_retry_at')).to_contain_text('最早重试')
        self.runtime_failure = True
        await self.page.locator('#runtime_refresh').evaluate('(n)=>n.click()')
        await expect(self.page.locator('#pipeline_analysis')).to_have_text('无法核实')
        await expect(self.page.locator('#pipeline_retry_at')).to_be_hidden()

    async def test_preview_warning_is_only_shown_in_scan_page(self):
        self.runtime = {'state': 'running', 'warning': '公开预览无法确认最新推文'}
        await self.page.locator('#runtime_refresh').evaluate('(n)=>n.click()')
        await expect(self.page.locator('#summary_runtime')).to_have_text('运行中')
        await expect(self.page.locator('#runtime_notice')).to_be_hidden()
        await self.page.locator('[data-page="scan"]').click()
        await expect(self.page.locator('#runtime_notice')).to_contain_text('公开预览')
        await self.page.locator('[data-page="robots"]').click()
        await expect(self.page.locator('#runtime_notice')).to_be_hidden()

    async def test_late_catalog_from_old_credential_does_not_replace_current_selection(self):
        received, release = asyncio.Event(), asyncio.Event()
        async def delayed(request):
            received.set()
            await release.wait()
            await request.fulfill(json={'models': ['old-account-model']})
        await self.page.route('**/api/models', delayed)
        await self.page.locator('#models_button').click()
        await asyncio.wait_for(received.wait(), timeout=2)
        await self.page.locator('#api_key').fill('NEW_SYNTHETIC_KEY')
        release.set()
        await expect(self.page.locator('#models_button')).to_be_enabled()
        await expect(self.page.locator('#models')).not_to_contain_text('old-account-model')
        await expect(self.page.locator('#api_key')).to_have_value('NEW_SYNTHETIC_KEY')

    async def test_changing_endpoint_clears_unsaved_key_and_old_key_hint(self):
        await self.page.locator('#api_key').fill('PRIVATE_KEY_FOR_OLD_ENDPOINT')
        await self.page.locator('#base_url').fill('https://different.example/v1')
        await expect(self.page.locator('#api_key')).to_have_value('')
        await expect(self.page.locator('#key_hint')).to_contain_text('重新输入密钥')
        self.assertFalse(any(action in ('save','test','models') for action, _ in self.requests))

    async def test_old_api_catalog_response_does_not_override_new_endpoint_draft(self):
        received, release = asyncio.Event(), asyncio.Event()
        async def delayed(request):
            received.set()
            await release.wait()
            await request.fulfill(json={'models': ['stale-provider-model']})
        await self.page.route('**/api/models', delayed)
        await self.page.locator('#models_button').click()
        await asyncio.wait_for(received.wait(), timeout=2)
        await self.page.locator('#base_url').fill('https://another.example/v1')
        release.set()
        await expect(self.page.locator('#models_button')).to_be_enabled()
        await expect(self.page.locator('#models option')).to_have_count(1)
        await expect(self.page.locator('#models')).not_to_contain_text('stale-provider-model')
        await expect(self.page.locator('#base_url')).to_have_value('https://another.example/v1')

    async def test_mobile_320_and_dark_layout_have_no_horizontal_overflow(self):
        await self.page.set_viewport_size({'width': 320, 'height': 780})
        await self.page.emulate_media(color_scheme='dark')
        for name in ['models', 'scan', 'robots']:
            await self.page.locator(f'[data-page="{name}"]').click()
            overflow = await self.page.evaluate('() => document.documentElement.scrollWidth > window.innerWidth')
            self.assertFalse(overflow, name)
            await expect(self.page.locator(f'#page-{name}')).to_be_visible()
        await expect(self.page.locator('#webhook')).to_have_attribute('type', 'password')
        await expect(self.page.locator('#signing_secret')).to_have_attribute('type', 'password')


if __name__ == '__main__':
    unittest.main()
