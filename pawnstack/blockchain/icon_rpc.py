"""ICON JSON-RPC v3 비동기 클라이언트"""

import asyncio
import time
from typing import Any, Dict, Optional
from urllib.parse import urlsplit, urlunsplit

from pawnstack.http.client import HttpClient

CHAIN_SCORE_ADDRESS = "cx0000000000000000000000000000000000000000"
API_PATH = "/api/v3"
DEBUG_API_PATH = "/api/v3d"
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_WAIT_TIMEOUT_SECONDS = 60.0
DEFAULT_WAIT_INTERVAL_SECONDS = 2.0
# goloop JSON-RPC 에러 코드 중 "아직 블록에 안 들어감"을 뜻하는 것들: Pending, Executing, NotFound.
PENDING_ERROR_CODES = {-31002, -31003, -31004}


class IconRpcError(RuntimeError):
    def __init__(self, code: Optional[int], message: str, method: str = ""):
        self.code = code
        self.message = message
        self.method = method
        super().__init__(f"{method}: {message}" if method else message)


class TransactionWaitTimeout(RuntimeError):
    """결과를 기다리다 시간이 다 됨. 실패가 아니라 '모름'이므로 다시 보내면 안 된다."""

    def __init__(self, tx_hash: str, timeout: float):
        self.tx_hash = tx_hash
        super().__init__(f"{timeout:.0f}초 안에 결과를 받지 못했습니다 (txHash={tx_hash})")


def to_debug_url(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=DEBUG_API_PATH))


class IconRpcClient:
    def __init__(self, url: str, http_client: Optional[HttpClient] = None, timeout: float = DEFAULT_TIMEOUT_SECONDS):
        self.url = url
        self.debug_url = to_debug_url(url)
        self.http = http_client or HttpClient(timeout=timeout)
        self._request_id = 0

    async def request(self, method: str, params: Optional[Dict[str, Any]] = None, url: Optional[str] = None) -> Any:
        self._request_id += 1
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": self._request_id, "method": method}
        if params is not None:
            payload["params"] = params
        response = await self.http.post(url or self.url, json=payload, headers={"Content-Type": "application/json"})
        try:
            body = response.json()
        except ValueError as e:
            raise IconRpcError(None, f"HTTP {response.status_code}: JSON이 아닌 응답", method) from e
        if body.get("error"):
            error = body["error"]
            raise IconRpcError(error.get("code"), error.get("message", str(error)), method)
        if "result" not in body:
            raise IconRpcError(None, f"HTTP {response.status_code}: result가 없는 응답", method)
        return body["result"]

    async def call(self, to: str, method: str, params: Optional[Dict[str, Any]] = None) -> Any:
        data: Dict[str, Any] = {"method": method}
        if params:
            data["params"] = params
        return await self.request("icx_call", {"to": to, "dataType": "call", "data": data})

    async def get_balance(self, address: str) -> int:
        return int(await self.request("icx_getBalance", {"address": address}), 16)

    async def get_step_price(self) -> int:
        return int(await self.call(CHAIN_SCORE_ADDRESS, "getStepPrice"), 16)

    async def get_last_block_height(self) -> int:
        block = await self.request("icx_getLastBlock")
        return int(block["height"])

    async def estimate_step(self, tx: Dict[str, Any]) -> int:
        unsigned = {key: value for key, value in tx.items() if key not in ("stepLimit", "signature")}
        return int(await self.request("debug_estimateStep", unsigned, url=self.debug_url), 16)

    async def send_transaction(self, signed_tx: Dict[str, Any]) -> str:
        return await self.request("icx_sendTransaction", signed_tx)

    async def wait_transaction_result(
        self,
        tx_hash: str,
        timeout: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
        interval: float = DEFAULT_WAIT_INTERVAL_SECONDS,
    ) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            try:
                return await self.request("icx_getTransactionResult", {"txHash": tx_hash})
            except IconRpcError as e:
                if e.code not in PENDING_ERROR_CODES:
                    raise
            if time.monotonic() >= deadline:
                raise TransactionWaitTimeout(tx_hash, timeout)
            await asyncio.sleep(interval)
