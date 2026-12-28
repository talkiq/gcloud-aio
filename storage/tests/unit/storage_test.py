import pytest
from gcloud.aio.storage import Storage
from gcloud.aio.storage import storage  # pylint: disable=unused-import


def test_importable():
    assert True


@pytest.mark.parametrize(
    ('key', 'expected'), [
        ('Content-Disposition', 'contentDisposition'),
        ('cache-control', 'cacheControl'),
        ('cacheControl', 'cacheControl'),
        ('contentType', 'contentType'),
        ('metadata', 'metadata'),
        ('Metadata', 'metadata'),
        ('CRC32C', 'crc32c'),
        ('ETAG', 'etag'),
    ],
)
def test_format_metadata_key(key, expected):
    # pylint: disable=protected-access
    assert Storage._format_metadata_key(key) == expected
