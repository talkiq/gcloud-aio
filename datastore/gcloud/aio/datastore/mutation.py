from typing import Any
from typing import Self

from .key import Key
from .value import Value


# https://cloud.google.com/datastore/docs/reference/data/rest/v1/projects/commit#Mutation
class Mutation:
    # TODO: Use this Mutation class instead of datastore.make_mutation
    pass


# https://cloud.google.com/datastore/docs/reference/data/rest/v1/projects/commit#MutationResult
class MutationResult:
    key_kind = Key
    value_kind = Value

    def __init__(
        self, key: Key | None, version: str,
        conflict_detected: bool,
        transform_results: list[Value] | None = None,
    ) -> None:
        self.key = key
        self.version = version
        self.conflict_detected = conflict_detected
        # The value of each property after its transform, in the same order
        # as the propertyTransforms of the mutation.
        self.transform_results = transform_results or []

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, MutationResult):
            return False

        return bool(self.key == other.key and self.version == other.version)

    def __repr__(self) -> str:
        return str(self.to_repr())

    @classmethod
    def from_repr(cls, data: dict[str, Any]) -> Self:
        if 'key' in data:
            key: Key | None = cls.key_kind.from_repr(data['key'])
        else:
            key = None
        version: str = data['version']
        conflict_detected: bool = data.get('conflictDetected', False)
        transform_results = [
            cls.value_kind.from_repr(v)
            for v in data.get('transformResults', [])
        ]
        return cls(key, version, conflict_detected, transform_results)

    def to_repr(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            'version': self.version,
            'conflictDetected': self.conflict_detected,
        }
        if self.key:
            data['key'] = self.key.to_repr()
        # NOTE: only written when present, same as the API response, so the
        # output for mutations without transforms stays the same as before.
        if self.transform_results:
            data['transformResults'] = [
                v.to_repr() for v in self.transform_results
            ]
        return data
