"""
PawnStack WebSocket 연결 도구

WebSocket 메시지 스트리밍, 연결 모니터링, goloop(ICON) 블록/이벤트 구독
"""

import asyncio
import json
import sys
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Any, Optional, Tuple
from argparse import ArgumentParser
from urllib.parse import urlparse

import aiohttp
from rich.markup import escape

from pawnstack import __version__
from pawnstack.config.global_config import pawn
from pawnstack.cli.base import AsyncBaseCLI
from pawnstack.cli.banner import generate_banner
from pawnstack.http.utils import append_ws
from pawnstack.monitoring.blockchain_monitor import BlockchainMonitor

# 모듈 메타데이터
__description__ = 'WebSocket client, connection monitor, and goloop (ICON) subscriber'

__epilog__ = (
    "WebSocket client, connection monitor, and goloop (ICON) subscriber.\n\n"
    "Usage examples:\n"
    "  1. Stream received messages:\n\tpawns websocket ws://localhost:8080\n\n"
    "  2. Send a message and stream responses:\n\tpawns websocket ws://localhost:8080 --message 'Hello World'\n\n"
    "  3. Exit after the first response:\n\tpawns websocket ws://localhost:8080 --message 'Hello World' --once\n\n"
    "  4. Connection monitoring:\n\tpawns websocket ws://localhost:8080 --monitor --interval 5\n\n"
    "  5. With custom headers:\n\tpawns websocket ws://localhost:8080 --headers '{\"Authorization\": \"Bearer token\"}'\n\n"
    "  6. Subscribe to goloop blocks from the latest height:\n\tpawns websocket https://ctz.solidwallet.io --goloop -v\n\n"
    "  7. Subscribe to goloop blocks with event filters:\n\tpawns websocket https://ctz.solidwallet.io --goloop "
    "--message '{\"eventFilters\": [{\"addr\": \"cx0000000000000000000000000000000000000000\", "
    "\"event\": \"ICXIssued(int,int,int,int)\"}], \"logs\": \"0x1\"}'\n\n"
    "  8. Subscribe to goloop events:\n\tpawns websocket https://ctz.solidwallet.io/api/v3/icon_dex/event --goloop "
    "--message '{\"addr\": \"cx0000000000000000000000000000000000000000\", \"event\": \"ICXIssued(int,int,int,int)\"}'\n\n"
    "For more details, use the -h or --help flag."
)

GOLOOP_DEFAULT_PATH = "/api/v3/icon_dex/block"
GOLOOP_RPC_PATH = "/api/v3"
MONITOR_RESPONSE_TIMEOUT = 5.0
NORMAL_CLOSE_CODES = (aiohttp.WSCloseCode.OK, aiohttp.WSCloseCode.GOING_AWAY)
SUMMARY_INTERVAL = 60.0
STALL_REPEAT_INTERVAL = 60.0
MIN_RECEIVE_TIMEOUT = 0.01


def normalize_goloop_url(url: str) -> Tuple[str, str]:
    """goloop URL을 WebSocket URL과 JSON-RPC URL로 변환"""
    parsed = urlparse(append_ws(url))
    path = parsed.path
    if path.rstrip('/') in ("", GOLOOP_RPC_PATH):
        path = GOLOOP_DEFAULT_PATH
    http_scheme = "https" if parsed.scheme == "wss" else "http"
    return f"{parsed.scheme}://{parsed.netloc}{path}", f"{http_scheme}://{parsed.netloc}{GOLOOP_RPC_PATH}"


def describe_connect_error(error: Exception, timeout: float) -> str:
    """연결 실패 원인을 한 줄로 변환"""
    if isinstance(error, aiohttp.WSServerHandshakeError):
        hint = " (no WebSocket endpoint at this path)" if error.status == 404 else ""
        return f"WebSocket handshake rejected with HTTP {error.status}{hint}"
    if isinstance(error, asyncio.TimeoutError):
        return f"timed out after {timeout}s"
    return str(error) or repr(error)


@dataclass
class WebSocketTask:
    """WebSocket 작업 설정"""
    url: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    message: Optional[str] = None
    timeout: float = 10.0
    ping_interval: float = 30.0
    max_size: int = 1024 * 1024  # 1MB
    rpc_url: str = ""
    goloop_request: Optional[Dict[str, Any]] = None


