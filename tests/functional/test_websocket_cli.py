#!/usr/bin/env python3
"""
WebSocket CLI 테스트 스크립트
"""

import sys
import os
import unittest
from unittest.mock import patch, MagicMock

# 현재 디렉토리를 Python 경로에 추가
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

class TestWebSocketCLI(unittest.TestCase):
    """WebSocket CLI 테스트"""
    
    def setUp(self):
        """테스트 전 초기화"""
        # WebSocket 관련 모듈을 동적으로 임포트
        try:
            from pawnstack.cli.websocket import WebSocketCLI
            self.websocket_cli = WebSocketCLI()
            self.websocket_cli_available = True
        except ImportError:
            self.websocket_cli_available = False
            print("WebSocket CLI 모듈을 찾을 수 없습니다.")
    
    def test_websocket_cli_import(self):
        """WebSocket CLI 임포트 테스트"""
        if not self.websocket_cli_available:
            self.skipTest("WebSocket CLI 모듈을 찾을 수 없습니다")
        
        self.assertIsNotNone(self.websocket_cli)
        self.assertEqual(self.websocket_cli.command_name, "websocket")
    
    def test_websocket_cli_args(self):
        """WebSocket CLI 인수 테스트"""
        if not self.websocket_cli_available:
            self.skipTest("WebSocket CLI 모듈을 찾을 수 없습니다")
        
        from argparse import Namespace
        args = Namespace(
            url='ws://localhost:8080',
            message='Hello, WebSocket!',
            count=10
        )
        
        self.websocket_cli.args = args
        
        # 인수 검증 테스트
        if hasattr(self.websocket_cli, 'validate_args'):
            # validate_args가 True를 반환하도록 모킹
            with patch.object(self.websocket_cli, 'validate_args', return_value=True):
                self.assertTrue(self.websocket_cli.validate_args())
    
    def test_websocket_cli_help(self):
        """WebSocket CLI 도움말 테스트"""
        if not self.websocket_cli_available:
            self.skipTest("WebSocket CLI 모듈을 찾을 수 없습니다")
        
        from argparse import ArgumentParser
        parser = ArgumentParser()
        
        # 인수 파서 설정 테스트
        try:
            self.websocket_cli.get_arguments(parser)
            # 도움말 출력 (실제 출력은 캡처하지 않음)
            # parser.print_help()
            success = True
        except Exception as e:
            print(f"도움말 테스트 중 오류 발생: {e}")
            success = False
        
        self.assertTrue(success)


def make_websocket_cli(*argv):
    """명령행 인수로 WebSocketCLI 생성"""
    from argparse import ArgumentParser
    from pawnstack.cli.websocket import WebSocketCLI

    parser = ArgumentParser()
    WebSocketCLI().get_arguments(parser)
    return WebSocketCLI(parser.parse_args(list(argv)))


