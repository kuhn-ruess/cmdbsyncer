"""
Stand-ins shared by plugin tests
"""


class FakeProgress:  # pylint: disable=unused-argument
    """Stand-in for a rich progress bar, its console is stubbed in tests."""

    def __call__(self, *args, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def add_task(self, *args, **kwargs):
        """The bar has exactly one task"""
        return 1

    def advance(self, *args, **kwargs):
        """Nothing to draw"""

    def update(self, *args, **kwargs):
        """Nothing to draw"""

    def get_default_columns(self, *args, **kwargs):
        """No columns to draw"""
        return ()
