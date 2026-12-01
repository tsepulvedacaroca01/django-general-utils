import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest import mock
from uuid import UUID

import django
from django.conf import settings

if not settings.configured:
    import os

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

from django.core.management import call_command
from django.db import connection, models
from django.db.models import Model as DjangoModel
from django.test import override_settings

from django_general_utils.models import BaseV3
from django_general_utils.models import _field_tracker_patch as patch

_FIXED_UUID = UUID('01900000-0000-7000-8000-000000000001')
_SEEN_AT = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc)


class TrackerPerfParent(BaseV3):
    name = models.CharField(max_length=32, default='parent')

    class Meta(BaseV3.Meta):
        app_label = 'tests'
        db_table = 'test_tracker_perf_parent'


class TrackerPerfModel(BaseV3):
    name = models.CharField(max_length=32, null=True, blank=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    seen_at = models.DateTimeField(null=True, blank=True)
    token = models.UUIDField(null=True, blank=True)
    flag = models.BooleanField(default=False)
    payload = models.JSONField(default=dict)
    attachment = models.FileField(upload_to='perf', blank=True)
    parent = models.ForeignKey(TrackerPerfParent, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta(BaseV3.Meta):
        app_label = 'tests'
        db_table = 'test_tracker_perf_model'


def _norm(value):
    if hasattr(value, 'name') and hasattr(value, 'storage'):  # FieldFile
        return ('file', value.name)

    if isinstance(value, (datetime, Decimal, UUID)):
        return (type(value).__name__, str(value))

    return value


# `updated_at` is stamped with the wall clock on every `save()`, so two runs never agree on it.
_CLOCK_FIELDS = {'updated_at'}


def _observe(instance):
    """Everything an application can read from the tracker of ``instance``."""
    tracker = instance.tracker
    fields = sorted(f for f in tracker.fields if f not in _CLOCK_FIELDS)

    return {
        'fields': fields,
        'has_changed': {f: tracker.has_changed(f) for f in fields},
        'previous': {f: _norm(tracker.previous(f)) for f in fields},
        'saved_data': {k: _norm(v) for k, v in sorted(tracker.saved_data.items()) if k not in _CLOCK_FIELDS},
        'changed': sorted(f for f in tracker.changed() if f not in _CLOCK_FIELDS),
    }


class _TrackerPerfBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        call_command('migrate', 'contenttypes', verbosity=0)
        call_command('migrate', 'auth', verbosity=0)
        with connection.schema_editor() as schema_editor:
            schema_editor.create_model(TrackerPerfParent)
            schema_editor.create_model(TrackerPerfModel)

        cls.parent = TrackerPerfParent.objects.create(name='p')
        cls.row = TrackerPerfModel.objects.create(
            name='n', amount=Decimal('1.50'), seen_at=_SEEN_AT, token=_FIXED_UUID,
            flag=True, payload={'a': [1, 2], 'b': {'c': 'd'}}, parent=cls.parent,
        )

    @classmethod
    def tearDownClass(cls):
        with connection.schema_editor() as schema_editor:
            schema_editor.delete_model(TrackerPerfModel)
            schema_editor.delete_model(TrackerPerfParent)
        super().tearDownClass()

    def tearDown(self):
        patch._use_fast_tracker(True)


class FastTrackerEquivalenceTests(_TrackerPerfBase):
    """
    The optimizations of `_field_tracker_patch.py` must not change anything an application can
    observe. Each scenario runs once with them off (the behaviour of plain `model_utils`) and once
    on, against the same rows, and the observable tracker state must be identical.
    """

    def _scenario_new_instance(self):
        return TrackerPerfModel(uuid=_FIXED_UUID, name='x', amount=Decimal('2'), payload={'k': 1})

    def _scenario_loaded(self):
        return TrackerPerfModel.objects.get(pk=self.row.pk)

    def _scenario_loaded_in_place_json_mutation(self):
        instance = TrackerPerfModel.objects.get(pk=self.row.pk)
        instance.payload['a'].append(3)

        return instance

    def _scenario_loaded_assigned(self):
        instance = TrackerPerfModel.objects.get(pk=self.row.pk)
        instance.name = 'other'
        instance.amount = Decimal('9.99')
        instance.flag = False

        return instance

    def _scenario_assigned_same_value(self):
        instance = TrackerPerfModel.objects.get(pk=self.row.pk)
        instance.name = 'n'
        instance.payload = {'a': [1, 2], 'b': {'c': 'd'}}

        return instance

    def _scenario_only(self):
        return TrackerPerfModel.objects.only('name').get(pk=self.row.pk)

    def _scenario_only_then_read_deferred(self):
        instance = TrackerPerfModel.objects.only('name').get(pk=self.row.pk)
        instance.amount  # noqa: B018 — loads the deferred field through the wrapper

        return instance

    def _scenario_defer_then_assign_deferred(self):
        instance = TrackerPerfModel.objects.defer('payload', 'name').get(pk=self.row.pk)
        instance.payload = {'x': 2}
        instance.name = 'late'

        return instance

    def _scenario_saved_then_reset(self):
        instance = TrackerPerfModel.objects.get(pk=self.row.pk)
        instance.name = 'saved'
        instance.save(full_clean=False)

        return instance

    def _scenario_refresh_from_db_fields(self):
        instance = TrackerPerfModel.objects.get(pk=self.row.pk)
        instance.name = 'dirty'
        instance.refresh_from_db(fields=['name'])

        return instance

    def _scenario_foreign_key_attname(self):
        instance = TrackerPerfModel.objects.get(pk=self.row.pk)
        instance.parent_id = None

        return instance

    def _scenario_tracker_context_manager(self):
        instance = TrackerPerfModel.objects.get(pk=self.row.pk)
        with instance.tracker('name'):
            instance.name = 'inside'

        return instance

    def test_observable_tracker_state_is_identical_with_and_without_the_optimizations(self):
        scenarios = sorted(n for n in dir(self) if n.startswith('_scenario_'))

        self.assertGreaterEqual(len(scenarios), 10)

        for name in scenarios:
            with self.subTest(scenario=name):
                patch._use_fast_tracker(False)
                try:
                    original = _observe(getattr(self, name)())
                finally:
                    patch._use_fast_tracker(True)

                optimized = _observe(getattr(self, name)())

                self.assertEqual(original, optimized)

    def test_in_place_json_mutation_is_detected_and_does_not_alter_the_saved_value(self):
        instance = self._scenario_loaded_in_place_json_mutation()

        self.assertTrue(instance.tracker.has_changed('payload'))
        self.assertEqual(instance.tracker.previous('payload'), {'a': [1, 2], 'b': {'c': 'd'}})

    def test_assigning_a_deferred_field_still_fetches_its_previous_value(self):
        instance = TrackerPerfModel.objects.defer('name').get(pk=self.row.pk)
        instance.name = 'changed'

        self.assertEqual(instance.tracker.previous('name'), 'n')
        self.assertTrue(instance.tracker.has_changed('name'))

    def test_loaded_row_reports_no_changes(self):
        instance = self._scenario_loaded()

        self.assertEqual(instance.tracker.changed(), {})


class FastTrackerMechanismTests(_TrackerPerfBase):
    def test_reading_a_loaded_field_does_not_compute_the_deferred_fields(self):
        instance = TrackerPerfModel.objects.get(pk=self.row.pk)

        with mock.patch.object(DjangoModel, 'get_deferred_fields', autospec=True,
                               side_effect=DjangoModel.get_deferred_fields) as spy:
            instance.name  # noqa: B018
            instance.name = 'a'
            instance.amount  # noqa: B018

        self.assertEqual(spy.call_count, 0)

    def test_premise_original_wrapper_computes_the_deferred_fields_on_every_read(self):
        patch._use_fast_tracker(False)
        instance = TrackerPerfModel.objects.get(pk=self.row.pk)

        with mock.patch.object(DjangoModel, 'get_deferred_fields', autospec=True,
                               side_effect=DjangoModel.get_deferred_fields) as spy:
            instance.name  # noqa: B018

        self.assertGreaterEqual(spy.call_count, 1)

    def test_atomic_values_are_snapshotted_without_copying(self):
        for value in ('s', 1, 1.5, True, None, b'b', Decimal('1.10'), _FIXED_UUID, _SEEN_AT,
                      _SEEN_AT.date(), _SEEN_AT.time(), _SEEN_AT - _SEEN_AT):
            with self.subTest(value=repr(value)):
                self.assertIs(patch._snapshot_value_fast(value), value)

    def test_mutable_and_subclassed_values_are_still_deep_copied(self):
        class Text(str):
            pass

        for value in ([1, [2]], {'a': {'b': 1}}, {1, 2}, bytearray(b'x'), (1, [2]), Text('t')):
            with self.subTest(value=repr(value)):
                copied = patch._snapshot_value_fast(value)

                self.assertIsNot(copied, value)
                self.assertEqual(copied, value)
                self.assertIs(type(copied), type(value))

        nested = {'a': [1]}
        patch._snapshot_value_fast(nested)['a'].append(2)

        self.assertEqual(nested, {'a': [1]})

    def test_toggle_restores_the_original_model_utils_methods(self):
        if not patch._PATCH_DESCRIPTOR_WRAPPER:
            self.skipTest('this model_utils has no patchable DescriptorWrapper')

        wrapper = patch._DescriptorWrapper

        self.assertIs(wrapper.__get__, patch._fast_descriptor_get)
        self.assertIs(wrapper.__set__, patch._fast_descriptor_set)

        patch._use_fast_tracker(False)

        self.assertIs(wrapper.__get__, patch._original_descriptor_get)
        self.assertIs(wrapper.__set__, patch._original_descriptor_set)

    def test_the_switch_is_on_by_default_and_follows_the_setting(self):
        self.assertTrue(patch._fast_tracker_enabled())

        with override_settings(FAST_FIELD_TRACKER=False):
            self.assertFalse(patch._fast_tracker_enabled())

        with override_settings(FAST_FIELD_TRACKER=True):
            self.assertTrue(patch._fast_tracker_enabled())

    def test_an_unexpected_descriptor_wrapper_shape_is_left_alone(self):
        class Different:
            def __init__(self, field, other):
                pass

        with mock.patch.object(patch, '_DescriptorWrapper', Different):
            self.assertFalse(patch._descriptor_wrapper_is_patchable())

        with mock.patch.object(patch, '_DescriptorWrapper', None):
            self.assertFalse(patch._descriptor_wrapper_is_patchable())


if __name__ == '__main__':
    unittest.main()
