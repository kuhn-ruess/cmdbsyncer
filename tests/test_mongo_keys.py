"""
Unit tests for the centralized MongoDB key validator used by the Host
model, API handlers, and plugins.
"""
# pylint: disable=missing-function-docstring,missing-class-docstring
import importlib.util
import os
import sys
import unittest


def _load_mongo_keys():
    # tests/__init__.py stubs `application.helpers` as an empty package, so
    # the real module has to be loaded explicitly.
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(repo_root, 'application', 'helpers', 'mongo_keys.py')
    spec = importlib.util.spec_from_file_location(
        'application.helpers.mongo_keys', path,
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules['application.helpers.mongo_keys'] = module
    spec.loader.exec_module(module)
    return module


_MK = _load_mongo_keys()
validate_mongo_key = _MK.validate_mongo_key
validate_mongo_keys = _MK.validate_mongo_keys


class ValidateMongoKeyTest(unittest.TestCase):

    def test_rejects_empty_string(self):
        with self.assertRaises(ValueError):
            validate_mongo_key('', 'inventory')

    def test_rejects_whitespace_only(self):
        for blank in ('   ', '\t', '\n', ' \t\n '):
            with self.assertRaises(ValueError):
                validate_mongo_key(blank, 'inventory')

    def test_rejects_dollar_prefix(self):
        with self.assertRaises(ValueError):
            validate_mongo_key('$set', 'inventory')


class ValidateMongoKeysTest(unittest.TestCase):

    def test_first_bad_key_raises(self):
        with self.assertRaises(ValueError):
            validate_mongo_keys({'ok': 1, '$bad': 2}, 'label')


if __name__ == '__main__':
    unittest.main()
