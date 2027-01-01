import json
from unittest.mock import AsyncMock

import pytest
from gcloud.aio.pubsub import PublisherClient
from gcloud.aio.pubsub import PubsubMessage
from gcloud.aio.pubsub.publisher_client import PUBLISH_MAX_BYTES
from gcloud.aio.pubsub.publisher_client import PUBLISH_MAX_MESSAGES


def _make_client() -> tuple[PublisherClient, AsyncMock]:
    session = AsyncMock()
    client = PublisherClient(
        api_root='http://localhost:8681/v1', session=session,
    )
    client.session = session
    return client, session


@pytest.mark.asyncio
async def test_publish_splits_when_message_count_exceeds_limit():
    client, session = _make_client()
    responses = [
        AsyncMock(json=AsyncMock(return_value={
            'messageIds': [str(i) for i in range(PUBLISH_MAX_MESSAGES)],
        })),
        AsyncMock(json=AsyncMock(return_value={
            'messageIds': [str(PUBLISH_MAX_MESSAGES)],
        })),
    ]
    session.post.side_effect = responses

    messages = [
        PubsubMessage(f'msg-{i}'.encode())
        for i in range(PUBLISH_MAX_MESSAGES + 1)
    ]
    result = await client.publish('projects/p/topics/t', messages)

    assert session.post.call_count == 2
    first_payload = json.loads(session.post.call_args_list[0].kwargs['data'])
    second_payload = json.loads(session.post.call_args_list[1].kwargs['data'])
    assert len(first_payload['messages']) == PUBLISH_MAX_MESSAGES
    assert len(second_payload['messages']) == 1
    assert len(result['messageIds']) == PUBLISH_MAX_MESSAGES + 1
    assert result['messageIds'][-1] == str(PUBLISH_MAX_MESSAGES)


@pytest.mark.asyncio
async def test_publish_splits_when_payload_exceeds_byte_limit():
    client, session = _make_client()
    session.post.side_effect = [
        AsyncMock(json=AsyncMock(return_value={'messageIds': ['1', '2']})),
        AsyncMock(json=AsyncMock(return_value={'messageIds': ['3']})),
    ]

    # Each 3 MiB raw message base64-encodes to ~4 MiB JSON; two fit in
    # 10 MiB, three exceed 10 MiB.
    chunk = b'a' * (3 * 1024 * 1024)
    messages = [PubsubMessage(chunk) for _ in range(3)]

    result = await client.publish('projects/p/topics/t', messages)

    assert session.post.call_count == 2
    for call in session.post.call_args_list:
        payload = call.kwargs['data']
        assert len(payload) <= PUBLISH_MAX_BYTES
        assert call.kwargs['headers']['Content-Length'] == str(len(payload))
    first_payload = json.loads(session.post.call_args_list[0].kwargs['data'])
    second_payload = json.loads(session.post.call_args_list[1].kwargs['data'])
    assert len(first_payload['messages']) == 2
    assert len(second_payload['messages']) == 1
    assert result == {'messageIds': ['1', '2', '3']}


@pytest.mark.asyncio
async def test_publish_raises_before_sending_if_single_message_too_large():
    client, session = _make_client()
    small = PubsubMessage(b'ok')
    oversized = PubsubMessage(b'x' * (8 * 1024 * 1024))

    with pytest.raises(ValueError, match='exceeds'):
        await client.publish('projects/p/topics/t', [small, oversized])

    assert session.post.call_count == 0


@pytest.mark.asyncio
async def test_publish_single_batch_exact_payload_and_response():
    client, session = _make_client()
    session.post.return_value = AsyncMock(
        json=AsyncMock(return_value={'messageIds': ['42']}),
    )
    msg = PubsubMessage(b'hello', key='val')

    result = await client.publish('projects/p/topics/t', [msg])

    assert session.post.call_count == 1
    expected = json.dumps({'messages': [msg.to_repr()]}).encode('utf-8')
    assert session.post.call_args.kwargs['data'] == expected
    assert session.post.call_args.kwargs['headers']['Content-Length'] == str(
        len(expected),
    )
    assert result == {'messageIds': ['42']}


@pytest.mark.asyncio
async def test_publish_empty_messages_returns_empty_dict():
    client, session = _make_client()

    result = await client.publish('projects/p/topics/t', [])

    assert result == {}
    assert session.post.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['post', 'json'])
async def test_publish_stops_after_batch_error(monkeypatch, failure):
    monkeypatch.setattr(
        'gcloud.aio.pubsub.publisher_client.PUBLISH_MAX_MESSAGES', 1,
    )
    client, session = _make_client()
    first = AsyncMock(json=AsyncMock(return_value={'messageIds': ['1']}))
    error = RuntimeError('second batch')
    second = error if failure == 'post' else AsyncMock(
        json=AsyncMock(side_effect=error),
    )
    session.post.side_effect = [first, second]
    messages = [PubsubMessage(data) for data in (b'a', b'b', b'c')]

    with pytest.raises(RuntimeError) as exc:
        await client.publish('projects/p/topics/t', messages)

    assert exc.value is error
    first.json.assert_called_once_with()
    assert session.post.call_count == 2
