import unittest

import sample_duration


class PackageTest(unittest.TestCase):
    def test_package_imports_and_has_a_version(self):
        self.assertIsInstance(sample_duration.__version__, str)


if __name__ == "__main__":
    unittest.main()
