import io
import json
import os
import random
import string
import uuid

import pytest
from gcloud.aio.auth import BUILD_GCLOUD_REST  # pylint: disable=no-name-in-module
from gcloud.aio.storage import Storage

# Selectively load libraries based on the package
if BUILD_GCLOUD_REST:
    from requests import Session
else:
    from aiohttp import ClientSession as Session

# TODO: use hypothesis
RANDOM_BINARY = os.urandom(2045)

rand_str_list = [random.choice(string.ascii_letters) for r in range(0, 1054)]
RANDOM_STRING = ''.join(rand_str_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'uploaded_data,expected_data,file_extension', [
        ('test', b'test', 'txt'),
        (
            json.dumps({'data': 1}), json.dumps(
                {'data': 1},
            ).encode('utf-8'), 'json',
        ),
        (json.dumps([1, 2, 3]), json.dumps([1, 2, 3]).encode('utf-8'), 'json'),
        (b'test', b'test', 'bin'),
        (io.BytesIO(RANDOM_BINARY), RANDOM_BINARY, 'bin'),
        (io.StringIO(RANDOM_STRING), RANDOM_STRING.encode('utf-8'), 'txt'),
    ],
)
async def test_upload_resumable(
    bucket_name, creds, uploaded_data,
    expected_data, file_extension,
):
    object_name = f'{uuid.uuid4().hex}/{uuid.uuid4().hex}.{file_extension}'

    async with Session() as session:
        storage = Storage(service_file=creds, session=session)
        res = await storage.upload(
            bucket_name,
            object_name,
            uploaded_data,
            force_resumable_upload=True,
            metadata={
                'Content-Disposition': 'inline',
                'metadata': {'a': 1, 'b': 2},
            },
        )

        downloaded_data = await storage.download(bucket_name, res['name'])
        assert expected_data == downloaded_data

        downloaded_metadata = await storage.download_metadata(
            bucket_name,
            res['name'],
        )
        assert downloaded_metadata.pop('contentDisposition') == 'inline'
        assert downloaded_metadata['metadata']['a'] == '1'
        assert downloaded_metadata['metadata']['b'] == '2'

        await storage.delete(bucket_name, res['name'])


@pytest.mark.asyncio
@pytest.mark.parametrize('size', [0, 2045, 20 * 1024 * 1024])
async def test_upload_iterator(bucket_name, creds, size):
    object_name = f'{uuid.uuid4().hex}/{uuid.uuid4().hex}.bin'
    expected_data = os.urandom(size)

    async def produce():
        for i in range(0, size, 100_000):
            yield expected_data[i:i + 100_000]

    async with Session() as session:
        storage = Storage(service_file=creds, session=session)
        res = await storage.upload(
            bucket_name, object_name, produce(),
            metadata={'metadata': {'a': 1}},
        )
        assert int(res['size']) == size

        downloaded_data = await storage.download(bucket_name, res['name'])
        assert expected_data == downloaded_data

        downloaded_metadata = await storage.download_metadata(
            bucket_name, res['name'],
        )
        assert downloaded_metadata['metadata']['a'] == '1'

        await storage.delete(bucket_name, res['name'])
