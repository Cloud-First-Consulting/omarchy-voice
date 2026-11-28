"""Wake-word stripping, including Superwhisper's punctuation.

Run: python3 -m unittest discover -s tests

The listener records a little of the wake word, and Superwhisper hands it
back with commas and periods: "Hey Marvin, volume up." and "Hey, Marvin.
Volume up." Those have to reach the phrase table as "volume up". A wake
word on its own still normalizes to nothing, which is the "say a command
after the wake word" notification.
"""

import os
import pathlib
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
COMMAND = ROOT / "bin" / "omarchy-voice-command"


def normalized(phrase):
    """Run the real `normalize` and `strip_wake_debris`, and nothing else."""
    text = COMMAND.read_text()
    head, _case, _rest = text.partition('\ncase "${1:-toggle}"')
    head = head.replace(
        'source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../lib/omarchy-voice-rundir.sh"',
        'source "%s"' % (ROOT / "lib" / "omarchy-voice-rundir.sh"),
    )
    head += '\nprintf "%s\\n" "$(strip_wake_debris "$(normalize "$1")")"\n'
    with tempfile.TemporaryDirectory() as tmp:
        script = pathlib.Path(tmp) / "command.sh"
        script.write_text(head)
        env = dict(os.environ)
        env["XDG_RUNTIME_DIR"] = tmp
        env["XDG_CONFIG_HOME"] = tmp
        env["HOME"] = tmp
        out = subprocess.run(
            ["bash", str(script), phrase],
            env=env, capture_output=True, text=True, check=False,
        )
    if out.returncode != 0:
        raise AssertionError(out.stderr or out.stdout)
    return out.stdout


class WakeWord(unittest.TestCase):
    def test_punctuated_wake_word_leaves_the_command(self):
        self.assertEqual(normalized("Hey Marvin, volume up."), "volume up\n")
        self.assertEqual(normalized("Hey, Marvin. Volume up."), "volume up\n")
        self.assertEqual(normalized("Hey, Marvin.\nVolume up."), "volume up\n")

    def test_the_wake_word_alone_is_not_a_command(self):
        # Empty is what the dispatcher announces as "say a command after the
        # wake word". Punctuation must not be what makes a real command empty.
        self.assertEqual(normalized("Hey Marvin."), "\n")
        self.assertEqual(normalized("Hey, Marvin."), "\n")

    def test_a_command_with_no_wake_word_is_unchanged(self):
        self.assertEqual(normalized("Volume down."), "volume down\n")
        self.assertEqual(normalized("can you open the browser"), "open browser\n")


if __name__ == "__main__":
    unittest.main()
