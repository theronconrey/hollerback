"""Real Hollerback HTTP app + Node transport; Signal is always an AsyncMock."""

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import uvicorn

from hollerback.gateway import Gateway
from hollerback.mcp_server import build_mcp_server
from hollerback.signal_client import StreamStatus

OWNER = '11111111-1111-4111-8111-111111111111'
CONTACT = '22222222-2222-4222-8222-222222222222'
KEY = 'synthetic-probe-key-123456789'


@pytest.mark.asyncio
async def test_node_transport_against_hollerback(tmp_path):
    gateway = Gateway(signal_account='+10000000000', dm_policy='pairing',
                      pairing_path=tmp_path / 'pairing.json', mcp_enabled=False)
    for aci in (OWNER, CONTACT):
        gateway._pairing.approve(gateway._pairing.request_code(aci, None))
    signal = MagicMock(send=AsyncMock(return_value=1), status=StreamStatus())
    mcp = build_mcp_server(signal_account='+10000000000', trust=gateway._trust,
                           signal_client=signal, message_buffer=gateway._buffer,
                           agents=[('test', KEY)], host='127.0.0.1', port=0)
    server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(),
                                           host='127.0.0.1', port=0, log_level='warning'))
    task = asyncio.create_task(server.serve())
    child = None
    try:
        async with asyncio.timeout(8):
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError('Hollerback test listener stopped')
                await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            child = await asyncio.create_subprocess_exec(
                'node', str(Path(__file__).with_name('gateway-probe.mjs')),
                env={'PATH': os.defpath, 'PI_TEST_GATEWAY_URL': f'http://127.0.0.1:{port}'},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            while gateway._buffer.subscriber_count() != 1:
                if child.returncode is not None:
                    _, stderr = await child.communicate()
                    pytest.fail(stderr.decode(errors='replace'))
                await asyncio.sleep(0.01)
            await gateway._buffer.append(CONTACT, None, 'synthetic non-owner DM', 1)
            await gateway._buffer.append(OWNER, None, 'synthetic owner DM', 2)
            _, stderr = await child.communicate()
            assert child.returncode == 0, stderr.decode(errors='replace')
        signal.send.assert_awaited_once_with(OWNER, 'synthetic owner reply')
    finally:
        if child is not None and child.returncode is None:
            child.kill()
            await child.communicate()
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5)
