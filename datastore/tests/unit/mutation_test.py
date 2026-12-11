from datetime import datetime

from gcloud.aio.datastore import Key
from gcloud.aio.datastore import MutationResult
from gcloud.aio.datastore import PathElement
from gcloud.aio.datastore import Value


class TestMutationResult:
    @staticmethod
    def test_from_repr_without_transform_results():
        key = Key('my-project', [PathElement('my-kind', name='my-name')])
        data = {
            'key': key.to_repr(),
            'version': '1234',
            'conflictDetected': True,
        }

        result = MutationResult.from_repr(data)

        assert result.key == key
        assert result.version == '1234'
        assert result.conflict_detected is True
        assert result.transform_results == []

    @staticmethod
    def test_from_repr_with_transform_results():
        """transformResults keep the order of the mutation's transforms."""
        # The API sends integers as strings and doesn't send
        # excludeFromIndexes for transform results.
        data = {
            'version': '1234',
            'transformResults': [
                {'integerValue': '6'},
                {'doubleValue': 1.5},
                {'timestampValue': '2026-12-11T10:20:30.123456Z'},
            ],
        }

        result = MutationResult.from_repr(data)

        assert result.key is None
        assert result.version == '1234'
        assert result.conflict_detected is False
        assert result.transform_results == [
            Value(6),
            Value(1.5),
            Value(datetime(2026, 12, 11, 10, 20, 30, 123456)),
        ]

    @staticmethod
    def test_to_repr_without_transform_results():
        """transformResults is left out, same as the API does."""
        result = MutationResult(None, '1234', False)

        assert result.to_repr() == {
            'version': '1234',
            'conflictDetected': False,
        }

    @staticmethod
    def test_to_repr_with_transform_results():
        result = MutationResult(
            None, '1234', False,
            transform_results=[Value(6), Value(1.5)],
        )

        assert result.to_repr() == {
            'version': '1234',
            'conflictDetected': False,
            'transformResults': [
                {'excludeFromIndexes': False, 'integerValue': 6},
                {'excludeFromIndexes': False, 'doubleValue': 1.5},
            ],
        }

    @staticmethod
    def test_from_repr_to_repr_round_trip():
        key = Key('my-project', [PathElement('my-kind', id_=42)])
        original = MutationResult(
            key, '1234', False,
            transform_results=[Value(6), Value('foo')],
        )

        result = MutationResult.from_repr(original.to_repr())

        assert result == original
        assert result.conflict_detected == original.conflict_detected
        assert result.transform_results == original.transform_results
