"""The scripts that let the panel reboot, add drives and switch the output (1 January 2027)."""
import re
import unittest
from pathlib import Path

DOCS = Path(__file__).resolve().parent.parent / "docs"


class Permissions(unittest.TestCase):
    def test_only_their_own_rule_is_checked_and_nothing_is_left_if_it_is_wrong(self):
        """Another file in /etc/sudoers.d with the wrong mode made these give up, on a blank machine, and the script
        each leaves in /usr/local/bin then made install.sh say all was well."""
        for name in ("system-actions-setup.sh", "system-actions-setup-nas-generic.sh", "video-output-setup.sh"):
            s = (DOCS / name).read_text()
            code = "\n".join(x for x in s.splitlines() if not x.lstrip().startswith("#"))
            self.assertEqual(re.findall(r"visudo (\S+ [^\s;]+)", code), ['-cf "$SUDOERS_FILE"'], name)
            self.assertRegex(code, r'rm -f "\$SUDOERS_FILE" (/usr/local/bin/|"\$HELPER")', name)


if __name__ == "__main__":
    unittest.main()
