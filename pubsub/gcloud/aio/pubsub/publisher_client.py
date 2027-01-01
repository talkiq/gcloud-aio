import json
import logging
import os
from typing import Any
from typing import AnyStr
from typing import IO
from typing import Self

from gcloud.aio.auth import AioSession  # pylint: disable=no-name-in-module
from gcloud.aio.auth import BUILD_GCLOUD_REST  # pylint: disable=no-name-in-module
from gcloud.aio.auth import Token  # pylint: disable=no-name-in-module

from .utils import PubsubMessage

# Selectively load libraries based on the package
if BUILD_GCLOUD_REST:
    from requests import Session
else:
    from aiohttp import ClientSession as Session  # type: ignore[assignment]


SCOPES = [
    'https://www.googleapis.com/auth/pubsub',
]

# https://cloud.google.com/pubsub/quotas#resource_limits
PUBLISH_MAX_MESSAGES = 1000
PUBLISH_MAX_BYTES = 10 * 1024 * 1024
_PUBLISH_ENVELOPE_PREFIX = b'{"messages": ['
_PUBLISH_ENVELOPE_SUFFIX = b']}'
_PUBLISH_ENVELOPE_BYTES = (
    len(_PUBLISH_ENVELOPE_PREFIX) + len(_PUBLISH_ENVELOPE_SUFFIX)
)
_PUBLISH_SEPARATOR = b', '
_PUBLISH_SEPARATOR_BYTES = len(_PUBLISH_SEPARATOR)

log = logging.getLogger(__name__)


def _encode_publish_batches(messages: list[PubsubMessage]) -> list[bytes]:
    payloads: list[bytes] = []
    current: list[bytes] = []
    current_bytes = _PUBLISH_ENVELOPE_BYTES

    for message in messages:
        encoded = json.dumps(message.to_repr()).encode('utf-8')
        if _PUBLISH_ENVELOPE_BYTES + len(encoded) > PUBLISH_MAX_BYTES:
            raise ValueError(
                f'Single message of {len(encoded)} bytes exceeds the '
                f'Pub/Sub publish limit of {PUBLISH_MAX_BYTES} bytes',
            )

        separator_bytes = _PUBLISH_SEPARATOR_BYTES if current else 0
        would_exceed_count = len(current) >= PUBLISH_MAX_MESSAGES
        would_exceed_bytes = (
            current_bytes + separator_bytes + len(encoded)
            > PUBLISH_MAX_BYTES
        )
        if current and (would_exceed_count or would_exceed_bytes):
            payloads.append(
                _PUBLISH_ENVELOPE_PREFIX
                + _PUBLISH_SEPARATOR.join(current)
                + _PUBLISH_ENVELOPE_SUFFIX,
            )
            current = []
            current_bytes = _PUBLISH_ENVELOPE_BYTES
            separator_bytes = 0

        current.append(encoded)
        current_bytes += separator_bytes + len(encoded)

    if current:
        payloads.append(
            _PUBLISH_ENVELOPE_PREFIX
            + _PUBLISH_SEPARATOR.join(current)
            + _PUBLISH_ENVELOPE_SUFFIX,
        )
    return payloads


def init_api_root(
        api_root: str | None, api_is_dev: bool | None = None,
) -> tuple[bool, str]:
    if api_root:
        return api_is_dev is None or api_is_dev, api_root

    host = os.environ.get('PUBSUB_EMULATOR_HOST')
    if host:
        return True, f'http://{host}/v1'

    return False, 'https://pubsub.googleapis.com/v1'


