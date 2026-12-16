from typing import Any
from typing import Self

from .array import Array
from .constants import MoreResultsType
from .constants import ResultType
from .entity import EntityResult
from .filter import Filter
from .projection import Projection
from .property_order import PropertyOrder
from .query_explain import ExecutionStats
from .query_explain import ExplainMetrics
from .query_explain import PlanSummary
from .value import Value


class BaseQuery:
    json_key: str
    value_kind = Value

    def __repr__(self) -> str:
        return str(self.to_repr())

    @classmethod
    def from_repr(cls, data: dict[str, Any]) -> Self:
        raise NotImplementedError

    def to_repr(self) -> dict[str, Any]:
        raise NotImplementedError


# https://cloud.google.com/datastore/docs/reference/data/rest/v1/projects/runQuery#Query
class Query(BaseQuery):
    # pylint: disable=too-many-instance-attributes
    json_key = 'query'

    def __init__(
        self, kind: str = '', query_filter: Filter | None = None,
        order: list[PropertyOrder] | None = None,
        start_cursor: str = '', end_cursor: str = '',
        offset: int | None = None, limit: int | None = None,
        projection: list[Projection] | None = None,
        distinct_on: list[str] | None = None,
    ) -> None:
        self.kind = kind
        self.query_filter = query_filter
        self.orders = order or []
        self.start_cursor = start_cursor
        self.end_cursor = end_cursor
        self.offset = offset
        self.limit = limit
        self.projection = projection or []
        self.distinct_on = distinct_on or []

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, Query):
            return False

        return bool(
            self.kind == other.kind
            and self.query_filter == other.query_filter,
        )

    @classmethod
    def from_repr(cls, data: dict[str, Any]) -> Self:
        kind = data['kind'] or ''  # Kind is required
        if not isinstance(kind, str):
            # If 'kind' is not a str, then the only other acceptable format
            # is the list of a single dict [{'name' : kind}] (see to_repr)
            kind = kind[0].get('name') or ''
        orders = [PropertyOrder.from_repr(o) for o in data.get('order', [])]
        start_cursor = data.get('startCursor') or ''
        end_cursor = data.get('endCursor') or ''
        offset = int(data['offset']) if 'offset' in data else None
        limit = int(data['limit']) if 'limit' in data else None
        projection = [
            Projection.from_repr(p)
            for p in data.get('projection', [])
        ]
        distinct_on = [d['name'] for d in data.get('distinct_on', [])]

        filter_ = data.get('filter')
        query_filter = Filter.from_repr(filter_) if filter_ else None

        return cls(
            kind=kind, query_filter=query_filter, order=orders,
            start_cursor=start_cursor, end_cursor=end_cursor,
            offset=offset, limit=limit,
            projection=projection, distinct_on=distinct_on,
        )

    def to_repr(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            'kind': [{'name': self.kind}] if self.kind else [],
        }
        if self.query_filter:
            data['filter'] = self.query_filter.to_repr()
        if self.orders:
            data['order'] = [o.to_repr() for o in self.orders]
        if self.start_cursor:
            data['startCursor'] = self.start_cursor
        if self.end_cursor:
            data['endCursor'] = self.end_cursor
        if self.offset is not None:
            data['offset'] = self.offset
        if self.limit is not None:
            data['limit'] = self.limit
        if self.projection:
            data['projection'] = [p.to_repr() for p in self.projection]
        if self.distinct_on:
            data['distinctOn'] = [{'name': d} for d in self.distinct_on]
        return data


# https://cloud.google.com/datastore/docs/reference/data/rest/v1/projects/runQuery#gqlquery
class GQLQuery(BaseQuery):
    json_key = 'gqlQuery'

    def __init__(
        self, query_string: str, allow_literals: bool = True,
        named_bindings: dict[str, Any] | None = None,
        positional_bindings: list[Any] | None = None,
    ) -> None:
        self.query_string = query_string
        self.allow_literals = allow_literals
        self.named_bindings = named_bindings or {}
        self.positional_bindings = positional_bindings or []

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, GQLQuery):
            return False

        return bool(
            self.query_string == other.query_string
            and self.allow_literals == other.allow_literals
            and self.named_bindings == other.named_bindings
            and self.positional_bindings == other.positional_bindings,
        )

    @classmethod
    def from_repr(cls, data: dict[str, Any]) -> Self:
        allow_literals = data['allowLiterals']
        query_string = data['queryString']
        named_bindings = {
            k: cls._param_from_repr(v)
            for k, v in data.get('namedBindings', {}).items()
        }
        positional_bindings = [
            cls._param_from_repr(v)
            for v in data.get('positionalBindings', [])
        ]
        return cls(
            query_string, allow_literals=allow_literals,
            named_bindings=named_bindings,
            positional_bindings=positional_bindings,
        )

    @classmethod
    def _param_from_repr(cls, param_repr: dict[str, Any]) -> Any:
        if 'cursor' in param_repr:
            return GQLCursor(param_repr['cursor'])

        return cls.value_kind.from_repr(param_repr['value']).value

    def to_repr(self) -> dict[str, Any]:
        return {
            'allowLiterals': self.allow_literals,
            'queryString': self.query_string,
            'namedBindings': {
                k: self._param_to_repr(v)
                for k, v in self.named_bindings.items()
            },
            'positionalBindings': [
                self._param_to_repr(v)
                for v in self.positional_bindings
            ],
        }

    def _param_to_repr(self, param: Any) -> dict[str, Any]:
        if isinstance(param, GQLCursor):
            return {'cursor': param.value}

        if isinstance(param, list):
            # As in PropertyFilter, allow folks to pass in a list directly (eg.
            # for the IN and NOT IN operators) instead of as an Array.
            param = Array([
                x if isinstance(x, Value) else self.value_kind(x)
                for x in param
            ])

        return {'value': self.value_kind(param).to_repr()}


