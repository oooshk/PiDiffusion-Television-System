"""The channel window (Station > Channels > Name & number) changes only that."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / 'static/script.js').read_text()
WINDOW = JS[JS.index('function editChannelModal('):JS.index("document.addEventListener('DOMContentLoaded'")]


class ChannelWindow(unittest.TestCase):

    def test_saving_a_name_leaves_the_folders_alone(self):
        saved = re.search(r"api\(`/api/channels/\$\{c\.number\}`, 'POST', \{(.*?)\}\);", WINDOW, re.S).group(1)
        self.assertEqual(re.findall(r'(\w+):', saved), ['name', 'number'])

    def test_own_or_shared_buttons_can_be_seen(self):
        # styles.css hides every [data-act] until the rules window shows it.
        self.assertNotIn('data-act', WINDOW)
        self.assertIn('data-do=', WINDOW)


if __name__ == '__main__':
    unittest.main()
