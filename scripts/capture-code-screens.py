#!/usr/bin/env python3
"""Capture the desktop and terminal views of one local invoice-rounding session.

Run on Linux under Xvfb. See the website README for dependencies and the command.
Only the model replies are scripted. Code reads the files, applies the edit after
approval, and runs the test. Both interfaces open the same isolated state.
"""

import errno
import fcntl
import html
import os
from pathlib import Path
import pty
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time

import pyte
from playwright.sync_api import sync_playwright

COLS, ROWS = 128, 38
SESSION = "invoice-rounding"
QUESTION = "Why does a $1.005 invoice round down to $1.00?"
FOLLOW_UP = "Apply the fix and run the regression test."
ANSWER = (
    "The test expects **$1.01**. The float for `1.005` sits just below the half-cent "
    "boundary, so `round(amount, 2)` rounds down.\n\n"
    "Convert the amount to a decimal first, then round half up."
)
RESULT = "The regression test passes. A $1.005 invoice now rounds to $1.01."
TEST_COMMAND = "python3 -B -m unittest discover -v"
OLD = "return round(amount, 2)"
NEW = 'return float(Decimal(str(amount)).quantize(Decimal("0.01"), ROUND_HALF_UP))'


def make_project(root):
    project = root / "invoices"
    project.mkdir()
    (project / "totals.py").write_text(
        "from decimal import Decimal, ROUND_HALF_UP\n\n\n"
        "def invoice_total(amount):\n"
        f"    {OLD}\n"
    )
    (project / "test_totals.py").write_text(
        "from unittest import TestCase\nfrom totals import invoice_total\n\n\n"
        "class InvoiceTest(TestCase):\n"
        "    def test_round_half_cents_up(self):\n"
        "        self.assertEqual(invoice_total(1.005), 1.01)\n"
    )
    return project


def demo_model():
    # Reuse the matching release's loopback provider used by the frontend checks.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "roomkit-code/scripts"))
    from fixture_model import Model

    return Model([
        ("read", {"path": "test_totals.py", "_roomkit_intent": "Read the regression test"}),
        ("read", {"path": "totals.py", "_roomkit_intent": "Find the rounding rule"}),
        ANSWER,
        ("edit", {"path": "totals.py", "old_text": OLD, "new_text": NEW,
                  "_roomkit_intent": "Round half cents up"}),
        ("shell", {"command": TEST_COMMAND, "_roomkit_intent": "Run the regression test"}),
        RESULT,
    ], models=["demo-model"], usage={"prompt_tokens": 15402, "completion_tokens": 102})


class Terminal:
    """The application in a pseudo-terminal, read through a terminal emulator."""

    def __init__(self, command, env):
        self.screen = pyte.Screen(COLS, ROWS)
        self.stream = pyte.ByteStream(self.screen)
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
        self.process = subprocess.Popen(
            command, stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True,
        )
        os.close(slave)

    def pump(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.master], [], [], 0.05)
            if not ready:
                continue
            try:
                self.stream.feed(os.read(self.master, 65536))
            except OSError as error:
                if error.errno == errno.EIO:
                    return
                raise

    def text(self):
        return "\n".join(self.screen.display)

    def wait_for(self, marker, timeout=20):
        deadline = time.monotonic() + timeout
        while marker not in self.text():
            if time.monotonic() >= deadline:
                raise RuntimeError(f"missing {marker!r} on screen:\n{self.text()}")
            self.pump(0.1)
        self.pump(0.6)

    def send(self, data, settle=0.4):
        os.write(self.master, data)
        self.pump(settle)

    def say(self, message):
        self.send(message.encode(), 0.3)
        self.send(b"\r", 0.2)

    def close(self):
        self.send(b"\x04", 0.3)
        self.send(b"\x04", 0.3)
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        finally:
            os.close(self.master)


COLORS = {
    "black": "000000", "red": "cd3131", "green": "0dbc79", "brown": "e5e510",
    "blue": "2472c8", "magenta": "bc3fbc", "cyan": "11a8cd", "white": "e5e5e5",
    "brightblack": "666666", "brightred": "f14c4c", "brightgreen": "23d18b",
    "brightbrown": "f5f543", "brightblue": "3b8eea", "brightmagenta": "d670d6",
    "brightcyan": "29b8db", "brightwhite": "ffffff",
}
DEFAULT_FG, DEFAULT_BG = "d4d4d8", "16161e"


def color(value, fallback):
    if value == "default":
        return fallback
    return COLORS.get(value) or (value if len(value) == 6 else fallback)


# Block characters by the quarters of the cell they fill: upper left, upper
# right, lower left, lower right. A terminal draws them to fill the whole cell;
# a font's glyphs leave gaps between rows, so they are drawn here as shapes.
QUADRANTS = {
    "█": "1111", "▀": "1100", "▄": "0011", "▌": "1010", "▐": "0101",
    "▖": "0010", "▗": "0001", "▘": "1000", "▝": "0100", "▙": "1011",
    "▚": "1001", "▛": "1110", "▜": "1101", "▞": "0110", "▟": "0111",
}
QUADRANT_PLACES = ((0, 0), (1, 0), (0, 1), (1, 1))  # (column, line) halves
# A whole number of pixels per cell, and the font size whose advance matches
# it, so that cell edges and half cells fall on device pixels.
CELL, ROW_HEIGHT = 9, 18