class GQLCursor:

    def __init__(self, value: str):
        self.value = value

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, GQLCursor) and self.value == other.value


class QueryResultBatch:
    # pylint: disable=too-many-instance-attributes
    entity_result_kind = EntityResult

    def __init__(
        self, end_cursor: str,
        entity_result_type: ResultType = ResultType.UNSPECIFIED,
        entity_results: list[EntityResult] | None = None,
        more_results: MoreResultsType = MoreResultsType.UNSPECIFIED,
        skipped_cursor: str = '', skipped_results: int = 0,
        snapshot_version: str = '',
        read_time: str | None = None,
    ) -> None:
        self.end_cursor = end_cursor

        self.entity_result_type = entity_result_type
        self.entity_results = entity_results or []
        self.more_results = more_results
        self.skipped_cursor = skipped_cursor
        self.skipped_results = skipped_results
        self.snapshot_version = snapshot_version
        self.read_time = read_time

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, QueryResultBatch):
            return False

        return bool(
            self.end_cursor == other.end_cursor
            and self.entity_result_type == other.entity_result_type
            and self.entity_results == other.entity_results
            and self.more_results == other.more_results
            and self.skipped_cursor == other.skipped_cursor
            and self.skipped_results == other.skipped_results
            and self.snapshot_version == other.snapshot_version
            and self.read_time == other.read_time,
        )

    def __repr__(self) -> str:
        return str(self.to_repr())

    @classmethod
    def from_repr(cls, data: dict[str, Any]) -> Self:
        end_cursor = data.get('endCursor', '')
        entity_result_type = ResultType(data['entityResultType'])
        entity_results = [
            cls.entity_result_kind.from_repr(er)
            for er in data.get('entityResults', [])
        ]
        more_results = MoreResultsType(data['moreResults'])
        skipped_cursor = data.get('skippedCursor', '')
        skipped_results = data.get('skippedResults', 0)
        snapshot_version = data.get('snapshotVersion', '')
        read_time = data.get('readTime')

        return cls(
            end_cursor, entity_result_type=entity_result_type,
            entity_results=entity_results, more_results=more_results,
            skipped_cursor=skipped_cursor,
            skipped_results=skipped_results,
            snapshot_version=snapshot_version,
            read_time=read_time,
        )

    def to_repr(self) -> dict[str, Any]:
        data = {
            'endCursor': self.end_cursor,
            'entityResults': [er.to_repr() for er in self.entity_results],
            'entityResultType': self.entity_result_type.value,
            'moreResults': self.more_results.value,
            'skippedResults': self.skipped_results,
        }
        if self.skipped_cursor:
            data['skippedCursor'] = self.skipped_cursor
        if self.snapshot_version:
            data['snapshotVersion'] = self.snapshot_version
        if self.read_time:
            data['readTime'] = self.read_time
        return data


class QueryResult:
    """
    Container class for results returned by a query operation (with or without
    explain metrics).
    """
    query_result_batch_kind = QueryResultBatch

    def __init__(
            self, result_batch: QueryResultBatch | None = None,
            explain_metrics: ExplainMetrics | None = None,
            transaction: str | None = None,
    ):
        self.result_batch = result_batch
        self.explain_metrics = explain_metrics
        self.transaction = transaction

    def __repr__(self) -> str:
        return str(self.to_repr())

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, QueryResult):
            return False
        return (self.result_batch == other.result_batch
                and self.explain_metrics == other.explain_metrics
                and self.transaction == other.transaction)

    @classmethod
    def from_repr(cls, data: dict[str, Any]) -> Self:
        result_batch = None
        explain_metrics = None
        transaction = None

        if 'batch' in data:
            result_batch = cls.query_result_batch_kind.from_repr(data['batch'])
        if 'explainMetrics' in data:
            explain_metrics = ExplainMetrics.from_repr(data['explainMetrics'])
        if 'transaction' in data:
            transaction = data['transaction']

        return cls(result_batch=result_batch,
                   explain_metrics=explain_metrics, transaction=transaction)

    def to_repr(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        if self.result_batch:
            result['batch'] = self.result_batch.to_repr()
        if self.explain_metrics:
            result['explainMetrics'] = self.explain_metrics.to_repr()
        if self.transaction:
            result['transaction'] = self.transaction
        return result

    def get_explain_metrics(self) -> ExplainMetrics | None:
        return self.explain_metrics

    def get_plan_summary(self) -> PlanSummary | None:
        if self.explain_metrics is not None:
            return self.explain_metrics.plan_summary
        return None

    def get_execution_stats(self) -> ExecutionStats | None:
        if self.explain_metrics is not None:
            return self.explain_metrics.execution_stats
        return None
