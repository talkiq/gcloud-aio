# pylint: disable=too-many-lines
import binascii
import enum
import gzip
import io
import json
import logging
import mimetypes
import os
import warnings
import zlib
from collections.abc import AsyncIterable
from collections.abc import AsyncIterator
from collections.abc import Iterator
from typing import Any
from typing import AnyStr
from typing import IO
from typing import Self
from urllib.parse import quote
from urllib.parse import urlsplit

from gcloud.aio.auth import AioSession  # pylint: disable=no-name-in-module
from gcloud.aio.auth import BUILD_GCLOUD_REST  # pylint: disable=no-name-in-module
from gcloud.aio.auth import Token  # pylint: disable=no-name-in-module

from .bucket import Bucket
from .constants import DEFAULT_TIMEOUT

# Selectively load libraries based on the package
if BUILD_GCLOUD_REST:
    from time import sleep
    from requests import ConnectionError as ConnectionFailure
    from requests import HTTPError as ResponseError
    from requests import Session
    from requests import Timeout as RequestTimeout
    from builtins import open as file_open
else:
    from aiofiles import open as file_open  # type: ignore[no-redef]
    from asyncio import sleep  # type: ignore[assignment]
    from asyncio import (  # type: ignore[assignment]
        TimeoutError as RequestTimeout,
    )
    from aiohttp import (  # type: ignore[assignment]
        ClientConnectionError as ConnectionFailure,
    )
    from aiohttp import (  # type: ignore[assignment]
        ClientResponseError as ResponseError,
    )
    from aiohttp import ClientSession as Session  # type: ignore[assignment]

API_ROOT = 'https://www.googleapis.com'
# Signed URLs target the XML API, which production serves from a different
# host than the JSON API.
API_ROOT_SIGNED_URL = 'https://storage.googleapis.com'
MAX_CONTENT_LENGTH_SIMPLE_UPLOAD = 5 * 1024 * 1024  # 5 MB
# Must be a multiple of 256 KiB; GCS recommends at least 8 MiB.
UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024
SCOPES = [
    'https://www.googleapis.com/auth/devstorage.full_control',
]

log = logging.getLogger(__name__)


def init_api_root(
        api_root: str | None, api_is_dev: bool | None = None,
) -> tuple[bool, str]:
    if api_root:
        return api_is_dev is None or api_is_dev, api_root

    host = os.environ.get('STORAGE_EMULATOR_HOST')
    if host:
        if not host.startswith('http'):
            warnings.warn('STORAGE_EMULATOR_HOST must include http:// prefix',
                          DeprecationWarning)
            host = f'http://{host}'
        return True, host

    return False, API_ROOT


def choose_boundary() -> str:
    """Stolen from urllib3.filepost.choose_boundary() as of v1.26.2."""
    return binascii.hexlify(os.urandom(16)).decode('ascii')


def encode_multipart_formdata(
    fields: list[tuple[dict[str, str], bytes]],
    boundary: str,
) -> tuple[bytes, str]:
    """
    Stolen from urllib3.filepost.encode_multipart_formdata() as of v1.26.2.

    Very heavily modified to be compatible with our gcloud-rest converter and
    to avoid unnecessary urllib3 dependencies (since that's only included with
    requests, not aiohttp).
    """
    body: list[bytes] = []
    for headers, data in fields:
        body.append(f'--{boundary}\r\n'.encode())

        # The below is from RequestFields.render_headers()
        # Since we only use Content-Type, we could simplify the below to a
        # single line... but probably best to be safe for future modifications.
        for field in [
            'Content-Disposition', 'Content-Type',
            'Content-Location',
        ]:
            value = headers.pop(field, None)
            if value:
                body.append(f'{field}: {value}\r\n'.encode())
        for field, value in headers.items():
            # N.B. potential bug copied from urllib3 code; zero values should
            # be sent! Keeping it for now, since Google libs use urllib3 for
            # their examples.
            if value:
                body.append(f'{field}: {value}\r\n'.encode())

        body.append(b'\r\n')
        body.append(data)
        body.append(b'\r\n')

    body.append(f'--{boundary}--\r\n'.encode())

    # N.B. 'multipart/form-data' in upstream, but Google wants 'related'
    content_type = f'multipart/related; boundary={boundary}'

    return b''.join(body), content_type


class UploadType(enum.Enum):
    SIMPLE = 1
    RESUMABLE = 2
    MULTIPART = 3  # unused: SIMPLE upgrades to MULTIPART when metadata exists