@dataclass
class BlockProgress:
    """goloop 블록 생성 진행 상황"""
    last_height: Optional[int] = None
    last_timestamp: Optional[int] = None
    empty_streak: int = 0
    window_start_height: Optional[int] = None
    window_blocks: int = 0
    window_tx_count: int = 0
    window_started_at: float = field(default_factory=time.monotonic)


class WebSocketCLI(AsyncBaseCLI):
    """WebSocket CLI"""

    def __init__(self, args=None):
        super().__init__(args)
        self.connection_count = 0
        self.message_count = 0
        self.error_count = 0
        self.response_times = []
        self.progress = BlockProgress()
        self.status = None

    def get_arguments(self, parser: ArgumentParser):
        """인수 정의"""
        parser.add_argument('url', help='WebSocket URL to connect to. With --goloop, an http(s) URL or a host is also accepted',
                            type=str, nargs='?', default="")

        parser.add_argument('-m', '--message', type=str,
                            help='Message to send after connection. With --goloop, a JSON object sent as the subscription request')
        parser.add_argument('--goloop', action='store_true', help='Subscribe to goloop (ICON) blocks or events')
        parser.add_argument('-b', '--blockheight', type=int, help='Start block height for --goloop (default: latest)', default=None)
        parser.add_argument('-v', '--verbose', action='count', default=0,
                            help='Verbose mode for --goloop. -v: progress notifications, -vv: transaction body, -vvv: transaction result')
        parser.add_argument('-d', '--diff', type=float, default=3,
                            help='Warn when no new block arrives for this many seconds, or a block is produced more than '
                                 'this many seconds after the previous one (--goloop, default: 3)')
        parser.add_argument('-t', '--timeout', type=float, help='Connection timeout in seconds (default: 10)', default=10)
        parser.add_argument('-i', '--interval', type=float, help='Monitoring interval in seconds for --monitor (default: 5)', default=5)
        parser.add_argument('--headers', type=str, help='HTTP headers in JSON format')
        parser.add_argument('--ping-interval', type=float, help='WebSocket ping interval (default: 30)', default=30)
        parser.add_argument('--max-size', type=int, help='Maximum message size in bytes (default: 1MB)', default=1024*1024)

        parser.add_argument('--monitor', action='store_true', help='Reconnect periodically and measure connection and response time')
        parser.add_argument('--once', action='store_true', help='Exit after the first response (the first notification with --goloop)')
        parser.add_argument('--dry-run', action='store_true', help='Show what would be done without actual connection')

        parser.add_argument('--log-level', type=str, choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
                          help='Logging level (default: INFO)', default="INFO")

    def setup_config(self):
        """설정 초기화"""
        args = self.args
        app_name = 'websocket'

        pawn.set(
            PAWN_LOGGER=dict(
                log_level=getattr(args, 'log_level', 'INFO'),
                stdout_level=getattr(args, 'log_level', 'INFO'),
                stdout=True,
                use_hook_exception=True,
                show_path=False,
            ),
            PAWN_CONSOLE=dict(
                redirect=True,
                record=True,
            ),
            app_name=app_name,
            args=args,
        )

    def print_banner(self):
        """배너 출력"""
        banner = generate_banner(
            app_name="WebSocket",
            author="PawnStack Team",
            version=__version__,
            font="graffiti"
        )
        print(banner)

    def parse_headers(self) -> Dict[str, str]:
        """헤더 파싱"""
        headers = {}

        if hasattr(self.args, 'headers') and self.args.headers:
            try:
                headers = json.loads(self.args.headers)
            except Exception as e:
                self.log_warning(f"Failed to parse headers: {e}")

        return headers

    def create_task(self) -> Optional[WebSocketTask]:
        """WebSocket 작업 생성"""
        url = getattr(self.args, 'url', '')
        if not url:
            self.log_error("WebSocket URL is required")
            return None

        goloop = getattr(self.args, 'goloop', False)
        blockheight = getattr(self.args, 'blockheight', None)
        message = getattr(self.args, 'message', None)

        if goloop and getattr(self.args, 'monitor', False):
            self.log_error("--goloop and --monitor cannot be used together")
            return None

        if blockheight is not None and not goloop:
            self.log_error("--blockheight requires --goloop")
            return None

        task = WebSocketTask(
            url=url,
            headers=self.parse_headers(),
            message=message,
            timeout=getattr(self.args, 'timeout', 10.0),
            ping_interval=getattr(self.args, 'ping_interval', 30.0),
            max_size=getattr(self.args, 'max_size', 1024*1024)
        )

        if not goloop:
            if url.startswith(('http://', 'https://')):
                task.url = append_ws(url)
            if not task.url.startswith(('ws://', 'wss://')):
                self.log_error(f"Invalid WebSocket URL: {url}")
                return None
            return task

        task.url, task.rpc_url = normalize_goloop_url(url)

        request = {}
        if message:
            try:
                request = json.loads(message)
            except json.JSONDecodeError as e:
                self.log_error(f"--message must be a JSON object with --goloop: {e}")
                return None
            if not isinstance(request, dict):
                self.log_error("--message must be a JSON object with --goloop")
                return None

        if 'height' in request and blockheight is not None:
            self.log_error("Set the start height with either --blockheight or 'height' in --message, not both")
            return None

        if blockheight is not None:
            request['height'] = hex(blockheight)

        task.goloop_request = request
        return task

    async def connect(self, session: aiohttp.ClientSession, task: WebSocketTask) -> aiohttp.ClientWebSocketResponse:
        """WebSocket 연결"""
        # ws_connect의 timeout은 aiohttp 3.11 전에는 close 제한 시간이라 연결 제한 시간은 wait_for로 건다
        return await asyncio.wait_for(
            session.ws_connect(
                task.url,
                headers=task.headers,
                heartbeat=task.ping_interval,
                max_msg_size=task.max_size,
            ),
            timeout=task.timeout,
        )

    async def run_stream(self, task: WebSocketTask) -> int:
        """메시지 전송 후 수신 메시지 스트리밍"""
        async with aiohttp.ClientSession() as session:
            start_time = time.time()
            try:
                ws = await self.connect(session, task)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                self.log_error(f"Failed to connect to {task.url}: {escape(describe_connect_error(e, task.timeout))}")
                return 1

            self.log_success(f"Connected to {task.url} ({time.time() - start_time:.3f}s)")

            try:
                if task.message:
                    await ws.send_str(task.message)
                    self.log_info(f"📤 {escape(task.message)}")

                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        self.log_info(f"📩 {escape(msg.data.rstrip())}")
                    elif msg.type == aiohttp.WSMsgType.BINARY:
                        self.log_info(f"📩 <binary {len(msg.data)} bytes>")
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        self.log_error(f"WebSocket error: {ws.exception()!r}")
                        return 1

                    if getattr(self.args, 'once', False):
                        return 0

                if ws.close_code in NORMAL_CLOSE_CODES:
                    self.log_warning(f"Connection closed by server (code={ws.close_code})")
                    return 0

                self.log_error(f"Connection closed abnormally by server (code={ws.close_code})")
                return 1
            finally:
                await ws.close()

    async def check_connection(self, session: aiohttp.ClientSession, task: WebSocketTask) -> Dict[str, Any]:
        """WebSocket 연결 확인"""
        start_time = time.time()

        try:
            ws = await self.connect(session, task)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.error_count += 1
            return {
                "url": task.url,
                "error": describe_connect_error(e, task.timeout),
                "connection_time": time.time() - start_time,
                "success": False,
                "timestamp": time.time()
            }

        try:
            connection_time = time.time() - start_time
            self.connection_count += 1
            self.response_times.append(connection_time)

            result = {
                "url": task.url,
                "connection_time": connection_time,
                "success": True,
                "timestamp": time.time(),
                "messages_sent": 0,
                "messages_received": 0
            }

            if task.message:
                message_start = time.time()
                await ws.send_str(task.message)
                self.message_count += 1
                result["messages_sent"] = 1

                try:
                    msg = await ws.receive(timeout=MONITOR_RESPONSE_TIMEOUT)
                    result["message_time"] = time.time() - message_start
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        response = msg.data.rstrip()
                    elif msg.type == aiohttp.WSMsgType.BINARY:
                        response = f"<binary {len(msg.data)} bytes>"
                    else:
                        response = f"<{msg.type.name}>"
                    result["response"] = response[:100] + "..." if len(response) > 100 else response
                    result["messages_received"] = 1
                except asyncio.TimeoutError:
                    result["message_timeout"] = True

            return result
        finally:
            await ws.close()

    def display_result(self, result: Dict[str, Any]):
        """결과 출력"""
        if 'error' in result:
            pawn.console.log(f"[red]❌ {result['url']} - Error: {escape(result['error'])}[/red]")
        else:
            status_icon = "✅" if result.get('success') else "❌"

            message = f"{status_icon} {result['url']} - Connection: {result['connection_time']:.3f}s"

            if result.get('messages_sent', 0) > 0:
                message += f", Messages: {result['messages_sent']}"
                if 'message_time' in result:
                    message += f", Response: {result['message_time']:.3f}s"
                if 'response' in result:
                    message += f", Received: {escape(result['response'])}"
                if result.get('message_timeout'):
                    message += " (timeout)"

            color = "green" if result.get('success') else "red"
            pawn.console.log(f"[{color}]{message}[/{color}]")

    def get_statistics(self) -> Dict[str, Any]:
        """통계 정보 반환"""
        if not self.response_times:
            return {}

        return {
            "total_connections": self.connection_count,
            "total_messages": self.message_count,
            "total_errors": self.error_count,
            "success_rate": ((self.connection_count - self.error_count) / self.connection_count * 100) if self.connection_count > 0 else 0,
            "avg_connection_time": sum(self.response_times) / len(self.response_times),
            "min_connection_time": min(self.response_times),
            "max_connection_time": max(self.response_times),
        }

    async def run_monitor(self, task: WebSocketTask) -> int:
        """주기적 연결 확인"""
        interval = getattr(self.args, 'interval', 5.0)

        pawn.console.log(f"🚀 Starting WebSocket monitoring for {task.url}")

        async with aiohttp.ClientSession() as session:
            while True:
                result = await self.check_connection(session, task)
                self.display_result(result)

                if getattr(self.args, 'once', False):
                    return 0 if result.get('success') else 1

                if self.connection_count > 0:
                    stats = self.get_statistics()
                    pawn.console.log(f"📊 Stats: {stats['total_connections']} connections, "
                                   f"{stats['total_errors']} errors, {stats['success_rate']:.1f}% success, "
                                   f"avg: {stats['avg_connection_time']:.3f}s")

                await asyncio.sleep(interval)

    async def process_block(self, monitor: BlockchainMonitor, session, block: Dict[str, Any], height: int):
        """블록 생성 상태 갱신과 트랜잭션 출력"""
        progress = self.progress
        timestamp = block.get("time_stamp", 0)
        interval = (timestamp - progress.last_timestamp) / 1_000_000 if progress.last_timestamp else None
        progress.last_timestamp = timestamp

        block_time = datetime.fromtimestamp(timestamp / 1_000_000).strftime('%Y-%m-%d %H:%M:%S')
        interval_text = f"+{interval:.1f}s" if interval is not None else "-"

        threshold = getattr(self.args, 'diff', 3)
        if interval is not None and interval > threshold:
            self.log_warning(f"Block #{height:,} was produced {interval:.1f}s after the previous block (threshold: {threshold}s)")

        transactions = [
            tx for tx in block.get("confirmed_transaction_list", [])
            if tx.get("dataType", "call") not in monitor.ignore_data_types
        ]

        if transactions:
            self.log_info(f"📦 Block #{height:,} | {block_time} | {interval_text} | "
                          f"{len(transactions)} tx after {progress.empty_streak} empty blocks")
            progress.empty_streak = 0
            for tx in transactions:
                await monitor.process_transaction(tx, height, session)
                await self.print_transaction_detail(monitor, session, tx)
        else:
            progress.empty_streak += 1

        if self.status:
            self.status.update(f"📦 #{height:,} | {block_time} | {interval_text} | empty streak: {progress.empty_streak}")
        else:
            self.update_summary(height, len(transactions))

    async def print_transaction_detail(self, monitor: BlockchainMonitor, session, tx: Dict[str, Any]):
        """-vv 트랜잭션 본문, -vvv 트랜잭션 결과 출력"""
        verbose = getattr(self.args, 'verbose', 0) or 0
        tx_hash = tx.get("txHash")

        if verbose >= 2:
            self.print_json(f"Transaction {tx_hash}", tx)

        if verbose >= 3:
            result = await monitor.rpc_call(session, "icx_getTransactionResult", {"txHash": tx_hash})
            if result and not result.get("error"):
                self.print_json(f"Transaction result {tx_hash}", result)
            else:
                self.log_warning(f"Failed to get transaction result {tx_hash}: {escape(str(result))}")

    def print_json(self, title: str, data: Any):
        """제목과 JSON 출력"""
        self.log_info(escape(title))
        pawn.console.print_json(data=data)

    def update_summary(self, height: int, tx_count: int):
        """상태 줄이 없을 때 주기적으로 블록 생성 요약 출력"""
        progress = self.progress
        if progress.window_start_height is None:
            progress.window_start_height = height
        progress.window_blocks += 1
        progress.window_tx_count += tx_count

        if time.monotonic() - progress.window_started_at < SUMMARY_INTERVAL:
            return

        tx_text = f"{progress.window_tx_count} tx" if progress.window_tx_count else "no transactions"
        self.log_info(f"⏱ #{progress.window_start_height:,}~#{height:,}: {progress.window_blocks} blocks produced, {tx_text}")
        progress.window_start_height = None
        progress.window_blocks = 0
        progress.window_tx_count = 0
        progress.window_started_at = time.monotonic()

    async def handle_block_notification(self, monitor: BlockchainMonitor, session, notification: Dict[str, Any]):
        """goloop 블록 알림 처리"""
        height = int(notification["height"], 16)
        self.progress.last_height = height

        block = await monitor.rpc_call(session, "icx_getBlockByHeight", {"height": hex(height)})
        if block and not block.get("error"):
            await self.process_block(monitor, session, block, height)
        else:
            self.log_warning(f"Failed to get block #{height}: {escape(str(block))}")

        for filter_logs in notification.get("logs") or []:
            for result_logs in filter_logs:
                for event_log in result_logs:
                    indexed = event_log.get("indexed") or []
                    signature = indexed[0] if indexed else ""
                    self.log_info(escape(
                        f"🔔 Block #{height} {event_log.get('scoreAddress')} {signature} "
                        f"indexed={indexed[1:]} data={event_log.get('data')}"
                    ))

        if notification.get("indexes") and not notification.get("logs"):
            self.log_info(escape(
                f"🔔 Block #{height} filter matched: indexes={notification['indexes']} events={notification.get('events')}"
            ))

    async def run_goloop(self, task: WebSocketTask) -> int:
        """goloop 블록/이벤트 구독"""
        request = dict(task.goloop_request or {})
        monitor = BlockchainMonitor(endpoint_url=task.rpc_url, check_tx_result=False, logger=self)
        is_block_path = urlparse(task.url).path.rstrip('/').endswith('/block')

        async with aiohttp.ClientSession() as session:
            if 'height' not in request:
                last_height = await monitor.get_last_block_height(session)
                if not last_height:
                    self.log_error(f"Failed to get the latest block height from {task.rpc_url}")
                    return 1
                request['height'] = hex(last_height)

            try:
                ws = await self.connect(session, task)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                self.log_error(f"Failed to connect to {task.url}: {escape(describe_connect_error(e, task.timeout))}")
                return 1

            try:
                request_text = json.dumps(request)
                await ws.send_str(request_text)
                self.log_info(f"📤 {escape(request_text)}")

                try:
                    reply = await ws.receive(timeout=task.timeout)
                except asyncio.TimeoutError:
                    self.log_error(f"No response to the subscription request within {task.timeout}s")
                    return 1

                ack = {}
                if reply.type == aiohttp.WSMsgType.TEXT:
                    try:
                        ack = json.loads(reply.data)
                    except ValueError:
                        pass
                if not isinstance(ack, dict) or ack.get("code") != 0:
                    self.log_error(f"Subscription rejected: {escape(str(reply.data).strip())}")
                    return 1

                self.log_success(f"Subscribed to {task.url} from height {request['height']}")
                self.progress = BlockProgress()

                # pawn.console은 force_terminal이라 리다이렉트된 출력에도 스피너 제어 문자를 기록하므로 실제 TTY에서만 상태 줄을 쓴다
                use_status = is_block_path and sys.stdout.isatty()
                with pawn.console.status("Waiting for blocks...") if use_status else nullcontext() as status:
                    self.status = status
                    return await self.receive_notifications(ws, monitor, session, is_block_path)
            finally:
                await ws.close()

    async def receive_notifications(self, ws: aiohttp.ClientWebSocketResponse, monitor: BlockchainMonitor,
                                    session, is_block_path: bool) -> int:
        """goloop 알림 수신"""
        stall_threshold = getattr(self.args, 'diff', 3)
        last_block_at = time.monotonic()
        next_stall_warning = stall_threshold

        while True:
            timeout = None
            if is_block_path:
                # aiohttp는 timeout 0을 제한 없음으로 처리하므로 기한이 지나도 양수 값으로 대기한다
                timeout = max(last_block_at + next_stall_warning - time.monotonic(), MIN_RECEIVE_TIMEOUT)

            try:
                msg = await ws.receive(timeout=timeout)
            except asyncio.TimeoutError:
                last_height = self.progress.last_height
                since = f"#{last_height:,}" if last_height is not None else "subscription"
                self.log_warning(f"No new block for {time.monotonic() - last_block_at:.0f}s since {since}")
                next_stall_warning += STALL_REPEAT_INTERVAL
                continue

            if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                break
            if msg.type == aiohttp.WSMsgType.ERROR:
                self.log_error(f"WebSocket error: {ws.exception()!r}")
                return 1
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue

            try:
                notification = json.loads(msg.data)
            except ValueError:
                self.log_warning(f"Non-JSON notification: {escape(msg.data.rstrip())}")
                continue

            if "progress" in notification:
                if getattr(self.args, 'verbose', 0):
                    self.log_info(f"⏩ Progress: {notification['progress']}")
                continue

            if is_block_path:
                last_block_at = time.monotonic()
                next_stall_warning = stall_threshold
                await self.handle_block_notification(monitor, session, notification)
            else:
                self.log_info(f"📩 {escape(msg.data.rstrip())}")

            if getattr(self.args, 'once', False):
                return 0

        self.log_error(f"Subscription closed by server (code={ws.close_code})")
        return 1

    def show_dry_run(self, task: WebSocketTask):
        """실제 연결 없이 수행할 작업 출력"""
        pawn.console.log(f"[DRY RUN] Would connect to: {task.url}")
        if task.goloop_request is not None:
            request = dict(task.goloop_request)
            request.setdefault('height', '<latest>')
            pawn.console.log(f"[DRY RUN] Would call JSON-RPC: {task.rpc_url}")
            pawn.console.log(f"[DRY RUN] Would send subscription request: {escape(json.dumps(request))}")
        elif task.message:
            pawn.console.log(f"[DRY RUN] Would send message: {escape(task.message)}")

    async def run_async(self) -> int:
        """WebSocket CLI 실행"""
        self.setup_config()
        self.print_banner()

        # 작업 생성
        task = self.create_task()
        if not task:
            return 1

        if getattr(self.args, 'dry_run', False):
            self.show_dry_run(task)
            return 0

        if getattr(self.args, 'goloop', False):
            return await self.run_goloop(task)

        if getattr(self.args, 'monitor', False):
            return await self.run_monitor(task)

        return await self.run_stream(task)


def get_arguments(parser: ArgumentParser):
    """인수 정의 (레거시 호환)"""
    cli = WebSocketCLI()
    cli.get_arguments(parser)


def main():
    """메인 함수 (레거시 호환)"""
    cli = WebSocketCLI()
    return cli.main()


if __name__ == '__main__':
    import sys
    sys.exit(main())
