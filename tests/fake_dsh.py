#!/Library/Frameworks/Python.framework/Versions/3.13/bin/python3
"""EXPLICIT FAKE DSH: never calls a model, network or installed dsh."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

def emit(obj):
    print(json.dumps(obj), flush=True)

prompt = sys.stdin.read()
Path('fake-argv.json').write_text(json.dumps({'argv': sys.argv[1:], 'stdin': prompt, 'cwd': os.getcwd()}))
if 'pre-session-delay' in prompt:
    if 'before-session-interrupt' in prompt:
        Path('fake-before-session.ready').write_text('EXPLICIT FAKE waiting before session emission')
        while not Path('fake-session-release').is_file():
            time.sleep(.01)  # test kills this owned child before releasing the gate
    else:
        time.sleep(.15)
sid = sys.argv[sys.argv.index('--session-id')+1] if '--session-id' in sys.argv else 'session-fake-' + Path.cwd().name
emit({'type': 'session', 'sessionId': sid, 'cwd': os.getcwd()})
emit({'type': 'thinking', 'text': 'NEVER_STORE_THINKING'})
emit({'type': 'status', 'phase': 'turn_start'})
if 'hang' in prompt.split():
    child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'])
    if 'ignore-term' in prompt:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path('fake-child.pid').write_text(str(child.pid))
    while True:
        time.sleep(.1)
if 'delay' in prompt:
    time.sleep(.25)
if 'invalid-json' in prompt:
    print('{BROKEN', flush=True)
    sys.exit(1)
if 'partial-json' in prompt:
    sys.stdout.write('{"type":"final"')
    sys.stdout.flush()
    sys.exit(1)
if 'oversized-json' in prompt:
    sys.stdout.write('x' * (3 * 1024 * 1024))
    sys.stdout.flush()
    time.sleep(5)
if 'split-json' in prompt:
    sys.stdout.write('{"type":"tool_')
    sys.stdout.flush()
    time.sleep(.03)
    sys.stdout.write('result","result":"split safe","truncated":true}\n')
    sys.stdout.flush()
emit({'type': 'tool_call', 'tool': 'fake-only', 'input': {'text': '<img src=x onerror=alert(1)>'}})
emit({'type': 'tool_result', 'status': 'completed', 'result': 'FAKE PROCESS ONLY'})
if 'error-json' in prompt:
    emit({'type': 'error', 'message': 'FAKE permission error'})
    sys.exit(1)
if 'unsupported-resume' in prompt and '--session-id' in sys.argv:
    emit({'type': 'error', 'message': 'FAKE unsupported --session-id'})
    sys.exit(1)
reason = 'error' if 'failed-turn' in prompt else 'completed'
reason_payload = {'kind': reason}
if prompt == 'error-kind-exit0': reason_payload = {'kind': 'error'}
if prompt == 'unknown-reason': reason_payload = {'kind': 'unknown', 'type': 'completed'}
if prompt == 'cancelled-reason': reason_payload = {'kind': 'cancelled'}
if prompt == 'legacy-completed': reason_payload = {'type': 'completed'}
if prompt == 'legacy-error-exit0': reason_payload = {'type': 'error'}
if prompt == 'string-reason': reason_payload = 'completed'
if prompt != 'no-turn-end':
    terminal = {'type': 'status', 'phase': 'turn_end'}
    if prompt != 'missing-reason': terminal['reason'] = reason_payload
    if prompt == 'truncated-terminal': terminal['truncated'] = True
    emit(terminal)
Path('result.txt').write_text('FAKE RESULT — ' + prompt)
if prompt != 'missing-final':
    answer = '' if prompt == 'empty-final' else '   \n' if prompt == 'whitespace-final' else 'FAKE RESULT <script>alert(1)</script>'
    emit({'type': 'final', 'text': answer})
sys.exit(1 if reason == 'error' or prompt == 'nonzero-completed' else 0)
