import tempfile
import unittest
from pathlib import Path

from monitor import parse_args


class CLITests(unittest.TestCase):
    def test_defaults_are_not_polling(self):
        args = parse_args([])
        self.assertFalse(args.poll)
        self.assertFalse(args.login)
        self.assertEqual(args.account, 'example_account')
        self.assertEqual(args.interval, 120)
        self.assertIsNone(args.interval_override)
        self.assertEqual(parse_args(['--interval', '300']).interval_override, 300)

    def test_refuses_unmarked_browser_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'Cookies').write_text('do not read')
            with self.assertRaises(SystemExit) as error:
                parse_args(['--profile', folder])
            self.assertEqual(error.exception.code, 2)

    def test_polling_and_once_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit):
            parse_args(['--once', '--poll'])

    def test_rejects_excessive_scrolling_and_low_interval(self):
        for argv in [['--max-scrolls', '21'], ['--interval', '1'], ['--login', '--headless'], ['--login', '--minimized'], ['--headless', '--minimized'], ['--background', '--minimized'], ['--background', '--headless'], ['--login', '--background'], ['--background', '--channel', 'chrome']]:
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                parse_args(argv)


if __name__ == '__main__':
    unittest.main()
