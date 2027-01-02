"""Real Hollerback HTTP app + Node transport; Signal is always an AsyncMock."""

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import uvicorn
import yaml

from hollerback.cli import _build_gateway
from hollerback.config import load_config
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
                env={**os.environ, 'PI_TEST_GATEWAY_URL': f'http://127.0.0.1:{port}'},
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


PI = {'name': 'pi', 'key': KEY, 'hears': ['owner'], 'answers': ['owner']}
CURSOR = {'name': 'cursor', 'key': 'synthetic-other-key-123456789'}


async def ask(port, text='synthetic owner reply', owner=OWNER):
    """What the extension's client makes of GET /whoami, and of a POST /send after it."""
    child = await asyncio.create_subprocess_exec(
        'node', str(Path(__file__).with_name('gateway-probe.mjs')),
        env={**os.environ, 'PI_TEST_GATEWAY_URL': f'http://127.0.0.1:{port}', 'PI_TEST_SEND': text,
             'PI_TEST_OWNER': owner},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(15):
            stdout, stderr = await child.communicate()
    finally:
        if child.returncode is None:
            child.kill()
            await child.communicate()
    assert child.returncode == 0, stderr.decode(errors='replace')
    return json.loads(stdout)


@pytest.mark.asyncio
async def test_node_whoami_against_hollerback(tmp_path):
    """The gateway as `hollerback start` wires and serves it, following config.yaml."""
    path = tmp_path / 'config.yaml'

    def configure(agents=(PI, CURSOR), answering=None):
        new = tmp_path / 'config.new'
        new.write_text(yaml.safe_dump({
            'daemon': {'account': '+10000000000'},
            'access': {'dm_policy': 'pairing', 'owner': OWNER},
            'pairing': {'storage': str(tmp_path / 'pairing.json')},
            'guests': {'storage': str(tmp_path / 'guests.json')},
            'mcp': {'port': 0, 'agents': list(agents)},
            **({'answering': answering} if answering else {}),
        }))
        os.replace(new, path)

    configure(answering={'owner': 'pi'})
    cfg = load_config(path)
    gateway = _build_gateway(cfg, '+10000000000', path)
    gateway._mcp_status_path = None  # not the developer's state directory
    gateway._pairing.approve(gateway._pairing.request_code(OWNER, None))
    gateway._signal = signal = MagicMock(send=AsyncMock(return_value=1), status=StreamStatus(), own_aci=None)
    task = asyncio.create_task(gateway._serve_mcp(cfg.mcp.agents))
    try:
        async with asyncio.timeout(10):
            while gateway._mcp_server is None or not gateway._mcp_server.started:
                if task.done():
                    await task
                    raise RuntimeError('Hollerback test listener stopped')
                await asyncio.sleep(0.01)
        port = gateway._mcp_server.servers[0].sockets[0].getsockname()[1]

        assert await ask(port) == {'whoami': 'answerer', 'status': 'sent'}
        signal.send.assert_awaited_once_with(OWNER, 'synthetic owner reply')
        # Markdown is refused for its text, not for the key
        assert await ask(port, '# heading') == {'whoami': 'answerer', 'status': 'unknown'}
        signal.send.reset_mock()

        refused = {'whoami': 'not answerer', 'status': 'refused'}
        configure(answering={'owner': 'cursor'})
        assert await ask(port) == refused
        # out of its `answers`, whoever answers there
        configure(agents=({**PI, 'answers': ['contacts']}, CURSOR))
        assert await ask(port) == refused
        configure(agents=({**PI, 'enabled': False}, CURSOR), answering={'owner': 'pi'})
        assert await ask(port) == refused
        # an invalid file: no key verifies
        configure(answering={'owner': 'nobody'})
        assert await ask(port) == refused
        signal.send.assert_not_awaited()

        # nobody assigned: the gateway takes the send, but this key is not the answerer
        configure()
        assert await ask(port) == {'whoami': 'not answerer', 'status': 'sent'}
        # and it follows the owner making it the answerer again
        configure(answering={'owner': 'pi'})
        assert await ask(port) == {'whoami': 'answerer', 'status': 'sent'}

        # HOLLERBACK_PI_OWNER_ACI is a contact's account: not armed, also where the key may send
        # to that contact (a key of all rights, nobody assigned to contacts) and where it may not
        gateway._pairing.approve(gateway._pairing.request_code(CONTACT, None))
        signal.send.reset_mock()
        assert await ask(port, owner=CONTACT) == {'whoami': 'other owner', 'status': 'refused'}
        configure(agents=({**PI, 'hears': ['all'], 'answers': ['all']}, CURSOR),
                  answering={'owner': 'pi', 'contacts': 'cursor'})
        assert await ask(port, owner=CONTACT) == {'whoami': 'other owner', 'status': 'refused'}
        signal.send.assert_not_awaited()
        configure(agents=({'name': 'pi', 'key': KEY}, CURSOR), answering={'owner': 'pi'})
        assert await ask(port, owner=CONTACT) == {'whoami': 'other owner', 'status': 'sent'}
        # its own key, not shown the owner's DM
        configure(agents=({**PI, 'hears': []}, CURSOR), answering={'owner': 'pi'})
        assert await ask(port) == {'whoami': 'not heard', 'status': 'sent'}
    finally:
        if gateway._mcp_server is not None:
            gateway._mcp_server.should_exit = True
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_node_whoami_without_an_owner(tmp_path):
    """access.owner unset: owner_dm is null."""
    gateway = Gateway(signal_account='+10000000000', dm_policy='pairing',
                      pairing_path=tmp_path / 'pairing.json', mcp_enabled=False)
    gateway._pairing.approve(gateway._pairing.request_code(OWNER, None))
    signal = MagicMock(send=AsyncMock(return_value=1), status=StreamStatus())
    mcp = build_mcp_server(signal_account='+10000000000', trust=gateway._trust,
                           signal_client=signal, message_buffer=gateway._buffer,
                           agents=[('pi', KEY)], host='127.0.0.1', port=0)
    server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(),
                                           host='127.0.0.1', port=0, log_level='warning'))
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError('Hollerback test listener stopped')
                await asyncio.sleep(0.01)
        assert await ask(server.servers[0].sockets[0].getsockname()[1]) == {'whoami': 'not answerer', 'status': 'sent'}
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5)
