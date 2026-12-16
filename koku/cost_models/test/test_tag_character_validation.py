#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Character-set validation for cost-model tag keys and values.

Tag keys and values are constrained to a conservative character set at the API
boundary. These tests pin the serializer validation that rejects characters with
no legitimate use in a label key or value.
"""
from unittest import TestCase

from rest_framework import serializers

from cost_models.serializers import TagRateSerializer
from cost_models.serializers import TagRateValueSerializer
from cost_models.serializers import validate_tag_characters


def _valid_tag_value(tag_value="prod"):
    return {"tag_value": tag_value, "unit": "USD", "value": "0.10", "default": False}


class ValidateTagCharactersTest(TestCase):
    """Unit tests for the validate_tag_characters helper."""

    def test_accepts_benign_values(self):
        """Legitimate label keys/values pass unchanged."""
        for value in (
            "app",
            "app.kubernetes.io/name",
            "cost-center_42",
            "my value with spaces",
            "région",  # non-ASCII is allowed
            "a/b.c-d_e:f",
        ):
            with self.subTest(value=value):
                self.assertEqual(validate_tag_characters(value, "tag_key"), value)

    def test_none_is_passed_through(self):
        self.assertIsNone(validate_tag_characters(None, "tag_key"))

    def test_rejects_disallowed_characters(self):
        """Quote, double-quote, backslash, semicolon, backtick are rejected."""
        for value in ("a'b", 'a"b', "a\\b", "a;b", "a`b"):
            with self.subTest(value=value):
                with self.assertRaises(serializers.ValidationError):
                    validate_tag_characters(value, "tag_key")

    def test_rejects_control_characters(self):
        """NUL, newline, carriage return, tab, and DEL are rejected."""
        for value in ("a\x00b", "a\nb", "a\rb", "a\tb", "a\x7fb"):
            with self.subTest(value=repr(value)):
                with self.assertRaises(serializers.ValidationError):
                    validate_tag_characters(value, "tag_value")


class TagRateValueSerializerCharacterTest(TestCase):
    """The tag_value field restricts input to a safe character set."""

    def test_accepts_benign_tag_value(self):
        serializer = TagRateValueSerializer(data=_valid_tag_value("prod"))
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_rejects_quote_in_tag_value(self):
        serializer = TagRateValueSerializer(data=_valid_tag_value("prod' extra"))
        self.assertFalse(serializer.is_valid())
        self.assertIn("tag_value", serializer.errors)


class TagRateSerializerCharacterTest(TestCase):
    """The tag_key field restricts input to a safe character set."""

    def test_accepts_benign_tag_key(self):
        data = {"tag_key": "app.kubernetes.io/name", "tag_values": [_valid_tag_value()]}
        serializer = TagRateSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_rejects_quote_in_tag_key(self):
        data = {"tag_key": "pod_labels' extra", "tag_values": [_valid_tag_value()]}
        serializer = TagRateSerializer(data=data)
        self.assertFalse(serializer.is_valid())
        self.assertIn("tag_key", serializer.errors)

    def test_rejects_disallowed_tag_value_nested_in_tag_rate(self):
        """A disallowed tag_value nested under tag_values is rejected too."""
        data = {"tag_key": "app", "tag_values": [_valid_tag_value("v' extra")]}
        serializer = TagRateSerializer(data=data)
        self.assertFalse(serializer.is_valid())