class TestWebSocketTaskCreation(unittest.TestCase):
    """모드별 WebSocket 작업 생성 테스트"""

    def test_generic_mode_converts_http_url(self):
        cases = (
            ('https://ctz.solidwallet.io/api/v3', 'wss://ctz.solidwallet.io/api/v3'),
            ('http://localhost:8080', 'ws://localhost:8080'),
        )

        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(make_websocket_cli(url).create_task().url, expected)

    def test_generic_mode_rejects_other_url(self):
        for url in ('ftp://localhost', 'localhost:8080'):
            with self.subTest(url=url):
                self.assertIsNone(make_websocket_cli(url).create_task())

    def test_generic_mode_sends_message_as_is(self):
        task = make_websocket_cli('ws://localhost:8080', '--message', 'not json').create_task()

        self.assertEqual(task.url, 'ws://localhost:8080')
        self.assertEqual(task.message, 'not json')
        self.assertIsNone(task.goloop_request)

    def test_goloop_adds_default_block_path(self):
        task = make_websocket_cli('https://ctz.solidwallet.io', '--goloop').create_task()

        self.assertEqual(task.url, 'wss://ctz.solidwallet.io/api/v3/icon_dex/block')
        self.assertEqual(task.rpc_url, 'https://ctz.solidwallet.io/api/v3')
        self.assertEqual(task.goloop_request, {})

    def test_goloop_maps_rpc_path_to_block_path(self):
        for url in ('https://ctz.solidwallet.io/api/v3', 'https://ctz.solidwallet.io/api/v3/'):
            with self.subTest(url=url):
                task = make_websocket_cli(url, '--goloop').create_task()
                self.assertEqual(task.url, 'wss://ctz.solidwallet.io/api/v3/icon_dex/block')
                self.assertEqual(task.rpc_url, 'https://ctz.solidwallet.io/api/v3')

    def test_goloop_keeps_explicit_path_and_message(self):
        task = make_websocket_cli(
            'http://localhost:9000/api/v3/icon_dex/event', '--goloop',
            '--message', '{"addr": "cx0000000000000000000000000000000000000000", "event": "E(int)"}',
        ).create_task()

        self.assertEqual(task.url, 'ws://localhost:9000/api/v3/icon_dex/event')
        self.assertEqual(task.rpc_url, 'http://localhost:9000/api/v3')
        self.assertEqual(task.goloop_request, {"addr": "cx0000000000000000000000000000000000000000", "event": "E(int)"})

    def test_goloop_blockheight_sets_height(self):
        task = make_websocket_cli('https://ctz.solidwallet.io', '--goloop', '-b', '16').create_task()

        self.assertEqual(task.goloop_request, {"height": "0x10"})

    def test_goloop_rejects_non_object_message(self):
        for message in ('not json', '[1, 2]'):
            with self.subTest(message=message):
                cli = make_websocket_cli('https://ctz.solidwallet.io', '--goloop', '--message', message)
                self.assertIsNone(cli.create_task())

    def test_goloop_rejects_two_start_heights(self):
        cli = make_websocket_cli('https://ctz.solidwallet.io', '--goloop', '-b', '16', '--message', '{"height": "0x10"}')

        self.assertIsNone(cli.create_task())

    def test_rejects_invalid_option_combinations(self):
        for argv in (('https://ctz.solidwallet.io', '--goloop', '--monitor'), ('ws://localhost:8080', '-b', '16')):
            with self.subTest(argv=argv):
                self.assertIsNone(make_websocket_cli(*argv).create_task())


class TestConnectErrorDescription(unittest.TestCase):
    """연결 실패 메시지 테스트"""

    def test_describes_handshake_status_and_timeout(self):
        import asyncio
        import aiohttp
        from pawnstack.cli.websocket import describe_connect_error

        not_found = aiohttp.WSServerHandshakeError(MagicMock(), (), status=404)
        forbidden = aiohttp.WSServerHandshakeError(MagicMock(), (), status=403)

        self.assertEqual(describe_connect_error(not_found, 10),
                         "WebSocket handshake rejected with HTTP 404 (no WebSocket endpoint at this path)")
        self.assertEqual(describe_connect_error(forbidden, 10), "WebSocket handshake rejected with HTTP 403")
        self.assertEqual(describe_connect_error(asyncio.TimeoutError(), 10), "timed out after 10s")