class PublisherClient:
    _api_root: str
    _api_is_dev: bool

    # TODO: add project override
    def __init__(
            self, *,
            service_file: str | IO[AnyStr] | None = None,
            session: Session | None = None,
            token: Token | None = None,
            api_root: str | None = None,
            api_is_dev: bool | None = None,
    ) -> None:
        self._api_is_dev, self._api_root = init_api_root(api_root, api_is_dev)

        self.session = AioSession(session, verify_ssl=not self._api_is_dev)
        self.token = token or Token(
            service_file=service_file, scopes=SCOPES,
            session=self.session.session,  # type: ignore[arg-type]
        )

    @staticmethod
    def project_path(project: str) -> str:
        return f'projects/{project}'

    @classmethod
    def subscription_path(cls, project: str, subscription: str) -> str:
        return f'{cls.project_path(project)}/subscriptions/{subscription}'

    @classmethod
    def topic_path(cls, project: str, topic: str) -> str:
        return f'{cls.project_path(project)}/topics/{topic}'

    async def _headers(self) -> dict[str, str]:
        headers = {
            'Content-Type': 'application/json',
        }
        if self._api_is_dev:
            return headers

        token = await self.token.get()
        headers['Authorization'] = f'Bearer {token}'
        return headers

    # TODO: implement that various methods from:
    # https://github.com/googleapis/python-pubsub/blob/master/google/cloud/pubsub_v1/gapic/publisher_client.py

    # https://cloud.google.com/pubsub/docs/reference/rest/v1/projects.topics/list
    async def list_topics(
        self, project: str,
        query_params: dict[str, str] | None = None, *,
        session: Session | None = None,
        timeout: int = 10,
    ) -> dict[str, Any]:
        """
        List topics
        """
        url = f'{self._api_root}/{project}/topics'
        headers = await self._headers()
        s = AioSession(session) if session else self.session
        resp = await s.get(
            url, headers=headers, params=query_params,
            timeout=timeout,
        )
        result: dict[str, Any] = await resp.json()
        return result

    # https://cloud.google.com/pubsub/docs/reference/rest/v1/projects.topics/create
    async def create_topic(
        self, topic: str,
        body: dict[str, Any] | None = None, *,
        session: Session | None = None,
        timeout: int = 10,
    ) -> dict[str, Any]:
        """
        Create topic.
        """
        url = f'{self._api_root}/{topic}'
        headers = await self._headers()
        encoded = json.dumps(body or {}).encode()
        s = AioSession(session) if session else self.session
        resp = await s.put(url, data=encoded, headers=headers, timeout=timeout)
        result: dict[str, Any] = await resp.json()
        return result

    # https://cloud.google.com/pubsub/docs/reference/rest/v1/projects.topics/delete
    async def delete_topic(
        self, topic: str, *,
        session: Session | None = None,
        timeout: int = 10,
    ) -> None:
        """
        Delete topic.
        """
        url = f'{self._api_root}/{topic}'
        headers = await self._headers()
        s = AioSession(session) if session else self.session
        await s.delete(url, headers=headers, timeout=timeout)

    # https://cloud.google.com/pubsub/docs/reference/rest/v1/projects.topics/publish
    async def publish(
        self, topic: str, messages: list[PubsubMessage],
        session: Session | None = None,
        timeout: int = 10,
    ) -> dict[str, Any]:
        """Publish messages in batches that fit the Pub/Sub request limits.

        If a batch fails, the exception propagates and later batches are
        skipped. Earlier batches stay published, but their message IDs are
        not returned. Retrying the entire list can duplicate messages.
        """
        if not messages:
            return {}

        payloads = _encode_publish_batches(messages)
        url = f'{self._api_root}/{topic}:publish'
        base_headers = await self._headers()
        s = AioSession(session) if session else self.session

        if len(payloads) == 1:
            headers = {
                **base_headers,
                'Content-Length': str(len(payloads[0])),
            }
            resp = await s.post(
                url, data=payloads[0], headers=headers,
                timeout=timeout,
            )
            data: dict[str, Any] = await resp.json()
            return data

        message_ids: list[str] = []
        for payload in payloads:
            headers = {**base_headers, 'Content-Length': str(len(payload))}
            resp = await s.post(
                url, data=payload, headers=headers,
                timeout=timeout,
            )
            batch_data: dict[str, Any] = await resp.json()
            message_ids.extend(batch_data.get('messageIds', []))
        return {'messageIds': message_ids}

    async def close(self) -> None:
        await self.session.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()