def quadrant_html(x, char, fg, bg):
    # Solid rectangles, one per filled quarter, on the cell's background.
    half_width, half_height = CELL / 2, ROW_HEIGHT / 2
    parts = [f'<span style="left:{x * CELL}px;width:{CELL}px;background:#{bg}"></span>']
    for (column, line), filled in zip(QUADRANT_PLACES, QUADRANTS[char]):
        if filled == "1":
            parts.append(
                f'<span style="left:{x * CELL + column * half_width}px;top:{line * half_height}px;'
                f'width:{half_width}px;height:{half_height}px;background:#{fg}"></span>')
    return "".join(parts)


def row_html(screen, y):
    # Each run of same-styled cells sits at its own column, CELL pixels wide
    # per cell, so a glyph advance a fraction off never shifts what follows.
    line = screen.buffer[y]
    parts, run = [], None  # run: [first column, cells, style, characters]

    def flush():
        if run is None:
            return
        first, cells, (fg, bg, bold, underline), chars = run
        css = f"left:{first * CELL}px;width:{cells * CELL}px;color:#{fg};background:#{bg}"
        if bold:
            css += ";font-weight:700"
        if underline:
            css += ";text-decoration:underline"
        parts.append(f'<span style="{css}">{html.escape("".join(chars))}</span>')

    for x in range(COLS):
        cell = line[x]
        if cell.data == "":
            if run is not None:
                run[1] += 1  # Second cell of a wide character.
            continue
        fg, bg = color(cell.fg, DEFAULT_FG), color(cell.bg, DEFAULT_BG)
        if cell.reverse:
            fg, bg = bg, fg
        if cell.data in QUADRANTS:
            flush()
            run = None
            parts.append(quadrant_html(x, cell.data, fg, bg))
            continue
        style = (fg, bg, cell.bold, cell.underscore)
        if run is None or style != run[2]:
            flush()
            run = [x, 0, style, []]
        run[1] += 1
        run[3].append(cell.data)
    flush()
    return f'<div class="row">{"".join(parts)}</div>'


def screen_html(screen):
    rows = "".join(row_html(screen, y) for y in range(ROWS))
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
html,body{{margin:0;background:#0f172a}}
.window{{display:inline-block;background:#{DEFAULT_BG}}}
.screen{{padding:10px 14px 14px;font:14.949px/18px 'DejaVu Sans Mono',monospace;white-space:pre}}
.row{{position:relative;width:{COLS * CELL}px;height:18px}}
.row span{{position:absolute;top:0;height:18px}}
</style></head><body><div class="window">

<div class="screen">{rows}</div></div></body></html>"""


def capture_desktop(command, env, output):
    gui = subprocess.Popen([*command, "--gui", "--mode", "plan"], env=env)
    try:
        window = subprocess.check_output(
            ["xdotool", "search", "--sync", "--onlyvisible", "--all", "--pid",
             str(gui.pid), "--name", "^RoomKit Code$"],
            timeout=30, text=True,
        ).splitlines()[0]
        subprocess.run(["xdotool", "windowmove", window, "0", "0", "windowsize",
                        window, "1180", "708"], check=True)
        time.sleep(1)
        # Expand the saved tool group to show the test and the implementation.
        subprocess.run(["xdotool", "mousemove", "--window", window, "465", "149",
                        "click", "1", "mousemove", "0", "0"], check=True)
        time.sleep(2)
        subprocess.run(["import", "-window", window, "-strip", str(output)], check=True)
    finally:
        gui.terminate()
        gui.wait(timeout=10)


def capture_terminal(command, env, output):
    terminal = Terminal([*command, "--mode", "ask"], env)
    try:
        terminal.wait_for("The test expects")
        terminal.say(FOLLOW_UP)
        terminal.wait_for("Ctrl+Y")
        terminal.send(b"\x19")
        terminal.wait_for("Run the regression test")
        terminal.send(b"\x19")
        terminal.wait_for("now rounds to")
        assert "exit 0" in terminal.text()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=shutil.which("google-chrome"))
            page = browser.new_page(viewport={"width": 1280, "height": 800}, device_scale_factor=2)
            page.set_content(screen_html(terminal.screen))
            page.locator(".window").screenshot(path=str(output))
            browser.close()
    finally:
        terminal.close()


def main():
    binary, output = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="demo-") as directory:
        root = Path(directory)
        project = make_project(root)
        env = {key: os.environ[key] for key in (
            "PATH", "DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR",
        ) if key in os.environ}
        env.update(HOME=directory, LANG="C.UTF-8", TERM="xterm-256color", COLORTERM="truecolor")
        before = subprocess.run(TEST_COMMAND.split(), cwd=project, env=env, capture_output=True)
        assert before.returncode == 1 and b"1.0 != 1.01" in before.stderr
        model = demo_model()
        try:
            command = [
                str(binary), str(project), "--session", SESSION, "--state-dir", str(root / "state"),
                "--base-url", model.url, "--model", "demo-model", "--context-window", "64000",
                "--no-auto-title", "--no-update-check", "--no-herdr", "--no-terminal-status",
                "--no-animations",
            ]
            subprocess.run([*command, "--mode", "plan", "--prompt", QUESTION], env=env, check=True)
            desktop = root / "desktop-invoice.png"
            terminal = root / "terminal-invoice.png"
            capture_desktop(command, env, desktop)
            capture_terminal(command, env, terminal)
            subprocess.run(TEST_COMMAND.split(), cwd=project, env=env, check=True)
            for screenshot in (desktop, terminal):
                shutil.copyfile(screenshot, output / screenshot.name)
        finally:
            model.close()


if __name__ == "__main__":
    main()
