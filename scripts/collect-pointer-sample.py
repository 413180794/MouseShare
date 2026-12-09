"""Export only the recording interval from the two already-enabled event traces."""
import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path


def windows(command):
    return subprocess.check_output(
        ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=4', 'win', command],
        timeout=15, stderr=subprocess.DEVNULL)


def measure_clock():
    # Keep one SSH channel open; process startup time is outside the best
    # round trip. The remaining one-way asymmetry is bounded by half the RTT.
    command = 'py -3.12 -u -c "import time,sys; exec(\'for _ in sys.stdin: print(time.time_ns(), flush=True)\')"'
    with subprocess.Popen(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=4', 'win', command],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        samples = []
        try:
            for _ in range(8):
                before = time.time_ns() / 1e6
                proc.stdin.write(b'x\n')
                proc.stdin.flush()
                if not select.select([proc.stdout], [], [], 6)[0]:
                    raise TimeoutError('Windows clock probe')
                stamp = int(proc.stdout.readline()) / 1e6
                after = time.time_ns() / 1e6
                samples.append((after - before, stamp - (after + before) / 2))
        finally:
            proc.kill()
        return min(samples)


def write_interval(folder, name, chunks, start, end):
    count = 0
    with (folder / name).open('w', encoding='utf-8') as stream:
        for chunk in chunks:
            for line in chunk.splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if start <= row.get('wall_ms', -1) <= end or row.get('event') == 'trace_loss':
                    stream.write(json.dumps(row, separators=(',', ':')) + '\n')
                    count += 1
    return count


def main(folder):
    os.umask(0o077)
    data = Path.home() / 'Library/Application Support/MouseShare'
    capture = json.loads((folder / 'capture.json').read_bytes())
    start, end = capture['start_ms'] - 3000, capture['end_ms'] + 3000
    time.sleep(2.2)  # Allow both running instances to flush their trace batches.
    names = ['pointer-events.previous.jsonl', 'pointer-events.jsonl']
    summary = {'mac_events': write_interval(folder, 'mac.jsonl',
               (p.read_bytes() for p in (data / n for n in names) if p.exists()), start, end)}
    try:
        rtt, offset = measure_clock()
        chunks = []
        for name in names:
            path = '"%LOCALAPPDATA%\\MouseShare\\' + name + '"'
            chunks.append(windows('if exist ' + path + ' type ' + path))
        summary.update(windows_minus_mac_ms=offset, clock_error_bound_ms=rtt / 2,
                       windows_events=write_interval(folder, 'windows.jsonl', chunks,
                                                     start + offset - rtt / 2, end + offset + rtt / 2))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        summary['windows_log_error'] = type(exc).__name__
    (folder / 'interval.json').write_text(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main(Path(sys.argv[1]))
