"""What several test files share."""

import queue
import threading


class Lines:
    """Read the lines of a pipe with a limit. On Windows select() takes only sockets."""

    def __init__(self, pipe):
        self.pipe = pipe
        self._lines = queue.SimpleQueue()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        while True:
            line = self.pipe.readline()
            self._lines.put(line)
            if not line:
                return

    def get(self, seconds):
        """Return the next line, an empty one at the end, or None after the limit."""
        try:
            return self._lines.get(timeout=seconds)
        except queue.Empty:
            return None

    def close(self):
        """Close the pipe after its last line. The program must be ending."""
        self._reader.join(timeout=5)
        if self._reader.is_alive():
            # Closing the pipe now would wait for the reader without a limit.
            raise AssertionError("a program still holds the other end of the pipe")
        self.pipe.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
