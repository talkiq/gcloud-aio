import gzip
import re
import threading
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer

import pytest
from gcloud.aio.auth import BUILD_GCLOUD_REST  # pylint: disable=no-name-in-module
from gcloud.aio.storage import storage as aio_storage

# Selectively load libraries based on the package
if BUILD_GCLOUD_REST:
    from requests import HTTPError as ResponseError
    from requests import Session
else:
    from aiohttp import ClientResponseError as ResponseError
    from aiohttp import ClientSession as Session


# pylint: disable=redefined-outer-name

CHUNK_SIZE = 10
CONTENT_RANGE = re.compile(r'^bytes (\d+)-(\d+)/(\*|\d+)$')


class FakeGcsServer(HTTPServer):
    """Implements enough of GCS to receive simple and chunked uploads."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.posts = []
        self.ranges = []
        self.data = b''
        # Statuses to fail the next PUTs with
        self.failures = []
        # How many bytes the next PUTs persist, rather than all of them
        self.persists = []

    @property
    def url(self):
        ip, port = self.server_address
        return f'http://{ip}:{port}'


class FakeGcsHandler(BaseHTTPRequestHandler):
    server: FakeGcsServer

    def log_message(self, *args):  # pylint: disable=arguments-differ
        pass

    def _respond(self, status, headers=None):
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        payload = b'' if status == 308 else b'{"done": true}'
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        self.server.posts.append((self.path, self.headers, body))
        self._respond(200, {'Location': self.server.url})

    def do_PUT(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        self.server.ranges.append(self.headers['Content-Range'])
        if self.server.failures:
            self._respond(self.server.failures.pop(0))
            return

        match = CONTENT_RANGE.match(self.headers['Content-Range'])
        assert match
        first, last, total = match.groups()
        assert int(first) == len(self.server.data)
        assert int(last) - int(first) + 1 == len(body)

        if self.server.persists:
            body = body[:self.server.persists.pop(0)]
        self.server.data += body
        if total != '*' and len(self.server.data) == int(total):
            self._respond(200)
        elif self.server.data:
            last = len(self.server.data) - 1
            self._respond(308, {'Range': f'bytes=0-{last}'})
        else:
            self._respond(308)


@pytest.fixture(scope='function')
def server():
    srv = FakeGcsServer(('localhost', 0), FakeGcsHandler)
    thread = threading.Thread(
        target=srv.serve_forever,
        kwargs={'poll_interval': 0.01},
    )
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        thread.join()
        srv.server_close()


@pytest.fixture(scope='function', autouse=True)
def small_chunks(monkeypatch):
    async def fake_sleep(_delay):
        pass

    monkeypatch.setattr(aio_storage, 'UPLOAD_CHUNK_SIZE', CHUNK_SIZE)
    monkeypatch.setattr(aio_storage, 'sleep', fake_sleep)


async def agenerate(*chunks):
    for chunk in chunks:
        yield chunk


def generate(*chunks):
    yield from chunks


async def upload(server, file_data, **kwargs):
    async with Session() as session:
        storage = aio_storage.Storage(session=session, api_root=server.url)
        return await storage.upload('bucket', 'a.txt', file_data, **kwargs)


@pytest.mark.parametrize('generator', [agenerate, generate])
@pytest.mark.parametrize(
    'chunks,ranges',
    [
        ([b'0123456789', b'a'], ['0-9/*', '10-10/11']),
        ([b'0123', '456789', '\u00e9'], ['0-9/*', '10-11/12']),
        ([b'0123456789' * 2], ['0-9/*', '10-19/20']),
        ([b'0123456789' * 2 + b'a'], ['0-9/*', '10-19/*', '20-20/21']),
        ([b'x'] * 25 + [b''], ['0-9/*', '10-19/*', '20-24/25']),
    ],
)
async def test_uploads_long_iterator_in_chunks(
    server, generator, chunks, ranges,
):
    assert await upload(server, generator(*chunks)) == {'done': True}

    assert server.ranges == [f'bytes {r}' for r in ranges]
    assert server.data == b''.join(
        c.encode() if isinstance(c, str) else c for c in chunks
    )

    (path, headers, _), = server.posts
    assert 'uploadType=resumable' in path
    assert headers['X-Upload-Content-Type'] == 'text/plain'
    assert 'X-Upload-Content-Length' not in headers


@pytest.mark.parametrize('generator', [agenerate, generate])
@pytest.mark.parametrize('chunks', [[], [b''], [b'0123', '456789']])
async def test_uploads_short_iterator_at_once(server, generator, chunks):
    await upload(server, generator(*chunks))

    (path, _, body), = server.posts
    assert 'uploadType=media' in path
    assert body == (b'0123456789' if len(chunks) == 2 else b'')
    assert not server.ranges


async def test_reads_iterator_into_memory_when_resumable_is_disabled(server):
    await upload(
        server, agenerate(*[b'0123456789'] * 3), force_resumable_upload=False,
    )

    (path, _, body), = server.posts
    assert 'uploadType=media' in path
    assert body == b'0123456789' * 3


async def test_does_not_read_ahead_of_the_upload(server):
    persisted = []

    async def produce():
        for _ in range(5):
            persisted.append(len(server.data))
            yield b'0123456789'

    await upload(server, produce())

    # One more chunk is needed to tell whether the previous one was the last
    assert persisted == [0, 0, 10, 20, 30]


@pytest.mark.parametrize('data', [b'0123456789' * 9, '\U0001f600' * 25])
async def test_buffers_at_most_two_chunks(server, mocker, data):
    sizes = []
    # pylint: disable-next=protected-access
    fill_buffer = aio_storage.Storage._fill_buffer

    async def spy(buffer, *args):
        result = await fill_buffer(buffer, *args)
        sizes.append(len(buffer))
        return result

    mocker.patch.object(aio_storage.Storage, '_fill_buffer', staticmethod(spy))

    await upload(server, agenerate(data))

    assert max(sizes) <= 2 * CHUNK_SIZE
    assert server.data == (data.encode() if isinstance(data, str) else data)


async def test_sends_metadata(server):
    await upload(
        server, agenerate(b'0123456789', b'a'),
        metadata={'Content-Disposition': 'inline'},
    )

    assert server.posts[0][2] == (
        b'{"contentDisposition": "inline", "name": "a.txt"}'
    )


@pytest.mark.parametrize('chunks', [[b'01', '23'], [b'0123456789'] * 3])
async def test_compresses(server, chunks):
    await upload(server, agenerate(*chunks), zipped=True)

    path, _, body = server.posts[0]
    assert 'contentEncoding=gzip' in path
    expected = b'0123' if len(chunks) == 2 else b'0123456789' * 3
    assert gzip.decompress(server.data or body) == expected


async def test_retries_chunk(server):
    server.failures = [503]

    await upload(server, agenerate(b'0123456789', b'a'))

    assert server.ranges == [
        'bytes 0-9/*', 'bytes 0-9/*', 'bytes 10-10/11',
    ]
    assert server.data == b'0123456789a'


async def test_resends_what_was_not_persisted(server):
    server.persists = [4, 10, 1]

    await upload(server, agenerate(b'0123456789', b'abcdef'))

    assert server.ranges == [
        'bytes 0-9/*', 'bytes 4-13/*', 'bytes 14-15/16', 'bytes 15-15/16',
    ]
    assert server.data == b'0123456789abcdef'


async def test_resends_chunk_when_nothing_was_persisted(server):
    server.persists = [0, 0, 10, 0, 1]

    await upload(server, agenerate(b'0123456789', b'a'))

    assert server.ranges == ['bytes 0-9/*'] * 3 + ['bytes 10-10/11'] * 2
    assert server.data == b'0123456789a'


async def test_gives_up_when_nothing_is_persisted(server):
    server.persists = [0] * 5

    with pytest.raises(ValueError, match='no progress'):
        await upload(server, agenerate(b'0123456789', b'a'))

    assert server.ranges == ['bytes 0-9/*'] * 5


async def test_ignores_content_length_header(server):
    headers = {'Content-Length': '99', 'X-Custom': 'yes'}

    await upload(server, agenerate(b'0123456789', b'a'), headers=headers)

    (_, sent, _), = server.posts
    assert 'X-Upload-Content-Length' not in sent
    assert sent['X-Custom'] == 'yes'
    assert headers == {'Content-Length': '99', 'X-Custom': 'yes'}
    assert server.data == b'0123456789a'


async def test_raises_non_retryable_error(server):
    server.failures = [403]

    with pytest.raises(ResponseError):
        await upload(server, agenerate(b'0123456789', b'a'))

    assert len(server.ranges) == 1


async def test_does_not_finish_upload_when_iterator_fails(server):
    async def fail():
        yield b'0123456789' * 2
        raise RuntimeError('source failed')

    with pytest.raises(RuntimeError, match='source failed'):
        await upload(server, fail())

    assert server.ranges == ['bytes 0-9/*']


@pytest.mark.parametrize('data', [1, [b'a'], {'a': b'b'}])
async def test_rejects_other_types(server, data):
    with pytest.raises(TypeError, match='unsupported upload type'):
        await upload(server, data)
