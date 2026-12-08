"""Execute the reader's actual positioning functions in Node with a synthetic scroller."""
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ReaderScrollTest(unittest.TestCase):
    def test_live_bottom_and_saved_reading_position(self):
        source = (ROOT / "static/js/reader.js").read_text()

        def function(name):
            start = source.index(f"  function {name}(")
            end = source.index("\n  }", start) + len("\n  }")
            return source[start:end]

        script = """
const assert = require('node:assert/strict');
let liveAutoScrolling = true, programmaticScroll = false, scrollSequence = 0;
let previousScrollTop = 0, saveTimer = null, currentReference = 'synthetic';
let pendingReference = '', stored = 0.05;
const callbacks = [];
const requestAnimationFrame = callback => callbacks.push(callback);
const readerMain = {scrollTop: 0, scrollHeight: 10000, clientHeight: 1000};
const pawreadLog = () => {};
const paintReadingProgress = () => {};
const getProgress = () => stored;
const localStorage = {setItem: (key, value) => { stored = Number(value); }};
const api = () => Promise.resolve();
"""
        script += "\n".join(function(name) for name in (
            "computeProgress", "positionReader", "scrollToBottomIfLive",
            "restoreProgress", "saveProgress"))
        script += """
scrollToBottomIfLive();
assert.equal(readerMain.scrollTop, 10000); // Browser clamps this to its maximum.
assert.equal(liveAutoScrolling, true);
saveProgress('programmatic');
assert.equal(stored, 0.05);
liveAutoScrolling = false;
restoreProgress();
assert.equal(readerMain.scrollTop, 450);
saveProgress('programmatic');
assert.equal(stored, 0.05);
while (callbacks.length) callbacks.shift()();
readerMain.scrollTop = 900;
saveProgress('user_scroll');
assert.equal(stored, 0.1);
"""
        result = subprocess.run(["node", "-e", script], text=True,
                                capture_output=True, cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