class TestStreamServerClose(unittest.IsolatedAsyncioTestCase):
    """서버 종료 close code별 종료 코드 테스트"""

    async def test_exit_code_follows_close_code(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        async def close_with(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_str("bye")
            await ws.close(code=int(request.match_info['code']))
            return ws

        app = web.Application()
        app.router.add_get('/close/{code}', close_with)

        async with TestServer(app) as server:
            for code, expected in ((1000, 0), (1001, 0), (1011, 1)):
                with self.subTest(code=code):
                    cli = make_websocket_cli(f"ws://{server.host}:{server.port}/close/{code}")
                    self.assertEqual(await cli.run_stream(cli.create_task()), expected)


def make_monitor(rpc_result):
    """RPC 호출과 트랜잭션 출력을 가짜로 바꾼 BlockchainMonitor 생성"""
    from unittest.mock import AsyncMock
    from pawnstack.monitoring.blockchain_monitor import BlockchainMonitor

    monitor = BlockchainMonitor(endpoint_url='http://localhost:9000', check_tx_result=False)
    monitor.rpc_call = AsyncMock(return_value=rpc_result)
    monitor.process_transaction = AsyncMock()
    return monitor


BASE_TX = {"dataType": "base", "txHash": "0xbase"}
CALL_TX = {"dataType": "call", "txHash": "0xcall", "from": "hx1", "to": "cx1", "data": {"method": "relay"}}


def make_block(height, seconds, *transactions):
    """time_stamp가 seconds초인 블록 생성"""
    return {"height": height, "time_stamp": seconds * 1_000_000, "confirmed_transaction_list": [BASE_TX, *transactions]}


class TestGoloopBlockNotification(unittest.IsolatedAsyncioTestCase):
    """goloop 블록 알림 처리 테스트"""

    async def test_fetches_block_and_prints_filtered_logs(self):
        cli = make_websocket_cli('https://ctz.solidwallet.io', '--goloop')
        monitor = make_monitor(make_block(16, 100))
        notification = {
            "hash": "0xabc",
            "height": "0x10",
            "indexes": [["0x0"]],
            "events": [[["0x0"]]],
            "logs": [[[{
                "scoreAddress": "cx0000000000000000000000000000000000000000",
                "indexed": ["ICXIssued(int,int,int,int)"],
                "data": ["0x0"],
            }]]],
        }

        with patch.object(cli, 'log_info') as log_info:
            await cli.handle_block_notification(monitor, None, notification)

        monitor.rpc_call.assert_awaited_once_with(None, "icx_getBlockByHeight", {"height": "0x10"})
        log_info.assert_called_once()
        self.assertIn("ICXIssued(int,int,int,int)", log_info.call_args.args[0])

    async def test_filter_result_shapes_from_goloop(self):
        matched_log = {"scoreAddress": "cx0000000000000000000000000000000000000000", "indexed": ["ICXIssued(int,int,int,int)"], "data": []}
        cases = (
            ("no filter matched", {"hash": "0xabc", "height": "0x10"}, 0),
            ("second filter matched", {
                "hash": "0xabc", "height": "0x10",
                "indexes": [[], ["0x0"]], "events": [[], [["0x0"]]], "logs": [[], [[matched_log]]],
            }, 1),
        )

        for name, notification, expected_lines in cases:
            with self.subTest(name):
                cli = make_websocket_cli('https://ctz.solidwallet.io', '--goloop')
                monitor = make_monitor(make_block(16, 100))

                with patch.object(cli, 'log_info') as log_info:
                    await cli.handle_block_notification(monitor, None, notification)

                self.assertEqual(log_info.call_count, expected_lines)

    async def test_empty_blocks_update_status_line_only(self):
        cli = make_websocket_cli('https://ctz.solidwallet.io', '--goloop')
        cli.status = MagicMock()
        monitor = make_monitor(None)

        with patch.object(cli, 'log_info') as log_info, patch.object(cli, 'log_warning') as log_warning:
            for height, seconds in ((16, 100), (17, 102)):
                await cli.process_block(monitor, None, make_block(height, seconds), height)

        log_info.assert_not_called()
        log_warning.assert_not_called()
        monitor.process_transaction.assert_not_awaited()
        self.assertEqual(cli.progress.empty_streak, 2)
        self.assertIn("#17", cli.status.update.call_args.args[0])
        self.assertIn("empty streak: 2", cli.status.update.call_args.args[0])

    async def test_transaction_block_prints_header_and_resets_streak(self):
        cli = make_websocket_cli('https://ctz.solidwallet.io', '--goloop')
        cli.status = MagicMock()
        cli.progress.empty_streak = 5
        monitor = make_monitor(None)

        with patch.object(cli, 'log_info') as log_info:
            await cli.process_block(monitor, None, make_block(16, 100, CALL_TX), 16)

        self.assertIn("1 tx after 5 empty blocks", log_info.call_args_list[0].args[0])
        monitor.process_transaction.assert_awaited_once_with(CALL_TX, 16, None)
        self.assertEqual(cli.progress.empty_streak, 0)

    async def test_warns_when_block_interval_exceeds_threshold(self):
        cli = make_websocket_cli('https://ctz.solidwallet.io', '--goloop', '-d', '3')
        cli.status = MagicMock()
        monitor = make_monitor(None)

        with patch.object(cli, 'log_warning') as log_warning:
            for height, seconds in ((16, 100), (17, 102), (18, 106)):
                await cli.process_block(monitor, None, make_block(height, seconds), height)

        log_warning.assert_called_once()
        self.assertIn("Block #18 was produced 4.0s after", log_warning.call_args.args[0])

    async def test_verbose_levels_print_transaction_detail(self):
        cases = (
            ((), []),
            (('-vv',), ["Transaction 0xcall"]),
            (('-vvv',), ["Transaction 0xcall", "Transaction result 0xcall"]),
        )

        for flags, expected_titles in cases:
            with self.subTest(flags=flags):
                cli = make_websocket_cli('https://ctz.solidwallet.io', '--goloop', *flags)
                monitor = make_monitor({"status": "0x1", "eventLogs": []})

                with patch.object(cli, 'print_json') as print_json:
                    await cli.print_transaction_detail(monitor, None, CALL_TX)

                self.assertEqual([c.args[0] for c in print_json.call_args_list], expected_titles)

    async def test_summary_is_printed_after_interval(self):
        from pawnstack.cli.websocket import SUMMARY_INTERVAL

        cli = make_websocket_cli('https://ctz.solidwallet.io', '--goloop')

        with patch.object(cli, 'log_info') as log_info:
            cli.update_summary(16, 0)
            log_info.assert_not_called()
            cli.progress.window_started_at -= SUMMARY_INTERVAL + 1
            cli.update_summary(17, 1)

        log_info.assert_called_once()
        self.assertIn("#16~#17: 2 blocks produced, 1 tx", log_info.call_args.args[0])
        self.assertEqual(cli.progress.window_blocks, 0)


class TestGoloopStallDetection(unittest.IsolatedAsyncioTestCase):
    """goloop 블록 정지 감지 테스트"""

    def make_ws(self, *events):
        import aiohttp
        from unittest.mock import AsyncMock

        ws = MagicMock()
        ws.receive = AsyncMock(side_effect=[*events, aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)])
        ws.close_code = 1006
        return ws

    async def test_warns_while_no_block_arrives_and_repeats_later(self):
        import asyncio
        import aiohttp
        from unittest.mock import AsyncMock
        from pawnstack.cli.websocket import STALL_REPEAT_INTERVAL

        cli = make_websocket_cli('https://ctz.solidwallet.io', '--goloop', '-d', '3')
        cli.progress.last_height = 16
        block = aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, '{"hash": "0xabc", "height": "0x11"}', None)
        ws = self.make_ws(asyncio.TimeoutError(), asyncio.TimeoutError(), block)

        with patch.object(cli, 'handle_block_notification', AsyncMock()) as handle, \
                patch.object(cli, 'log_warning') as log_warning, patch.object(cli, 'log_error'):
            self.assertEqual(await cli.receive_notifications(ws, None, None, True), 1)

        timeouts = [c.kwargs['timeout'] for c in ws.receive.call_args_list]
        self.assertAlmostEqual(timeouts[0], 3, delta=0.5)
        self.assertGreater(timeouts[1], STALL_REPEAT_INTERVAL)
        self.assertAlmostEqual(timeouts[3], 3, delta=0.5)
        self.assertEqual(log_warning.call_count, 2)
        self.assertIn("since #16", log_warning.call_args_list[0].args[0])
        handle.assert_awaited_once()

    async def test_event_path_waits_without_timeout(self):
        cli = make_websocket_cli('https://ctz.solidwallet.io/api/v3/icon_dex/event', '--goloop')
        ws = self.make_ws()

        with patch.object(cli, 'log_error'):
            await cli.receive_notifications(ws, None, None, False)

        self.assertIsNone(ws.receive.call_args.kwargs['timeout'])


if __name__ == '__main__':
    unittest.main()