import os
import unittest
from unittest import mock

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        BASE_DIR=os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'django_general_utils')),
        DEBUG=True,
        SECRET_KEY='test-secret-key',
        DATABASES={
            'default': {
                'ENGINE': 'django.db.backends.sqlite3',
                'NAME': ':memory:',
            }
        },
        INSTALLED_APPS=(
            'django.contrib.auth',
            'django.contrib.contenttypes',
        ),
        TIME_ZONE='UTC',
        USE_TZ=True,
        DEFAULT_AUTO_FIELD='django.db.models.AutoField',
    )
    django.setup()

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, connection, models
from django.http import QueryDict
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django_restql.parser import QueryParser
from model_utils.tracker import FieldInstanceTracker
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from django_general_utils.models import BaseV3, _field_tracker_patch
from django_general_utils.utils.drf.fields import LazyRefSerializerField, NestedPrimaryKeyRelatedField
from django_general_utils.utils.drf.filters import BackendFilter, PostgresSearchFilter
from django_general_utils.utils.rest_ql import DynamicFieldsMixin


class PerfItemModel(BaseV3):
    code = models.CharField(max_length=32, unique=True)
    note = models.CharField(max_length=64, null=True, blank=True)

    class Meta(BaseV3.Meta):
        app_label = 'tests'
        db_table = 'test_perf_item_model'


class _SampleItemSerializer(DynamicFieldsMixin, serializers.ModelSerializer):
    class Meta:
        model = PerfItemModel
        fields = ('uuid', 'code', 'note')


class _DummyView:
    filter_fields = ['code', 'note']
    filter_exclude_fields = []
    serializer_filter_fields = None
    search_param = 'search'


class GeneralUtilsPerfTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        call_command('migrate', 'contenttypes', verbosity=0)
        call_command('migrate', 'auth', verbosity=0)

        with connection.schema_editor() as schema_editor:
            schema_editor.create_model(PerfItemModel)

    @classmethod
    def tearDownClass(cls):
        with connection.schema_editor() as schema_editor:
            schema_editor.delete_model(PerfItemModel)

        super().tearDownClass()

    def setUp(self):
        PerfItemModel.objects.all().delete()
        _field_tracker_patch._use_fast_tracker(True)

    def tearDown(self):
        _field_tracker_patch._use_fast_tracker(True)

    def test_fast_tracker_set_saved_fields_skips_current_when_loaded(self):
        row = PerfItemModel.objects.create(code='A1', note='hello')

        with mock.patch.object(
            FieldInstanceTracker,
            'current',
            side_effect=AssertionError('current() should not run on fast path'),
        ):
            loaded = PerfItemModel.objects.get(pk=row.pk)

        self.assertEqual(loaded.tracker.saved_data['code'], 'A1')
        self.assertEqual(loaded.tracker.saved_data['note'], 'hello')
        self.assertFalse(loaded.tracker.has_changed('code'))

    def test_fast_tracker_set_saved_fields_respects_defer(self):
        row = PerfItemModel.objects.create(code='A2', note='secret')
        deferred = PerfItemModel.objects.defer('note').get(pk=row.pk)

        self.assertIn('code', deferred.tracker.saved_data)
        self.assertNotIn('note', deferred.tracker.saved_data)

    def test_query_parser_cache_isolates_mutations_and_handles_all_fields(self):
        parser = QueryParser()
        first = parser.parse('{*}')
        first.included_fields.append('extra')
        second = parser.parse('{*}')

        self.assertEqual(second.included_fields, ['*'])

        q1 = parser.parse('{uuid,code}')
        q1.excluded_fields.append('note')
        q2 = parser.parse('{uuid,code}')

        self.assertEqual(q2.excluded_fields, [])

    def test_lazy_fields_build_all_fields_query_without_query_parser_parse(self):
        lazy = LazyRefSerializerField(serializer_class=_SampleItemSerializer)
        nested = NestedPrimaryKeyRelatedField(
            serializer_class=_SampleItemSerializer,
            queryset=PerfItemModel.objects.all(),
        )

        with mock.patch.object(QueryParser, 'parse', side_effect=AssertionError('should not invoke parser')):
            ser_lazy = lazy.get_serializer()
            ser_nested = nested.get_serializer()

        self.assertEqual(set(ser_lazy.fields.keys()), {'uuid', 'code', 'note'})
        self.assertEqual(set(ser_nested.fields.keys()), {'uuid', 'code', 'note'})

    def test_filters_skip_nested_parser_when_flat_or_empty(self):
        factory = APIRequestFactory()
        backend = BackendFilter()
        search = PostgresSearchFilter()
        view = _DummyView()

        flat_req = Request(factory.get('/?code=A1&search=foo&page_size=25'))
        empty_req = Request(factory.get('/'))

        with (
            mock.patch('django_general_utils.utils.drf.filters.backend_filter.NestedParser') as mock_bf_parser,
            mock.patch('django_general_utils.utils.drf.filters.postgres_search.NestedParser') as mock_ps_parser,
        ):
            self.assertEqual(backend.get_query_params(flat_req), {'code': 'A1', 'search': 'foo', 'page_size': '25'})
            self.assertEqual(backend.get_query_params(empty_req), {})
            self.assertEqual(search.get_search_terms(flat_req, view), 'foo')
            self.assertIsNone(search.get_search_terms(empty_req, view))

        mock_bf_parser.assert_not_called()
        mock_ps_parser.assert_not_called()

    def test_filters_still_use_nested_parser_when_bracket_key_present(self):
        factory = APIRequestFactory()
        backend = BackendFilter()
        req = Request(factory.get('/?items[0]=a'))
        parsed = backend.get_query_params(req)

        self.assertEqual(parsed, {'items': ['a']})

    def test_set_created_by_with_created_by_id_avoids_user_select(self):
        user_model = get_user_model()
        user = user_model.objects.create(username='creator_perf')
        item = PerfItemModel(code='C1', created_by_id=user.pk)

        with CaptureQueriesContext(connection) as ctx:
            item.set_created_by()

        self.assertEqual(len(ctx), 0)
        self.assertEqual(item.created_by_id, user.pk)

    def test_base_v3_skips_pk_unique_check_on_insert_while_preserving_other_uniques(self):
        first = PerfItemModel.objects.create(code='U1')

        # Insert skips the redundant SELECT 1 ... WHERE uuid = <uuid7> unique check.
        # Non-PK unique checks still validate as ValidationError.
        dup_code = PerfItemModel(code='U1')
        with self.assertRaises(django.core.exceptions.ValidationError):
            dup_code.full_clean()

        new_item = PerfItemModel(code='U2')
        checks, _ = new_item._get_unique_checks()
        self.assertNotIn((PerfItemModel, ('uuid',)), checks)
        self.assertIn((PerfItemModel, ('code',)), checks)

        with override_settings(SKIP_UUID_PK_UNIQUE_CHECK_ON_INSERT=False):
            checks_with_pk, _ = new_item._get_unique_checks()
            self.assertIn((PerfItemModel, ('uuid',)), checks_with_pk)

        # DB primary-key constraint still rejects an explicit duplicate UUID.
        dup_pk = PerfItemModel(uuid=first.uuid, code='U3')
        with self.assertRaises(IntegrityError):
            dup_pk.save()

    def test_querydict_type_sanitized_in_flat_filter(self):
        self.assertIsInstance(QueryDict('a=1').dict(), dict)


if __name__ == '__main__':
    unittest.main()
