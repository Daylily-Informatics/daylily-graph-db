"""Monotonic arrival clock in a separate process, independent of worker completions."""

import json
import sys
import time


def main():
    start = time.perf_counter()
    for stage, (rate, span) in enumerate(json.loads(sys.argv[1])):
        i = 0
        while (tick := start + i / rate) < start + span:
            delay = tick - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            print(stage, tick, time.perf_counter(), flush=True)
            i += 1
        start += span


if __name__ == "__main__":
    main()