class StreamResponse:
    """
    This class provides an abstraction between the slightly different
    recommended streaming implementations between requests and aiohttp.
    """

    def __init__(self, response: Any) -> None:
        self._response = response
        self._iter: Iterator[bytes] | None = None

    @property
    def content_length(self) -> int:
        return int(self._response.headers.get('content-length', 0))

    async def read(self, size: int = -1) -> bytes:
        chunk: bytes
        if BUILD_GCLOUD_REST:
            if self._iter is None:
                self._iter = self._response.iter_content(chunk_size=size)
            chunk = next(self._iter, b'')
        else:
            chunk = await self._response.content.read(size)
        return chunk

    async def __aenter__(self) -> Any:
        # strictly speaking, since this method can't be called via gcloud-rest,
        # we know the return type is aiohttp.ClientResponse
        return await self._response.__aenter__()

    async def __aexit__(self, *exc_info: Any) -> None:
        await self._response.__aexit__(*exc_info)


class Storage:
    _api_root: str
    _api_is_dev: bool
    _api_root_read: str
    _api_root_write: str

    def __init__(
            self, *,
            service_file: str | IO[AnyStr] | None = None,
            token: Token | None = None,
            session: Session | None = None,
            api_root: str | None = None,
            api_is_dev: bool | None = None,
    ) -> None:
        self._api_is_dev, self._api_root = init_api_root(api_root, api_is_dev)
        self._api_root_read = f'{self._api_root}/storage/v1/b'
        self._api_root_write = f'{self._api_root}/upload/storage/v1/b'

        self.session = AioSession(session, verify_ssl=not self._api_is_dev)
        self.token = token or Token(
            service_file=service_file, scopes=SCOPES,
            session=self.session.session,  # type: ignore[arg-type]
        )

    @property
    def signed_url_api_root(self) -> str:
        """The scheme and host which signed URLs for this client target."""
        if self._api_root == API_ROOT:
            return API_ROOT_SIGNED_URL

        parts = urlsplit(self._api_root)
        return f'{parts.scheme}://{parts.netloc}'

    async def _headers(self) -> dict[str, str]:
        if self._api_is_dev:
            return {}

        token = await self.token.get()
        return {
            'Authorization': f'Bearer {token}',
        }

    # This method makes the following API call:
    # https://cloud.google.com/storage/docs/json_api/v1/buckets/list
    async def list_buckets(
        self, project: str, *,
        params: dict[str, str] | None = None,
        headers: dict[str, Any] | None = None,
        session: Session | None = None,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> list[Bucket]:
        url = f'{self._api_root_read}?project={project}'
        headers = headers or {}
        headers.update(await self._headers())
        params = params or {}
        if not params.get('pageToken'):
            params['pageToken'] = ''
        s = AioSession(session) if session else self.session
        buckets = []

        while True:
            resp = await s.get(url, headers=headers,
                               params=params or {},
                               timeout=timeout)

            content: dict[str, Any] = await resp.json(content_type=None)
            for item in content.get('items', []):
                buckets.append(Bucket(self, item['id']))

            params['pageToken'] = content.get('nextPageToken', '')
            if not params['pageToken']:
                break
        return buckets

    def get_bucket(self, bucket_name: str) -> Bucket:
        return Bucket(self, bucket_name)

    async def copy(
        self, bucket: str, object_name: str,
        destination_bucket: str, *, new_name: str | None = None,
        metadata: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        session: Session | None = None,
    ) -> dict[str, Any]:
        """
        When files are too large, multiple calls to ``rewriteTo`` are made. We
        refer to the same copy job by using the ``rewriteToken`` from the
        previous return payload in subsequent ``rewriteTo`` calls.

        Using the ``rewriteTo`` GCS API is preferred in part because it is able
        to make multiple calls to fully copy an object whereas the ``copyTo``
        GCS API only calls ``rewriteTo`` once under the hood, and thus may fail
        if files are large.

        In the rare case you need to resume a copy operation, include the
        ``rewriteToken`` in the ``params`` dictionary. Once you begin a
        multi-part copy operation, you then have 1 week to complete the copy
        job.

        See https://cloud.google.com/storage/docs/json_api/v1/objects/rewrite
        """
        # pylint: disable=too-many-locals
        if not new_name:
            new_name = object_name

        url = (
            f'{self._api_root_read}/{bucket}/o/'
            f'{quote(object_name, safe="")}/rewriteTo/b/'
            f'{destination_bucket}/o/{quote(new_name, safe="")}'
        )

        # We may optionally supply metadata* to apply to the rewritten
        # object, which explains why `rewriteTo` is a POST endpoint; when no
        # metadata is given, we have to send an empty body.
        # * https://cloud.google.com/storage/docs/json_api/v1/objects#resource
        metadict = (metadata or {}).copy()
        metadict = {
            self._format_metadata_key(k): v
            for k, v in metadict.items()
        }
        if 'metadata' in metadict:
            metadict['metadata'] = {
                str(k): str(v) if v is not None else None
                for k, v in metadict['metadata'].items()
            }

        metadata_ = json.dumps(metadict)

        headers = headers or {}
        headers.update(await self._headers())
        headers.update({
            'Content-Length': str(len(metadata_)),
            'Content-Type': 'application/json; charset=UTF-8',
        })

        params = params or {}

        s = AioSession(session) if session else self.session
        resp = await s.post(
            url, headers=headers, params=params, timeout=timeout,
            data=metadata_,
        )

        data: dict[str, Any] = await resp.json(content_type=None)

        while not data.get('done') and data.get('rewriteToken'):
            params['rewriteToken'] = data['rewriteToken']
            resp = await s.post(
                url, headers=headers, params=params,
                timeout=timeout, data=metadata_,
            )
            data = await resp.json(content_type=None)

        return data

    async def delete(
        self, bucket: str, object_name: str, *,
        timeout: int = DEFAULT_TIMEOUT,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        session: Session | None = None,
    ) -> str:
        # https://cloud.google.com/storage/docs/request-endpoints#encoding
        encoded_object_name = quote(object_name, safe='')
        url = f'{self._api_root_read}/{bucket}/o/{encoded_object_name}'
        headers = headers or {}
        headers.update(await self._headers())

        s = AioSession(session) if session else self.session
        resp = await s.delete(
            url, headers=headers, params=params or {},
            timeout=timeout,
        )

        try:
            data: str = await resp.text()
        except (AttributeError, TypeError):
            data = str(resp.text)

        return data

    async def download(
        self, bucket: str, object_name: str, *,
        headers: dict[str, Any] | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        session: Session | None = None,
    ) -> bytes:
        return await self._download(
            bucket, object_name, headers=headers,
            timeout=timeout, params={'alt': 'media'},
            session=session,
        )

    async def download_to_filename(
        self, bucket: str, object_name: str,
        filename: str, **kwargs: Any,
    ) -> None:
        async with file_open(  # type: ignore[attr-defined]
                filename,
                mode='wb+',
        ) as file_object:
            await file_object.write(
                await self.download(bucket, object_name, **kwargs),
            )

    async def download_metadata(
        self, bucket: str, object_name: str, *,
        headers: dict[str, Any] | None = None,
        session: Session | None = None,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> dict[str, Any]:
        data = await self._download(
            bucket, object_name, headers=headers,
            timeout=timeout, params={'alt': 'json'},
            session=session,
        )
        metadata: dict[str, Any] = json.loads(data.decode())
        return metadata

    async def download_stream(
        self, bucket: str, object_name: str, *,
        headers: dict[str, Any] | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        session: Session | None = None,
    ) -> StreamResponse:
        """
        Download a GCS object in a buffered stream.

        Args:
            bucket: The bucket from which to download.
            object_name: The object within the bucket to download.
            headers: Custom header values for the request, such as range.
            timeout: Timeout, in seconds, for the request. Note that with this
                function, this is the time to the beginning of the response
                data (TTFB).
            session: A specific session to (re)use.

        Returns:
            StreamResponse: A object encapsulating the stream, similar to
            io.BufferedIOBase, but it only supports the read() function.
        """
        return await self._download_stream(
            bucket, object_name,
            headers=headers, timeout=timeout,
            params={'alt': 'media'},
            session=session,
        )

    async def list_objects(
        self, bucket: str, *,
        params: dict[str, str] | None = None,
        headers: dict[str, Any] | None = None,
        session: Session | None = None,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> dict[str, Any]:
        url = f'{self._api_root_read}/{bucket}/o'
        headers = headers or {}
        headers.update(await self._headers())

        s = AioSession(session) if session else self.session
        resp = await s.get(
            url, headers=headers, params=params or {},
            timeout=timeout,
        )
        data: dict[str, Any] = await resp.json(content_type=None)
        return data

    # https://cloud.google.com/storage/docs/json_api/v1/how-tos/upload
    # pylint: disable=too-many-locals
    async def upload(
        self, bucket: str, object_name: str, file_data: Any,
        *, content_type: str | None = None,
        parameters: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        metadata: dict[str, Any] | None = None,
        session: Session | None = None,
        force_resumable_upload: bool | None = None,
        zipped: bool = False,
        timeout: int = 30,
    ) -> dict[str, Any]:
        """
        Uploads `file_data`: bytes, strings, file-like objects or iterators of
        bytes or strings, such as async generators.

        Iterators longer than `UPLOAD_CHUNK_SIZE` are sent as a resumable
        upload with one request per chunk of up to that size, and `timeout`
        applies to each chunk. With `force_resumable_upload=False` they are
        read into memory and sent at once instead.
        """
        url = f'{self._api_root_write}/{bucket}/o'
        parameters = parameters or {}

        if self._is_iterator(file_data):
            chunks = self._iter_chunks(file_data)
            buffer = bytearray()
            exhausted = await self._fill_buffer(
                buffer, chunks,
                None if force_resumable_upload is False else UPLOAD_CHUNK_SIZE,
            )
            if not exhausted:
                return await self._upload_chunks(
                    url, object_name, buffer, chunks, parameters,
                    content_type=content_type, headers=headers,
                    metadata=metadata, session=session, zipped=zipped,
                    timeout=timeout,
                )
            file_data = bytes(buffer)

        stream = self._preprocess_data(file_data)

        if zipped:
            parameters['contentEncoding'] = 'gzip'
            # Here we load the file-like object data into memory in chunks and
            # re-write it compressed. This is implemented like this so we don't
            # load the whole file into memory at once.
            stream = self._compress_file_in_chunks(input_stream=stream)

        if isinstance(stream, io.StringIO):
            # HTTP requests send encoded bytes, so normalize in-memory text
            # streams before calculating Content-Length.
            stream = io.BytesIO(stream.read().encode('utf-8'))

        content_length = self._get_stream_len(stream)

        # mime detection method same as in aiohttp 3.4.4
        content_type = content_type or mimetypes.guess_type(object_name)[0]

        headers = headers or {}
        headers.update(await self._headers())
        headers.update({
            'Content-Length': str(content_length),
            'Content-Type': content_type or '',
        })

        upload_type = self._decide_upload_type(
            force_resumable_upload,
            content_length,
        )
        log.debug('using %r gcloud storage upload method', upload_type)

        if upload_type == UploadType.RESUMABLE:
            return await self._upload_resumable(
                url, object_name, stream, parameters, headers,
                metadata=metadata, session=session, timeout=timeout,
            )
        if upload_type == UploadType.SIMPLE:
            if metadata:
                return await self._upload_multipart(
                    url, object_name, stream, parameters, headers, metadata,
                    session=session, timeout=timeout,
                )
            return await self._upload_simple(
                url, object_name, stream, parameters, headers, session=session,
                timeout=timeout,
            )

        raise TypeError(f'upload type {upload_type} not supported')

    async def upload_from_filename(
        self, bucket: str, object_name: str,
        filename: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        async with file_open(  # type: ignore[attr-defined]
                filename,
                mode='rb',
        ) as file_object:
            contents = await file_object.read()
            return await self.upload(bucket, object_name, contents, **kwargs)

    # https://cloud.google.com/storage/docs/json_api/v1/objects/compose
    async def compose(
        self, bucket: str, object_name: str,
        source_object_names: list[str], *,
        content_type: str | None = None,
        params: dict[str, str] | None = None,
        headers: dict[str, Any] | None = None,
        session: Session | None = None,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> dict[str, Any]:
        url = (
            f'{self._api_root_read}/{bucket}/o/'
            f'{quote(object_name, safe="")}/compose'
        )
        headers = headers or {}
        headers.update(await self._headers())
        params = params or {}

        payload: dict[str, Any] = {
            'sourceObjects': [{'name': name} for name in source_object_names],
        }
        if content_type:
            payload['destination'] = {'contentType': content_type}
        body = json.dumps(payload).encode('utf-8')
        headers.update({
            'Content-Length': str(len(body)),
            'Content-Type': 'application/json; charset=UTF-8',
        })

        s = AioSession(session) if session else self.session
        resp = await s.post(
            url, headers=headers, params=params, timeout=timeout,
            data=body,
        )
        data: dict[str, Any] = await resp.json(content_type=None)
        return data

    @staticmethod
    def _get_stream_len(stream: IO[AnyStr]) -> int:
        current = stream.tell()
        try:
            return stream.seek(0, os.SEEK_END)
        finally:
            stream.seek(current)

    @staticmethod
    def _preprocess_data(data: Any) -> IO[Any]:
        if data is None:
            return io.StringIO('')

        if isinstance(data, bytes):
            return io.BytesIO(data)
        if isinstance(data, str):
            return io.StringIO(data)
        if isinstance(data, io.IOBase):
            return data  # type: ignore[return-value]

        raise TypeError(f'unsupported upload type: "{type(data)}"')

    @staticmethod
    def _is_iterator(data: Any) -> bool:
        # File objects are iterators too, but we can seek in those
        return (
            isinstance(data, (AsyncIterable, Iterator))
            and not isinstance(data, io.IOBase)
        )

    @staticmethod
    async def _iter_chunks(data: Any) -> AsyncIterator[bytes]:
        def split(chunk: bytes | str) -> Iterator[bytes]:
            size = UPLOAD_CHUNK_SIZE
            if isinstance(chunk, str):
                size //= 4  # UTF-8 needs up to 4 bytes per character
            for i in range(0, len(chunk), size):
                part = chunk[i:i + size]
                yield part.encode('utf-8') if isinstance(part, str) else part

        if isinstance(data, AsyncIterable):
            async for chunk in data:
                for part in split(chunk):
                    yield part
        else:
            for chunk in data:
                for part in split(chunk):
                    yield part

    @staticmethod
    async def _compress_chunks(
        head: bytes, chunks: AsyncIterator[bytes],
    ) -> AsyncIterator[bytes]:
        compressor = zlib.compressobj(wbits=zlib.MAX_WBITS | 16)  # gzip
        yield compressor.compress(head)
        async for chunk in chunks:
            yield compressor.compress(chunk)
        yield compressor.flush()

    @staticmethod
    async def _fill_buffer(
        buffer: bytearray, chunks: AsyncIterator[bytes], size: int | None,
    ) -> bool:
        """
        Reads from chunks until buffer has more than size bytes. Returns
        whether chunks got exhausted before that.
        """
        if size is not None and len(buffer) > size:
            return False

        async for chunk in chunks:
            buffer += chunk
            if size is not None and len(buffer) > size:
                return False

        return True

    @staticmethod
    def _compress_file_in_chunks(input_stream: IO[AnyStr],
                                 chunk_size: int = 8192) -> IO[bytes]:
        """
        Reads the contents of input_stream and writes it gzip-compressed to
        output_stream in chunks. The chunk size is 8Kb by default, which is a
        standard filesystem block size.
        """
        compressed_stream = io.BytesIO()

        with gzip.open(compressed_stream, 'wb') as gzipped_file:
            chunk_bytes: bytes
            while True:
                chunk = input_stream.read(chunk_size)
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk_bytes = chunk.encode('utf-8')
                else:
                    chunk_bytes = chunk

                gzipped_file.write(chunk_bytes)

        # After finishing writing, reset the buffer position so it can be read
        compressed_stream.seek(0)

        return compressed_stream

    @staticmethod
    def _decide_upload_type(
        force_resumable_upload: bool | None,
        content_length: int,
    ) -> UploadType:
        # force resumable
        if force_resumable_upload is True:
            return UploadType.RESUMABLE

        # force simple
        if force_resumable_upload is False:
            return UploadType.SIMPLE

        # decide based on Content-Length
        if content_length > MAX_CONTENT_LENGTH_SIMPLE_UPLOAD:
            return UploadType.RESUMABLE

        return UploadType.SIMPLE

    @staticmethod
    def _split_content_type(content_type: str) -> tuple[str, str | None]:
        content_type_and_encoding_split = content_type.split(';')
        content_type = content_type_and_encoding_split[0].lower().strip()

        encoding = None
        if len(content_type_and_encoding_split) > 1:
            encoding_str = content_type_and_encoding_split[1].lower().strip()
            encoding = encoding_str.split('=')[-1]

        return content_type, encoding

    @staticmethod
    def _format_metadata_key(key: str) -> str:
        """
        Formats the fixed-key metadata keys as wanted by the multipart API.

        Ex: Content-Disposition --> contentDisposition
        """
        parts = key.split('-')
        parts = [parts[0].lower()] + [p.capitalize() for p in parts[1:]]
        return ''.join(parts)

    async def _download(
        self, bucket: str, object_name: str, *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        session: Session | None = None,
    ) -> bytes:
        # https://cloud.google.com/storage/docs/request-endpoints#encoding
        encoded_object_name = quote(object_name, safe='')
        url = f'{self._api_root_read}/{bucket}/o/{encoded_object_name}'
        headers = headers or {}
        headers.update(await self._headers())

        # aiohttp and requests automatically decompress the body if this
        # argument is not passed, unless a user has explicitly disabled that
        # option at the session level in the case of aiohttp. We follow the
        # user setting by default (by passing None) and only explicitly disable
        # it when a caller explicitly requests a compressed payload.
        auto_decompress = None
        if 'accept-encoding' in {k.lower() for k in headers}:
            auto_decompress = False

        s = AioSession(session) if session else self.session

        data: bytes
        if auto_decompress is False and BUILD_GCLOUD_REST:
            # Requests lib has a different way of reading compressed data. We
            # must pass the stream=True argument and read the response using
            # the 'raw' property.
            response = await s.get(
                url, headers=headers, params=params or {},
                timeout=timeout, stream=True,
            )
            data = response.raw.read()  # type: ignore[attr-defined]
        else:
            response = await s.get(
                url, headers=headers, params=params or {},
                timeout=timeout, auto_decompress=auto_decompress,
            )
            # N.B. the GCS API sometimes returns 'application/octet-stream'
            # when a string was uploaded. To avoid potential weirdness, always
            # return a bytes object.
            try:
                data = await response.read()
            except (AttributeError, TypeError):
                data = response.content  # type: ignore[assignment]

        return data

    async def _download_stream(
        self, bucket: str, object_name: str, *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        session: Session | None = None,
    ) -> StreamResponse:
        # https://cloud.google.com/storage/docs/request-endpoints#encoding
        encoded_object_name = quote(object_name, safe='')
        url = f'{self._api_root_read}/{bucket}/o/{encoded_object_name}'
        headers = headers or {}
        headers.update(await self._headers())

        # aiohttp and requests automatically decompress the body if this
        # argument is not passed, unless a user has explicitly disabled that
        # option at the session level in the case of aiohttp. We follow the
        # user setting by default (by passing None) and only explicitly disable
        # it when a caller explicitly requests a compressed payload.
        auto_decompress = None
        if 'accept-encoding' in {k.lower() for k in headers}:
            auto_decompress = False

        s = AioSession(session) if session else self.session

        if BUILD_GCLOUD_REST:
            # stream argument is only expected by requests.Session.
            # pylint: disable=unexpected-keyword-arg
            return StreamResponse(
                s.get(
                    url, headers=headers, params=params or {},
                    timeout=timeout, stream=True,
                ),
            )
        return StreamResponse(
            await s.get(
                url, headers=headers, params=params or {},
                timeout=timeout, auto_decompress=auto_decompress,
            ),
        )

    async def _upload_simple(
        self, url: str, object_name: str,
        stream: IO[AnyStr], params: dict[str, str],
        headers: dict[str, str], *,
        session: Session | None = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        # https://cloud.google.com/storage/docs/json_api/v1/how-tos/simple-upload
        params['name'] = object_name
        params['uploadType'] = 'media'

        s = AioSession(session) if session else self.session
        resp = await s.post(
            url, data=stream, headers=headers, params=params,
            timeout=timeout,
        )
        data: dict[str, Any] = await resp.json(content_type=None)
        return data

    async def _upload_multipart(
        self, url: str, object_name: str,
        stream: IO[AnyStr], params: dict[str, str],
        headers: dict[str, str],
        metadata: dict[str, Any], *,
        session: Session | None = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        # https://cloud.google.com/storage/docs/json_api/v1/how-tos/multipart-upload
        params['uploadType'] = 'multipart'

        metadata_headers = {'Content-Type': 'application/json; charset=UTF-8'}
        metadata = {
            self._format_metadata_key(k): v
            for k, v in metadata.items()
        }
        if 'metadata' in metadata:
            metadata['metadata'] = {
                str(k): str(v) if v is not None else None
                for k, v in metadata['metadata'].items()
            }

        metadata['name'] = object_name

        raw_body: AnyStr = stream.read()
        if isinstance(raw_body, str):
            bytes_body: bytes = raw_body.encode('utf-8')
        else:
            bytes_body = raw_body

        parts = [
            (metadata_headers, json.dumps(metadata).encode('utf-8')),
            ({'Content-Type': headers['Content-Type']}, bytes_body),
        ]
        boundary = choose_boundary()
        body, content_type = encode_multipart_formdata(parts, boundary)
        headers.update({
            'Content-Type': content_type,
            'Content-Length': str(len(body)),
            'Accept': 'application/json',
        })

        s = AioSession(session) if session else self.session
        if not BUILD_GCLOUD_REST:
            # Wrap data in BytesIO to ensure aiohttp does not emit warning
            # when payload size > 1MB
            body = io.BytesIO(body)  # type: ignore[assignment]

        resp = await s.post(
            url, data=body, headers=headers, params=params,
            timeout=timeout,
        )
        data: dict[str, Any] = await resp.json(content_type=None)
        return data

    async def _upload_resumable(
        self, url: str, object_name: str,
        stream: IO[AnyStr], params: dict[str, str],
        headers: dict[str, str], *,
        metadata: dict[str, Any] | None = None,
        session: Session | None = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        # https://cloud.google.com/storage/docs/json_api/v1/how-tos/resumable-upload
        session_uri = await self._initiate_upload(
            url, object_name, params,
            headers, metadata=metadata,
            session=session,
        )
        return await self._do_upload(
            session_uri, stream, headers=headers,
            session=session, timeout=timeout,
        )

    async def _upload_chunks(
        self, url: str, object_name: str,
        head: bytearray, chunks: AsyncIterator[bytes],
        params: dict[str, str], *,
        content_type: str | None = None,
        headers: dict[str, str] | None = None,
        metadata: dict[str, Any] | None = None,
        session: Session | None = None,
        zipped: bool = False,
        timeout: int = 30,
    ) -> dict[str, Any]:
        # https://cloud.google.com/storage/docs/performing-resumable-uploads#chunked-upload
        buffer = head
        if zipped:
            params['contentEncoding'] = 'gzip'
            chunks = self._compress_chunks(bytes(head), chunks)
            buffer = bytearray()

        content_type = content_type or mimetypes.guess_type(object_name)[0]
        headers = {
            # The total size is not known yet, whatever the caller says
            k: v for k, v in (headers or {}).items()
            if k.lower() != 'content-length'
        }
        headers.update(await self._headers())
        headers['Content-Type'] = content_type or ''
        session_uri = await self._initiate_upload(
            url, object_name, params, headers, metadata=metadata,
            session=session,
        )

        offset = 0
        stalled = 0
        while True:
            exhausted = await self._fill_buffer(
                buffer, chunks, UPLOAD_CHUNK_SIZE,
            )
            body = bytes(buffer[:UPLOAD_CHUNK_SIZE])
            end = offset + len(body)
            # The total size is only known once we have reached the last chunk
            total = end if exhausted and len(body) == len(buffer) else '*'
            headers.update(await self._headers())
            headers.update({
                'Content-Length': str(len(body)),
                'Content-Range': f'bytes {offset}-{end - 1}/{total}',
            })

            resp = await self._put_with_retries(
                session_uri, io.BytesIO(body), headers=headers,
                session=session, timeout=timeout,
            )
            status = resp.status_code if BUILD_GCLOUD_REST else resp.status
            if status != 308:
                data: dict[str, Any] = await resp.json(content_type=None)
                return data

            # GCS may persist only a part of what we sent, in which case the
            # rest must be sent again. No Range means it persisted nothing.
            persisted_range = resp.headers.get('Range')
            persisted = (
                int(persisted_range.rsplit('-', 1)[-1]) + 1
                if persisted_range else 0
            )
            if offset < persisted <= end:
                del buffer[:persisted - offset]
                offset = persisted
                stalled = 0
                continue

            stalled += 1
            if stalled == 5:
                raise ValueError(
                    f'upload made no progress: sent bytes {offset}-{end - 1}, '
                    f'got Range "{persisted_range}"',
                )
            await sleep(  # type: ignore[func-returns-value,misc]
                2. ** (stalled - 1),
            )

    async def _initiate_upload(
        self, url: str, object_name: str,
        params: dict[str, str], headers: dict[str, str],
        *, metadata: dict[str, Any] | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        session: Session | None = None,
    ) -> str:
        params['uploadType'] = 'resumable'

        metadict = (metadata or {}).copy()
        metadict = {
            self._format_metadata_key(k): v
            for k, v in metadict.items()
        }
        if 'metadata' in metadict:
            metadict['metadata'] = {
                str(k): str(v) if v is not None else None
                for k, v in metadict['metadata'].items()
            }

        metadict.update({'name': object_name})
        metadata_ = json.dumps(metadict)

        post_headers = headers.copy()
        post_headers.update({
            'Content-Length': str(len(metadata_)),
            'Content-Type': 'application/json; charset=UTF-8',
            'X-Upload-Content-Type': headers['Content-Type'],
        })
        # Unknown when uploading from an iterator
        if 'Content-Length' in headers:
            post_headers['X-Upload-Content-Length'] = headers['Content-Length']

        s = AioSession(session) if session else self.session
        resp = await s.post(
            url, headers=post_headers, params=params,
            data=metadata_, timeout=timeout,
        )
        session_uri: str = resp.headers['Location']
        return session_uri

    async def _do_upload(
        self, session_uri: str, stream: IO[AnyStr],
        headers: dict[str, str], *, retries: int = 5,
        session: Session | None = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        resp = await self._put_with_retries(
            session_uri, stream, headers, retries=retries,
            session=session, timeout=timeout,
        )
        data: dict[str, Any] = await resp.json(content_type=None)
        return data

    async def _put_with_retries(
        self, session_uri: str, stream: IO[AnyStr],
        headers: dict[str, str], *, retries: int = 5,
        session: Session | None = None,
        timeout: int = 30,
    ) -> Any:
        s = AioSession(session) if session else self.session

        original_close = stream.close
        original_position = stream.tell()
        # Prevent the stream being closed if put operation fails
        stream.close = lambda: None  # type: ignore[method-assign]
        resp = None
        try:
            for tries in range(retries):
                try:
                    resp = await s.put(
                        session_uri, headers=headers,
                        data=stream, timeout=timeout,
                    )
                except (ResponseError, ConnectionFailure,
                        RequestTimeout,) as error:
                    retryable = True
                    if isinstance(error, ResponseError):
                        if BUILD_GCLOUD_REST:
                            status = (error.response.status_code
                                      if error.response is not None else None)
                        else:
                            status = getattr(error, 'status', None)

                        retryable = (
                            status in {408, 429}
                            or (status is not None and 500 <= status < 600)
                        )
                    if not retryable or tries == retries - 1:
                        raise

                    delay = 2. ** tries
                    log.warning(
                        'Upload attempt %d/%d failed with %s, '
                        'retrying in %.0fs',
                        tries + 1, retries, type(error).__name__, delay,
                    )
                    # GCS ignores resent bytes at offsets it has already
                    # persisted, so resending from the original offset is safe.
                    # https://cloud.google.com/storage/docs/resumable-uploads#resent-data
                    stream.seek(original_position)

                    await sleep(  # type: ignore[func-returns-value,misc]
                        delay,
                    )
                else:
                    break
        finally:
            original_close()

        if resp is None:
            raise ValueError('null response, this should not happen')

        return resp

    async def patch_metadata(
            self, bucket: str, object_name: str, metadata: dict[str, Any],
            *, params: dict[str, str] | None = None,
            headers: dict[str, str] | None = None,
            session: Session | None = None,
            timeout: int = DEFAULT_TIMEOUT,
    ) -> dict[str, Any]:
        # https://cloud.google.com/storage/docs/json_api/v1/objects/patch
        encoded_object_name = quote(object_name, safe='')
        url = f'{self._api_root_read}/{bucket}/o/{encoded_object_name}'
        params = params or {}
        headers = headers or {}
        headers.update(await self._headers())
        headers['Content-Type'] = 'application/json'
        body = json.dumps(metadata).encode('utf-8')

        s = AioSession(session) if session else self.session
        resp = await s.patch(
            url, data=body, headers=headers, params=params,
            timeout=timeout,
        )
        data: dict[str, Any] = await resp.json(content_type=None)
        return data

    async def get_bucket_metadata(
        self, bucket: str, *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        session: Session | None = None,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> dict[str, Any]:
        url = f'{self._api_root_read}/{bucket}'
        headers = headers or {}
        headers.update(await self._headers())

        s = AioSession(session) if session else self.session
        resp = await s.get(
            url, headers=headers, params=params or {},
            timeout=timeout,
        )
        data: dict[str, Any] = await resp.json(content_type=None)
        return data

    async def close(self) -> None:
        await self.session.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()
