import copy
from functools import lru_cache

from django.utils.functional import cached_property
from django_restql import mixins
from django_restql.fields import DynamicSerializerMethodField
from django_restql.parser import Query, QueryParser
from rest_framework import serializers
from rest_framework.relations import ManyRelatedField
from rest_framework.serializers import ValidationError

_orig_query_parser_parse = QueryParser.parse


@lru_cache(maxsize=256)
def _cached_restql_parse(query_str: str) -> Query:
    return _orig_query_parser_parse(QueryParser(), query_str)


def _fast_query_parser_parse(self, query: str) -> Query:
    if query == '{*}':
        return Query(
            field_name=None,
            included_fields=['*'],
            excluded_fields=[],
            aliases={},
            arguments={},
        )

    if isinstance(query, str) and len(query) <= 4096:
        return copy.deepcopy(_cached_restql_parse(query))

    return _orig_query_parser_parse(self, query)


QueryParser.parse = _fast_query_parser_parse


class DynamicFieldsMixin(mixins.DynamicFieldsMixin):
    @cached_property
    def ref_name(self):
        return '%s-%s' % (
            self.__class__.__name__,
            '-'.join(self.allowed_fields.keys())
        )

    @staticmethod
    def is_nested_field(field_name, field, raise_exception=False):
        from ..drf.fields import LazyRefSerializerField, NestedPrimaryKeyRelatedField

        nested_classes = (
            serializers.Serializer, serializers.ListSerializer,
            DynamicSerializerMethodField, NestedPrimaryKeyRelatedField,
            LazyRefSerializerField, ManyRelatedField
        )

        if isinstance(field, nested_classes):
            return True
        else:
            if raise_exception:
                msg = "`%s` is not a nested field" % field_name
                raise ValidationError(msg, code="invalid")
            return False
