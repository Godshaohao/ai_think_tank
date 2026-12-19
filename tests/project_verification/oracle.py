"""Independent verifier for two repository-owned synthetic projects."""
import json
from pathlib import Path
import subprocess
import sys


def main():
    cases = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    input_path = sys.argv[2]
    failed = False
    for case in cases:
        result = subprocess.run(
            [sys.executable, '-B', *case['argv'], '--input', input_path],
            capture_output=True, check=False, text=True, encoding='utf-8',
        )
        passed = result.returncode == case['exit']
        if passed and 'data' in case:
            try:
                passed = json.loads(result.stdout) == case['data']
            except ValueError:
                passed = False
        elif passed:
            passed = not result.stdout.strip()
        print(f"{case['id']} {'PASS' if passed else 'FAIL'}", flush=True)
        failed |= not passed
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
